from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from aiorpcx import RPCError
import pytest

from electrumx.lib.coins import Bitcoin, NitoTestnet
from electrumx.lib.hash import double_sha256, hash_to_hex_str
from electrumx.server.session import ElectrumX, scripthash_to_hashX


def make_session(coin=NitoTestnet):
    session = object.__new__(ElectrumX)
    session.coin = coin
    session.mempool = SimpleNamespace(transaction_summaries=AsyncMock(return_value=[]))
    session.session_mgr = SimpleNamespace(limited_history=AsyncMock(return_value=([], 0.2)))
    session.hashX_subs = {}
    session.mempool_statuses = {}
    session.bump_cost = Mock()
    session.set_request_handlers((1, 4))
    return session


@pytest.mark.parametrize('coin', [NitoTestnet, Bitcoin])
def test_features_match_handler_registration(coin):
    features = ElectrumX.server_features(SimpleNamespace(coin=coin, report_services=[]))
    handlers = make_session(coin).request_handlers
    enabled = coin == NitoTestnet
    assert (features.get('nito_scripthash_subscribe_many') == 20) == enabled
    assert (features.get('nito_orchard_compact_v3') is True) == enabled
    assert ('blockchain.nito.scripthash.subscribe_many' in handlers) == enabled
    assert ('blockchain.nito.private.v3.get_compact_range' in handlers) == enabled
    assert 'blockchain.scripthash.subscribe' in handlers
    assert 'blockchain.nito.private.v2.get_compact_range' in handlers


@pytest.mark.asyncio
async def test_batch_installs_ordinary_watches_and_charges_each_lookup():
    session = make_session()
    hashes = [f'{i:064x}' for i in range(20)]
    rows = await session.nito_scripthash_subscribe_many(hashes)
    assert rows == [{'scripthash': key, 'status': None} for key in hashes]
    assert session.hashX_subs == {scripthash_to_hashX(key): key for key in hashes}
    assert session.bump_cost.call_count == len(hashes)
    assert sum(c.args[0] for c in session.bump_cost.call_args_list) == pytest.approx(6)
    session.session_mgr.limited_history.return_value = ([(bytes(32), 123)], 0.2)
    item = await session.nito_scripthash_subscribe_many(hashes[:1])
    assert item[0]['status'] == await session.scripthash_subscribe(hashes[0])
    assert len(item[0]['status']) == 64


@pytest.mark.asyncio
@pytest.mark.parametrize('hashes', [
    None, [], {}, ['ab' * 32, True], ['ab' * 32, 'CA' * 32], ['a' * 63],
    ['12' * 32] * 2, ['aa' * 32, 'bb' * 21 + 'aa' * 11], [f'{i:064x}' for i in range(21)]
])
async def test_batch_validates_every_hash_before_subscribing(hashes):
    session = make_session()
    with pytest.raises(RPCError):
        await session.nito_scripthash_subscribe_many(hashes)
    assert not session.hashX_subs
    session.session_mgr.limited_history.assert_not_awaited()


@pytest.mark.asyncio
async def test_batch_read_error_is_not_an_empty_status():
    session = make_session()
    session.session_mgr.limited_history.side_effect = RPCError(1, 'read failed')
    with pytest.raises(RPCError, match='read failed'):
        await session.nito_scripthash_subscribe_many(['ab' * 32])
    assert not session.hashX_subs


@pytest.mark.asyncio
async def test_packed_page_binds_header_and_charges_returned_blocks():
    session = make_session()
    header = bytes(range(80))
    last_hash = hash_to_hex_str(double_sha256(header))
    session.session_mgr.raw_header = AsyncMock(return_value=header)
    session.db = SimpleNamespace(nito_private_compact_range_v3=AsyncMock(return_value={
        'count': 2, 'blocks': [{'height': 1}, {'height': 2, 'block_hash': last_hash}],
    }))
    result = await session.nito_private_get_compact_range_v3(1, 1000, 'ab' * 32)
    assert result['last_header'] == header.hex()
    session.session_mgr.raw_header.assert_awaited_once_with(2)
    assert sum(c.args[0] for c in session.bump_cost.call_args_list) == pytest.approx(1.27)
    session.session_mgr.raw_header.return_value = bytes(80)
    with pytest.raises(RPCError, match='stale index'):
        await session.nito_private_get_compact_range_v3(1, 1000, 'ab' * 32)


@pytest.mark.asyncio
@pytest.mark.parametrize('start,count,tip', [
    (True, 1, 'ab' * 32), (0, 1001, 'ab' * 32), (0, 1, None), (0, 1, 'AA' * 32),
])
async def test_packed_page_requires_a_well_formed_snapshot(start, count, tip):
    with pytest.raises(RPCError):
        await make_session().nito_private_get_compact_range_v3(start, count, tip)
