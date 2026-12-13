import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from aiorpcx import RPCError
import pytest

from electrumx.lib.coins import Bitcoin, Nito, NitoTestnet
from electrumx.lib.hash import double_sha256, hash_to_hex_str
from electrumx.server.env import Env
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


def test_recommended_session_limits_are_opt_in(monkeypatch, tmp_path):
    profile = {'COST_SOFT_LIMIT': '3000', 'COST_HARD_LIMIT': '10000',
               'REQUEST_SLEEP': '1000', 'INITIAL_CONCURRENT': '10',
               'BANDWIDTH_UNIT_COST': '5000'}
    monkeypatch.setenv('COIN', 'Nito')
    monkeypatch.setenv('NET', 'testnet')
    monkeypatch.setenv('DB_DIRECTORY', str(tmp_path))
    monkeypatch.setenv('DAEMON_URL', 'http://localhost:8000')
    for key in profile:
        monkeypatch.delenv(key, raising=False)
    defaults = Env()
    assert defaults.cost_soft_limit == 1000 and defaults.request_sleep == 2500
    for key, value in profile.items():
        monkeypatch.setenv(key, value)
    env = Env()
    assert (env.cost_soft_limit, env.cost_hard_limit, env.request_sleep,
            env.initial_concurrent, env.bw_unit_cost) == (3000, 10000, 1000, 10, 5000)
    monkeypatch.setenv('COST_HARD_LIMIT', '2000')
    with pytest.raises(Env.Error, match='COST_HARD_LIMIT'):
        Env()


@pytest.mark.parametrize('coin', [Nito, NitoTestnet, Bitcoin])
def test_features_match_handler_registration(coin):
    features = ElectrumX.server_features(SimpleNamespace(coin=coin, report_services=[]))
    handlers = make_session(coin).request_handlers
    enabled = coin in (Nito, NitoTestnet)
    assert (features.get('nito_scripthash_subscribe_many') == 20) == enabled
    assert (features.get('nito_orchard_compact_v3') is True) == enabled
    assert ('blockchain.nito.scripthash.subscribe_many' in handlers) == enabled
    assert ('blockchain.nito.private.v3.get_compact_range' in handlers) == enabled
    assert 'blockchain.scripthash.subscribe' in handlers
    assert 'blockchain.nito.private.v2.get_compact_range' in handlers
    assert not any('ivk' in name or 'fvk' in name for name in (*handlers, *features))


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
async def test_concurrent_batches_cannot_replace_alias_during_lookup():
    session = make_session()
    entered, finish = asyncio.Event(), asyncio.Event()
    first, second = 'aa' * 32, 'bb' * 21 + 'aa' * 11
    key = scripthash_to_hashX(first)

    async def lookup(_):
        if not entered.is_set():
            entered.set()
            await finish.wait()
        return [], 0.2

    session.session_mgr.limited_history.side_effect = lookup
    pending = asyncio.create_task(session.nito_scripthash_subscribe_many([first]))
    await asyncio.wait_for(entered.wait(), 2)
    try:
        await session.nito_scripthash_subscribe_many([second])
    finally:
        finish.set()
    with pytest.raises(RPCError, match='conflicting'):
        await pending
    assert session.hashX_subs == {key: second}


@pytest.mark.asyncio
async def test_partial_batch_keeps_individual_notifications_and_unsubscribe():
    session = make_session()
    session.logger = Mock()
    session.orchard_subscribed = False
    session.send_notification = AsyncMock()
    first, second = '11' * 32, '22' * 32
    key = scripthash_to_hashX(first)
    session.session_mgr.limited_history.side_effect = [
        ([], 0.2), RPCError(1, 'read failed'), ([(bytes(32), 123)], 0.2)]
    with pytest.raises(RPCError, match='read failed'):
        await session.nito_scripthash_subscribe_many([first, second])
    assert session.hashX_subs == {key: first}
    await session._notify_inner({key, scripthash_to_hashX(second)}, False)
    session.send_notification.assert_awaited_once()
    method, (alias, status) = session.send_notification.await_args.args
    assert method == 'blockchain.scripthash.subscribe' and alias == first and len(status) == 64
    assert await session.scripthash_unsubscribe(first)
    await session._notify_inner({key}, False)
    session.send_notification.assert_awaited_once()


def test_cost_disconnect_respects_anonymous_logging():
    session = make_session()
    session.anon_logs = True
    session.logger = Mock()
    session.remote_address = Mock()
    session.on_disconnect_due_to_excessive_session_cost()
    session.remote_address.assert_not_called()
    session.logger.info.assert_called_once()


@pytest.mark.asyncio
async def test_packed_page_binds_header_and_charges_returned_blocks():
    session = make_session()
    header = bytes(range(80))
    last_hash = hash_to_hex_str(double_sha256(header))
    session.session_mgr.raw_header = AsyncMock(return_value=header)
    last = dict(height=2, block_hash=last_hash, previous_block_hash=hash_to_hex_str(header[4:36]),
                actions='A' * 248)
    session.db = SimpleNamespace(db_height=3, db_tip=bytes.fromhex('ab' * 32),
                                 nito_private_compact_range_v3=AsyncMock(return_value={
                                     'height': 3, 'count': 2,
                                     'blocks': [dict(height=1, actions=''), last],
                                 }))
    result = await session.nito_private_get_compact_range_v3(1, 1000, 'ab' * 32)
    assert result['last_header'] == header.hex()
    session.session_mgr.raw_header.assert_awaited_once_with(2)
    assert sum(c.args[0] for c in session.bump_cost.call_args_list) == pytest.approx(1.27 + 248 / 100_000)
    session.session_mgr.raw_header.return_value = bytes(80)
    with pytest.raises(RPCError, match='stale index'):
        await session.nito_private_get_compact_range_v3(1, 1000, 'ab' * 32)
    session.session_mgr.raw_header.return_value = header
    last['previous_block_hash'] = 'ef' * 32
    with pytest.raises(RPCError, match='stale index'):
        await session.nito_private_get_compact_range_v3(1, 1000, 'ab' * 32)
    last['previous_block_hash'] = hash_to_hex_str(header[4:36])

    async def replace_tip(height):
        session.db.db_tip = bytes.fromhex('cd' * 32)
        return header

    session.session_mgr.raw_header.side_effect = replace_tip
    with pytest.raises(RPCError, match='stale index'):
        await session.nito_private_get_compact_range_v3(1, 1000, 'ab' * 32)


@pytest.mark.asyncio
@pytest.mark.parametrize('start,count,tip', [
    (True, 1, 'ab' * 32), (0, 1001, 'ab' * 32), (0, 1, None), (0, 1, 'AA' * 32),
])
async def test_packed_page_requires_a_well_formed_snapshot(start, count, tip):
    with pytest.raises(RPCError):
        await make_session().nito_private_get_compact_range_v3(start, count, tip)
