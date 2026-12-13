"""Bounded v3 reads must detect corruption without crossing a page or a tip."""
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event, RLock
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from electrumx.server import nito_orchard_index as index
from electrumx.server.db import DB
from electrumx.server.storage import db_class

from .test_nito_compact_v3 import LIBRARY, action, compare, seed
from .test_nito_private import write


@pytest.fixture
def store(tmp_path):
    db = db_class('LevelDB')(str(tmp_path / 'db'), False)
    try:
        yield db
    finally:
        db.close()


@pytest.mark.parametrize('height, count', [
    (0, 0), (1, 0), (9, 99), (10, 100), (999_999, 9), (1_000_000, 10),
    (0xffffffff, 2**32),
])
def test_block_size_matches_json_at_decimal_boundaries(height, count):
    block = dict(height=height, action_count=count, block_hash='ab' * 32,
                 previous_block_hash='cd' * 32 if height else None, orchard_root='ef' * 32)
    assert index._block_size(block) == len(json.dumps(dict(block, actions='')))
    block['extension'] = 'escaped "text" and \u2603'
    assert index._block_size(block) == len(json.dumps(dict(block, actions='')))


def test_stored_action_preserves_all_fields_and_maximum_positions():
    record = replace(action(0xffffffff, 0, 0xffffffff), tx_position=0xffffffff,
                     action_position=0xffff, view_tag=0xa5, anchor=b'\x42' * 32)
    raw = index.serialize_action(record)
    assert len(raw) == 234
    assert index.deserialize_action(raw) == record
    assert index.action_key(record) == index.ACTION_PREFIX + b'\xff' * 10


@pytest.mark.parametrize('offset, invalid', [
    (18, 2), (148, 31), (148, 253), (181, 53), (181, 255),
], ids=['version', 'key-size', 'key-varint', 'ciphertext-size', 'ciphertext-varint'])
def test_stored_action_markers_checked_before_packing(store, offset, invalid):
    tip = seed(store, [1])
    key = index.action_key(action(0, 0, 0))
    raw = bytearray(store.get(key))
    raw[offset] = invalid
    store.put(key, bytes(raw))
    with pytest.raises(ValueError):
        index.deserialize_action(bytes(raw))
    with pytest.raises(ValueError):
        index.read_compact_range_v3(store, 0, 1, tip)


def test_empty_page_seeks_past_history_and_checks_the_whole_interval(store):
    tip = seed(store, [1] * 255 + [0] * 1000 + [1])
    traced = SimpleNamespace(get=Mock(wraps=store.get), iterator=Mock(wraps=store.iterator))
    page = index.read_compact_range_v3(traced, 255, 1000, tip)
    assert page['next_height'] == 1255 and page['more']
    assert all(block['actions'] == '' for block in page['blocks'])
    gets = [call.args[0] for call in traced.get.call_args_list]
    assert [k for k in gets if k.startswith(index.BLOCK)] == [index.BLOCK + index.pack_u32(254)]
    seeks = [(call.kwargs.get('start'), call.kwargs.get('stop'))
             for call in traced.iterator.call_args_list]
    assert seeks == [(p + index.pack_u32(255), p + index.pack_u32(1255))
                     for p in (index.BLOCK, index.ACTION_PREFIX)]


def test_exclusive_stop_after_last_uint32_height(store):
    seed(store, [0])
    state = index.read_state(store)
    last = 0xffffffff
    for height in (last - 1, last):
        block = dict(height=height, block_hash=f'{height:064x}',
                     previous_block_hash=f'{height - 1:064x}', action_count=0,
                     orchard_root=state['orchard_root'])
        store.put(index.BLOCK + index.pack_u32(height), index.encode(block))
    store.put(index.STATE, index.encode(dict(state, **block)))
    page = index.read_compact_range_v3(store, last, 1, block['block_hash'])
    assert page['next_height'] == 2**32 and not page['more']
    compare(store, page)


@pytest.mark.parametrize('height, suffix', [
    (1, b''), (3, b''), (5, b''),  # Empty first, intermediate and last blocks.
    (4, b''), (4, b'\x00'),        # Extra action after the last expected record.
])
def test_reject_surplus_actions_across_gaps(store, height, suffix):
    tip = seed(store, [1, 0, 1, 0, 1, 0, 1])
    extra = action(height, 1, 3)
    store.put(index.action_key(extra) + suffix, index.serialize_action(extra))
    with pytest.raises(ValueError):
        index.read_compact_range_v3(store, 1, 5, tip)


@pytest.mark.parametrize('prefix', [index.BLOCK, index.ACTION_PREFIX])
@pytest.mark.parametrize('malformed', [False, True])
def test_reject_missing_or_malformed_middle_record(store, prefix, malformed):
    tip = seed(store, [1, 0, 1, 0, 1])
    key = (index.action_key(action(2, 0, 1)) if prefix == index.ACTION_PREFIX
           else index.BLOCK + index.pack_u32(2))
    with store.write_batch() as batch:
        batch.delete(key)
        if malformed:
            batch.put(key + b'\x00', store.get(key))
    with pytest.raises(ValueError):
        index.read_compact_range_v3(store, 1, 4, tip)


def test_reject_short_action_key_at_seek_boundary(store):
    tip = seed(store, [1, 0, 1])
    store.put(index.ACTION_PREFIX + index.pack_u32(1), index.serialize_action(action(1, 0, 1)))
    with pytest.raises(ValueError):
        index.read_compact_range_v3(store, 1, 2, tip)


def test_reject_extra_checkpoint_key_after_last_expected_record(store):
    tip = seed(store, [1, 0, 1, 0])
    key = index.BLOCK + index.pack_u32(2)
    store.put(key + b'\x00', store.get(key))
    with pytest.raises(ValueError):
        index.read_compact_range_v3(store, 1, 2, tip)


def test_reject_out_of_order_keys_even_with_sequential_commitments(store):
    tip = seed(store, [1, 2])

    def iterator(**kwargs):
        if kwargs.get('start', kwargs.get('prefix')).startswith(index.ACTION_PREFIX):
            records = [action(1, 1, 1), action(1, 0, 2)]
            return ((index.action_key(a), index.serialize_action(a)) for a in records)
        return store.iterator(**kwargs)

    broken = SimpleNamespace(get=store.get, iterator=iterator)
    with pytest.raises(ValueError):
        index.read_compact_range_v3(broken, 1, 1, tip)


def test_only_read_actions_in_blocks_that_fit(store, monkeypatch):
    tip = seed(store, [1, 1, 0, 1])
    monkeypatch.setattr(index, 'MAX_ACTIONS', 1)
    store.put(index.action_key(action(3, 0, 2)), b'corrupt')
    traced = SimpleNamespace(get=store.get, iterator=Mock(wraps=store.iterator))
    page = index.read_compact_range_v3(traced, 1, 3, tip)
    assert page['next_height'] == 3 and page['more']
    assert traced.iterator.call_args.kwargs.get('stop') == index.ACTION_PREFIX + index.pack_u32(3)
    compare(store, page)
    with pytest.raises(ValueError):
        index.read_compact_range_v3(store, 3, 1, tip)


@pytest.mark.skipif(not LIBRARY, reason='pinned native Orchard library required')
@pytest.mark.asyncio
@pytest.mark.parametrize('reorg', [False, True])
async def test_writer_cannot_change_tip_between_state_and_range(store, monkeypatch, reorg):
    monkeypatch.setenv('NITO_ORCHARD_LIBRARY', LIBRARY)
    write(store, [(0, bytes(32), []), (1, bytes([1]) * 32, [action(1, 0, 0)])])
    db = object.__new__(DB)
    db.utxo_db, db.private_lock = store, RLock()
    db.coin = SimpleNamespace(NAME='Nito')
    db.private_capability = {'available': True}
    old_tip = '01' * 32
    before = await db.nito_private_compact_range_v3(0, 10, old_tip)
    selected, contended = Event(), Event()
    bounds = index._range_bounds

    def select_tip(*args):
        result = bounds(*args)
        selected.set()
        assert contended.wait(5)
        return result

    def publish():
        assert selected.wait(5)
        acquired = db.private_lock.acquire(blocking=False)
        if acquired:
            db.private_lock.release()
        contended.set()
        assert not acquired
        with db.private_lock:
            if reorg:
                write(store, [], [1], 0)
            height = 1 if reorg else 2
            write(store, [(height, bytes([2]) * 32, [action(height, 0, 1)])])

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=1) as pool:
        patch.setattr(index, '_range_bounds', select_tip)
        writer = pool.submit(publish)
        assert await db.nito_private_compact_range_v3(0, 10, old_tip) == before
        writer.result(timeout=5)

    with pytest.raises(ValueError, match='stale'):
        await db.nito_private_compact_range_v3(0, 10, old_tip)
    after = await db.nito_private_compact_range_v3(0, 10, '02' * 32)
    assert after['count'] == (2 if reorg else 3)
    assert after['orchard_root'] != before['orchard_root']
    compare(store, after)
