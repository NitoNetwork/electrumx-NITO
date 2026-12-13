import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from aiorpcx import RPCError
import pytest

from electrumx.lib.coins import Bitcoin, Nito, NitoTestnet
from electrumx.lib.hash import double_sha256, hash_to_hex_str
from electrumx.lib.lrucache import LRUCache
from electrumx.server.db import DB
from electrumx.server.env import Env
from electrumx.server.session import ElectrumX, SessionManager, scripthash_to_hashX


def make_session(coin=NitoTestnet):
    session = object.__new__(ElectrumX)
    session.coin = coin
    session.mempool = SimpleNamespace(transaction_summaries=AsyncMock(return_value=[]))
    session.session_mgr = SimpleNamespace(limited_history=AsyncMock(return_value=([], 0.2)))
    session.session_mgr.subscription_histories = AsyncMock(return_value=None)
    session.session_mgr.compact_read_lock = asyncio.Lock()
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


@pytest.fixture
def grouped():
    session = make_session()
    mgr = object.__new__(SessionManager)
    session.session_mgr = mgr
    mgr._reorg_count = 0
    mgr._history_cache = LRUCache(maxsize=1000)
    mgr.env = SimpleNamespace(max_send=350000)
    db = mgr.db = object.__new__(DB)
    db.db_height = db.fs_height = 1
    db.db_tip = bytes(32)
    db.utxo_flush_count = 1
    db.history = SimpleNamespace(flush_count=1, get_txnums=Mock(return_value=[]))
    db.fs_tx_hash = Mock(return_value=(b'x' * 32, 1))
    db.limited_history = AsyncMock(return_value=[])
    db.small_histories = AsyncMock(wraps=db.small_histories)
    return session


@pytest.mark.asyncio
async def test_grouped_misses_keep_costs_status_and_cache_hits(grouped):
    mgr = grouped.session_mgr
    db = mgr.db
    hashes = [f'{i:064x}' for i in range(20)]
    db.history.get_txnums.side_effect = [[0]] + [[]] * 19
    rows = await grouped.nito_scripthash_subscribe_many(hashes)
    assert rows[0]['status'] and all(row['status'] is None for row in rows[1:])
    assert sum(c.args[0] for c in grouped.bump_cost.call_args_list) == pytest.approx(
        6 + 0.001 + 67 * 0.00002)
    assert await grouped.nito_scripthash_subscribe_many(hashes) == rows
    db.small_histories.assert_awaited_once()
    assert db.history.get_txnums.call_count == 20
    db.limited_history.assert_not_awaited()
    assert (mgr._history_cache.num_lookups, mgr._history_cache.num_hits) == (40, 20)
    assert await grouped.scripthash_subscribe(hashes[0]) == rows[0]['status']


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['reorg', 'tip', 'flush', 'files'])
async def test_prefetch_discarded_on_chain_change(grouped, change):
    mgr = grouped.session_mgr
    db = mgr.db
    def lookup(key, limit):
        if change == 'tip':
            db.db_tip = b'y' * 32
        elif change == 'reorg':
            mgr._reorg_count += 1
        elif change == 'files':
            db.fs_height += 1
        else:
            db.history.flush_count += 1
        return [0]
    db.history.get_txnums.side_effect = lookup
    rows = await grouped.nito_scripthash_subscribe_many(['ab' * 32, 'cd' * 32])
    assert all(row['status'] is None for row in rows)
    assert db.limited_history.await_count == 2
    if change in ('files', 'flush'):
        await grouped.nito_scripthash_subscribe_many(['11' * 32, '22' * 32])
        db.small_histories.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('second', [range(65), OSError('history read failed'), [2]])
async def test_prefetch_stops_at_first_large_failed_or_unresolved_history(grouped, second):
    db = grouped.session_mgr.db
    db.history.get_txnums.side_effect = [[], second]
    db.fs_tx_hash.return_value = (None, 2)
    db.limited_history.side_effect = RPCError(1, 'read failed')
    hashes = ['12' * 32, '34' * 32, '56' * 32]
    with pytest.raises(RPCError, match='read failed'):
        await grouped.nito_scripthash_subscribe_many(hashes)
    assert db.history.get_txnums.call_count == 2
    assert grouped.hashX_subs == {scripthash_to_hashX(hashes[0]): hashes[0]}
    db.limited_history.assert_awaited_once()


@pytest.mark.asyncio
async def test_group_does_not_read_past_cached_error(grouped):
    mgr = grouped.session_mgr
    mgr._history_cache[scripthash_to_hashX('ab' * 32)] = RPCError(1, 'history too large')
    with pytest.raises(RPCError, match='history too large'):
        await grouped.nito_scripthash_subscribe_many(['ab' * 32, 'cd' * 32, '12' * 32])
    mgr.db.small_histories.assert_not_awaited()
    assert not grouped.hashX_subs


@pytest.mark.asyncio
async def test_compact_queue_cancellation_and_error_release_next_reader():
    session = make_session()
    entered = asyncio.Event()
    async def hold(*_):
        entered.set()
        await asyncio.Event().wait()
    session._compact_page = AsyncMock(side_effect=hold)
    async def read():
        return await session.nito_private_get_compact_range_v3(0, 1, 'ab' * 32)
    first = asyncio.create_task(read())
    await asyncio.wait_for(entered.wait(), 2)
    second = asyncio.create_task(read())
    await asyncio.sleep(0)
    session._compact_page.assert_awaited_once()
    session._compact_page.side_effect = RPCError(1, 'stale')
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    with pytest.raises(RPCError, match='stale'):
        await asyncio.wait_for(second, 2)
    assert not session.session_mgr.compact_read_lock.locked()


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

    async def lookup(_, *, prefetched=None):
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
