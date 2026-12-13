import json
import os
from base64 import b64decode, b64encode
from dataclasses import replace
from threading import RLock
from types import SimpleNamespace

import plyvel
import pytest
from aiorpcx import JSONRPCv2

from electrumx.lib.coins import Nito, NitoTestnet
from electrumx.server import nito_orchard_index as index
from electrumx.server.db import DB
from electrumx.server.nito_private import PrivateAction


@pytest.fixture
def store(tmp_path):
    with plyvel.DB(str(tmp_path / 'db'), create_if_missing=True) as db:
        yield db


def action(height, item, position):
    return PrivateAction(
        height=height, tx_hash=(position + 1).to_bytes(32, 'little'),
        tx_position=item // 50, action_position=item % 50, action_version=1,
        nullifier=(position + 2).to_bytes(32, 'little'),
        cmx=(position + 3).to_bytes(32, 'little'),
        ephemeral_key=bytes(range(32)), compact_ciphertext=bytes(range(52)),
        view_tag=0, anchor=bytes(32), commitment_index=position)


def seed(store, sizes):
    # Index records only. Exercise the wire format even without the tree FFI.
    total, parent = 0, None
    with store.write_batch() as batch:
        batch.put(index.SCHEMA_KEY, index.SCHEMA)
        for height, size in enumerate(sizes):
            for item in range(size):
                a = action(height, item, total)
                batch.put(index.action_key(a), index.serialize_action(a))
                total += 1
            block = dict(height=height, block_hash=f'{height:064x}', previous_block_hash=parent,
                         action_count=total, orchard_root=f'{total:064x}')
            batch.put(index.BLOCK + index.pack_u32(height), index.encode(block))
            parent = block['block_hash']
        state = dict(block, api_version=2, network='regtest', genesis_hash='00' * 32,
                     activation_height=0, tree='orchard', depth=32, hash='sinsemilla',
                     commitment_encoding='raw-le', available=True)
        batch.put(index.STATE, index.encode(state))
    return parent


def compare(store, page):
    legacy = index.read_compact_range(store, page['start_height'], page['count'], page['block_hash'])
    assert dict(page, api_version=2, blocks=legacy['blocks']) == legacy
    for packed, original in zip(page['blocks'], legacy['blocks'], strict=True):
        assert dict(packed, actions=original['actions']) == original
        data = b64decode(packed['actions'], validate=True)
        assert b64encode(data).decode('ascii') == packed['actions']
        assert len(data) == 185 * len(original['actions'])
        for i, a in enumerate(original['actions']):
            record = data[i * 185:(i + 1) * 185]
            assert record[0] == a['action_version'] == 1
            assert int.from_bytes(record[1:5], 'little') == a['commitment_index']
            assert record[5:37].hex() == a['txid']
            assert record[37:69].hex() == a['nullifier']
            assert record[69:101].hex() == a['cmx']
            assert record[101:133].hex() == a['ephemeral_key']
            assert record[133:].hex() == a['compact_ciphertext']


@pytest.mark.asyncio
async def test_db_pages_match_v2_across_dense_and_empty_blocks(store):
    sizes = [0, 1, 2] + [200] * 19 + [0]
    tip = seed(store, sizes)
    db = object.__new__(DB)
    db.utxo_db, db.private_lock = store, RLock()
    db.coin = SimpleNamespace(NAME='Nito')
    db.private_capability = {'available': True}
    start, heights = 0, []
    while True:
        page = await db.nito_private_compact_range_v3(start, 1000, tip)
        assert page['api_version'] == 3
        assert page['count'] == len(page['blocks']) > 0
        assert page['next_height'] == start + page['count']
        assert len(json.dumps(dict(page, last_header='0' * 160))) <= 330 * 1024
        compare(store, page)
        heights.extend(b['height'] for b in page['blocks'])
        if not start:
            assert page['blocks'][0]['actions'] == ''
            assert page['blocks'][-1]['action_count'] == 1203
        if not page['more']:
            break
        start = page['next_height']
    assert heights == list(range(len(sizes)))
    assert page['action_count'] == 3803
    assert index.read_state(store)['api_version'] == 2
    db.private_capability = {'available': False}
    with pytest.raises(ValueError, match='unavailable'):
        await db.nito_private_compact_range_v3(0, 1, tip)


def test_limits_and_indivisible_block(store, monkeypatch):
    tip = seed(store, [0, 1400])
    for start, count in ((-1, 1), (3, 10), (True, 1), (0, 1.5), (0, 0), (0, 1001)):
        with pytest.raises(ValueError):
            index.read_compact_range_v3(store, start, count, tip)
    first = index.read_compact_range_v3(store, 0, 2, tip)
    assert first['next_height'] == 1 and first['more']
    with pytest.raises(ValueError, match='exceeds'):
        index.read_compact_range_v3(store, 1, 1, tip)
    # The action limit still applies even when the response budget is larger.
    monkeypatch.setattr(index, 'MAX_COMPACT_PAGE_BYTES', 1_000_000)
    monkeypatch.setattr(index, 'MAX_ACTIONS', 1399)
    with pytest.raises(ValueError, match='exceeds'):
        index.read_compact_range_v3(store, 1, 1, tip)


def test_wire_size_and_block_limit(store):
    tip = seed(store, [0] * 1001 + [50] * 30)
    start = 0
    while True:
        page = index.read_compact_range_v3(store, start, 1000, tip)
        assert 1 <= page['count'] <= 1000
        if not start:
            assert page['count'] == 1000
        wire = JSONRPCv2.response_message(dict(page, last_header='0' * 160), 'a' * 64)
        assert len(wire) <= 330 * 1024
        compare(store, page)
        start = page['next_height']
        if not page['more']:
            break
    assert start == 1031


@pytest.mark.parametrize('height,field,value,start', [
    (0, 'block_hash', '11' * 32, 0),
    (0, 'previous_block_hash', '00' * 32, 0),
    (1, 'previous_block_hash', '11' * 32, 0),
    (1, 'previous_block_hash', '11' * 32, 1),
    (1, 'block_hash', 'invalid', 1),
    (1, 'orchard_root', '22' * 32, 1),
    (2, 'orchard_root', '22' * 32, 2),
    (2, 'block_hash', '33' * 32, 2),
])
def test_reject_inconsistent_checkpoints_without_changing_v2(store, height, field, value, start):
    tip = seed(store, [1, 0, 1])
    key = index.BLOCK + index.pack_u32(height)
    block = json.loads(store.get(key))
    block[field] = value
    store.put(key, index.encode(block))
    with pytest.raises(ValueError):
        index.read_compact_range_v3(store, start, 3, tip)
    assert index.read_compact_range(store, start, 3, tip)['api_version'] == 2


@pytest.mark.parametrize('bad', [
    None, b'short',
    index.serialize_action(replace(action(0, 0, 0), ephemeral_key=bytes(86)))[:234],
    index.serialize_action(replace(action(0, 0, 0), action_version=2)),
    index.serialize_action(action(0, 0, 2**32)),
    index.serialize_action(action(0, 1, 0)),
    index.serialize_action(action(1, 0, 0)),
])
def test_reject_incomplete_or_inconsistent_action(store, bad):
    tip = seed(store, [1])
    key = index.action_key(action(0, 0, 0))
    if bad is None:
        store.delete(key)
    else:
        store.put(key, bad)
    with pytest.raises(ValueError):
        index.read_compact_range_v3(store, 0, 1, tip)


LIBRARY = os.environ.get('NITO_ORCHARD_LIBRARY')


@pytest.mark.skipif(not LIBRARY, reason='pinned native Orchard library required')
@pytest.mark.parametrize('coin,activation', [(Nito, 1_165_432), (NitoTestnet, 0)])
def test_first_active_block_matches_v2_on_both_networks(store, coin, activation, monkeypatch):
    # Local index fixtures. The server obtains the actual boundary from Core.
    monkeypatch.setenv('NITO_ORCHARD_LIBRARY', LIBRARY)
    genesis = coin.GENESIS_HASH
    checkpoint = index.initialize_index(store, activation, None, coin.NET, genesis)
    assert checkpoint['height'] == activation - 1
    assert not index.read_compact_range_v3(store, activation, 1, None)['blocks']
    if activation:
        with pytest.raises(ValueError, match='precedes'):
            index.read_compact_range_v3(store, activation - 1, 1, None)
    base = bytes(range(32)) if activation else None
    tip = 'cd' * 32 if activation else genesis
    blocks = [(activation, bytes.fromhex(tip)[::-1], [action(activation, 0, 0)])]
    with store.write_batch() as batch:
        index.write_private_index(store, batch, blocks, [], activation,
                                  coin.NET, genesis, activation, base)
    page = index.read_compact_range_v3(store, activation, 1000, tip)
    assert page['activation_height'] == activation and page['count'] == 1
    assert page['blocks'][0]['previous_block_hash'] == (base[::-1].hex() if base else None)
    compare(store, page)


@pytest.mark.skipif(not LIBRARY, reason='pinned native Orchard library required')
def test_activation_and_reorg_preserve_v2_storage(store, monkeypatch):
    monkeypatch.setenv('NITO_ORCHARD_LIBRARY', LIBRARY)
    index.initialize_index(store, 5, None, 'regtest', '00' * 32)
    assert index.read_compact_range_v3(store, 5, 1, None)['blocks'] == []

    def write(blocks, deletes, height):
        with store.write_batch() as batch:
            index.write_private_index(store, batch, blocks, deletes, height,
                                      'regtest', '00' * 32, 5, bytes([4]) * 32)

    write([(5, bytes([5]) * 32, [action(5, 0, 0)]), (6, bytes([6]) * 32, [])], [], 6)
    tip = index.read_state(store)['block_hash']
    with pytest.raises(ValueError, match='precedes'):
        index.read_compact_range_v3(store, 4, 2, tip)
    compare(store, index.read_compact_range_v3(store, 5, 2, tip))
    store.delete(index.BLOCK + index.pack_u32(4))
    compare(store, index.read_compact_range_v3(store, 5, 2, tip))
    write([], [6], 5)
    write([(6, bytes([7]) * 32, [action(6, 0, 1)])], [], 6)
    with pytest.raises(ValueError, match='stale'):
        index.read_compact_range_v3(store, 6, 1, tip)
    page = index.read_compact_range_v3(store, 6, 1, '07' * 32)
    assert page['action_count'] == 2
    compare(store, page)
    store.delete(index.BLOCK + index.pack_u32(5))
    with pytest.raises(ValueError, match='missing private block checkpoint'):
        index.read_compact_range_v3(store, 6, 1, '07' * 32)
