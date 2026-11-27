"""Shared, volatile Orchard mempool revisions. All mutations run on the event loop."""
import asyncio
from base64 import b64encode
from collections import deque
from dataclasses import dataclass
from uuid import uuid4

from electrumx.lib.hash import hash_to_hex_str


def compact_payload(tx):
    effects = getattr(tx, 'private_effects', None)
    if not effects:
        return None
    return b64encode(b''.join(
        a.nullifier + a.cmx + a.ephemeral_key + a.compact_ciphertext
        for a in effects.actions
    )).decode('ascii')


class CompactPage(list):
    __slots__ = ('size',)

    def __init__(self):
        super().__init__()
        self.size = 0


def pages(rows):
    result = [CompactPage()]
    for txid, data in rows:
        cost = 80 + len(data or '')
        if result[-1].size + cost > 48 * 1024:
            result.append(CompactPage())
        result[-1].append((txid, data))
        result[-1].size += cost
    return result


@dataclass
class Revision:
    token: str
    parent: str | None
    tip: str
    snapshot: list | None
    changes: list


class OrchardMempool:
    MAX_BYTES = 8 * 1024 * 1024
    MAX_REVISIONS = 8

    def __init__(self, bulk_kib_per_sec=8192):
        self.bulk_rate = bulk_kib_per_sec * 1024
        self.bulk_lock = asyncio.Lock()
        self.bulk_time = 0.0
        self.bulk_credit = 96 * 1024
        self.records = {}
        self.committed = {}
        self.missing = {}
        self.size = 0
        self.sample = 0
        self.revisions = deque(maxlen=self.MAX_REVISIONS)
        self.added = set()
        self.removed = set()

    @property
    def cursor(self):
        return self.revisions[-1].token if self.revisions else None

    def invalidate(self):
        self.revisions.clear()
        self.committed.clear()
        self.added.clear()
        self.removed.clear()

    def prune(self, live):
        for key in self.records.keys() - live:
            self.size -= len(self.records.pop(key)) + 80
            if key in self.added:
                self.added.remove(key)
            else:
                self.removed.add(key)
        for key in self.missing.keys() - live:
            del self.missing[key]

    def remember(self, key, data):
        if key in self.records:
            return
        size = len(data) + 80
        if self.size + size > self.MAX_BYTES:
            self.missing[key] = size
            return
        self.missing.pop(key, None)
        self.size += size
        self.records[key] = data
        if key in self.removed:
            self.removed.remove(key)
        else:
            self.added.add(key)

    def publish(self, tip):
        if tip is None or self.missing:
            self.invalidate()
            return
        self.sample += 1
        if self.revisions and self.revisions[-1].tip == tip and not (self.added or self.removed):
            return
        if self.revisions:
            for key in self.removed:
                self.committed.pop(key, None)
            for key in self.added:
                self.committed[key] = self.records[key]
        else:
            self.committed = self.records.copy()
        delta = pages([(hash_to_hex_str(k), None) for k in self.removed] +
                      [(hash_to_hex_str(k), self.records[k]) for k in self.added])
        self.revisions.append(Revision(uuid4().hex, self.cursor, tip, None, delta))
        self.added.clear()
        self.removed.clear()

    async def read_for_session(self, after, target, page):
        reply = self.read(after, target, page)
        if not reply['rows'] or reply['rows'].size < 4096:
            return reply
        size = reply['rows'].size
        # A single queue spaces out large replies while leaving the event loop
        # free for transparent clients, notifications and small mempool deltas.
        loop = asyncio.get_running_loop()
        async with self.bulk_lock:
            while True:
                now = loop.time()
                self.bulk_credit = min(96 * 1024, self.bulk_credit +
                                       (now - self.bulk_time) * self.bulk_rate)
                self.bulk_time = now
                if self.bulk_credit >= size:
                    self.bulk_credit -= size
                    break
                await asyncio.sleep((size - self.bulk_credit) / self.bulk_rate)
        return self.read(after, reply['revision'], page)

    def read(self, after, target, page):
        if not self.revisions:
            raise ValueError('Orchard mempool unavailable')
        if type(page) is not int or page < 0:
            raise ValueError('invalid page')
        for token in (after, target):
            if token is not None and (not isinstance(token, str) or len(token) != 32):
                raise ValueError('invalid cursor')
        latest = self.revisions[-1]
        if after == latest.token and target is None and page == 0:
            return dict(revision=after, tip=latest.tip, rows=[], next=None, latest=after, sample=self.sample)
        if target is None and page:
            raise ValueError('pagination requires a revision')
        if after is None and target is None:
            rev = latest
        else:
            rev = next((r for r in self.revisions if
                        (target is None or r.token == target) and
                        (after is None or r.parent == after)), None)
        if rev is None:
            raise ValueError('Orchard mempool cursor expired')
        if after is None and rev.snapshot is None:
            if rev is not latest:
                raise ValueError('Orchard mempool cursor expired')
            rev.snapshot = pages((hash_to_hex_str(k), v) for k, v in self.committed.items())
        batch = rev.snapshot if after is None else rev.changes
        if page >= len(batch):
            raise ValueError('invalid page')
        return dict(revision=rev.token, tip=rev.tip, rows=batch[page],
                    next=page + 1 if page + 1 < len(batch) else None,
                    latest=latest.token, sample=self.sample)
