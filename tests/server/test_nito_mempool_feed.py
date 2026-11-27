import pytest

from electrumx.server.nito_mempool import OrchardMempool


def key(n):
    return n.to_bytes(32, 'little')


def test_snapshot_pagination_and_atomic_replacement():
    feed = OrchardMempool()
    for i in range(400):
        feed.remember(key(i), 'a' * 200)
    feed.publish('tip')
    first = feed.read(None, None, 0)
    target = first['revision']
    live = set(feed.records)
    removed = key(1)
    live.remove(removed)
    feed.prune(live)
    feed.remember(key(500), 'b' * 200)
    feed.publish('tip')
    second = feed.read(None, target, first['next'])
    assert len(first['rows']) + len(second['rows']) > len(first['rows'])
    assert dict(first['rows'] + second['rows'])[removed[::-1].hex()] == 'a' * 200
    delta = feed.read(target, None, 0)
    assert dict(delta['rows']) == {removed[::-1].hex(): None, key(500)[::-1].hex(): 'b' * 200}
    assert feed.read(delta['revision'], None, 0)['rows'] == []
    assert feed.read(None, target, 0)['rows'] is first['rows']


def test_expiry_restart_capacity_and_tip_change():
    feed = OrchardMempool()
    feed.MAX_BYTES = 300
    feed.remember(key(0), 'a' * 100)
    feed.publish('A')
    initial = feed.cursor
    feed.remember(key(1), 'b' * 100)
    feed.publish('A')
    with pytest.raises(ValueError, match='unavailable'):
        feed.read(None, None, 0)
    feed.prune({key(1)})
    feed.remember(key(1), 'b' * 100)
    feed.publish('B')
    with pytest.raises(ValueError, match='expired'):
        feed.read(initial, None, 0)
    restored = feed.cursor
    assert feed.read(None, None, 0)['tip'] == 'B'
    feed.publish('C')
    assert feed.read(restored, None, 0)['rows'] == []
    for i in range(feed.MAX_REVISIONS + 1):
        feed.publish(str(i))
    with pytest.raises(ValueError, match='expired'):
        feed.read(restored, None, 0)
    restarted = OrchardMempool()
    restarted.publish(feed.revisions[-1].tip)
    with pytest.raises(ValueError, match='expired'):
        restarted.read(feed.cursor, None, 0)


def test_removal_cancelled_before_a_completed_poll():
    feed = OrchardMempool()
    feed.remember(key(1), 'abc')
    feed.publish('A')
    initial = feed.cursor
    sample = feed.sample
    feed.prune(set())
    feed.remember(key(1), 'abc')
    feed.publish('A')
    assert feed.cursor == initial
    reply = feed.read(initial, None, 0)
    assert reply['rows'] == []
    assert reply['sample'] == sample + 1


def test_large_shared_pages():
    feed = OrchardMempool()
    for i in range(10000):
        feed.remember(key(i), 'a' * 396)
    feed.publish('T')
    assert feed.revisions[-1].snapshot is None
    first = feed.read(None, None, 0)
    for _ in range(1000):
        assert feed.read(None, None, 0)['rows'] is first['rows']
    assert sum(map(len, feed.revisions[-1].snapshot)) == 10000
    rows = feed.revisions[-1].snapshot
    assert all(sum(80 + len(data) for _, data in page) <= 49152 for page in rows)
    feed.prune({key(0)})
    feed.publish('T')
    delta = feed.revisions[-1].changes
    assert sum(map(len, delta)) == 9999
    assert feed.revisions[-1].snapshot is None
