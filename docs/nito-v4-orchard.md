# Nito V4 light-client protocol

The native Orchard builder targets Core
`1786d96b8c8d122c38cff570379039934922f7b2`. The Orchard FFI source is unchanged
between that revision and the currently qualified Core line.
Core source, its consensus constants and its locked cryptographic dependencies
define this contract. API version 2 and database schema 2 replace the previous
compact double-SHA256 index. No public service deployment is implied by this
source release.

## Installation and indexes

Use Python 3.12 for the qualified environment, LevelDB, a fully synchronized
archival Nito Core V4 node and a locally built Orchard shared library:

```sh
python -m venv .venv
. .venv/bin/activate
pip install -e '.[test]'
python tools/build_orchard.py /path/to/core /path/to/orchard-build
export NITO_ORCHARD_LIBRARY=/path/to/orchard-build/target/release/libnito_orchard_ffi.so
export PYTHONPATH=src
pytest tests -q --asyncio-mode=auto
```

On Windows the library is `nito_orchard_ffi.dll`; on macOS it is
`libnito_orchard_ffi.dylib`. The builder reads the exact Git revision above,
exports only its Rust crate into a separate directory, changes only the library
output type to `cdylib, rlib`, and builds with `--locked` and two compilation
jobs. It records the input file hashes in `provenance.json`. No Core checkout
file or consensus dependency is changed. Keep this binary out of source Git.
Use an absolute library path because ElectrumX changes its working directory.

| Core setting | Requirement |
| --- | --- |
| `txindex=1` | Required for arbitrary historical raw transaction requests through the existing Electrum API. |
| `orchardindex` | Independent of this index. ElectrumX reconstructs public data from raw blocks. Qualification explicitly uses `orchardindex=0`. Core wallet recovery can require its own index. |
| `coinstatsindex=1` | Recommended for public pool accounting. Core can fall back to a UTXO scan without it; that fallback is expensive. |
| `prune=0` | Required for this supported configuration. Initial replay and deep recovery need historical blocks. Pruned operation is not qualified or advertised. |

Set `COIN=Nito`, `NET=mainnet`, `testnet`, `signet` or `regtest` and the
corresponding daemon. Genesis hashes distinguish networks; testnet and Signet
share the transparent address HRP but are different chains. Default Signet is
covered by the network definition; a custom challenge requires separate trust
configuration. Do not expose Core RPC or ElectrumX administrative RPC publicly.

### Recommended Nito session limits

For a public Nito server, start with these environment settings and measure
the effect on your hardware. The ElectrumX defaults remain unchanged.

```ini
COST_SOFT_LIMIT=3000
COST_HARD_LIMIT=10000
REQUEST_SLEEP=1000
INITIAL_CONCURRENT=10
BANDWIDTH_UNIT_COST=5000
```

The higher soft threshold and shorter maximum delay reduce throttling when
several wallets share a subnet or reconnect in quick succession. As the
effective cost rises from 3,000 to 10,000 points, the server reduces
concurrency from ten requests toward zero and adds up to 1,000 ms of delay
per request. The hard limit still disconnects overloaded sessions. Transport
traffic costs one point per 5,000 bytes. Each script lookup retains its own
cost. A packed page costs 1.25 points plus 0.01 per returned block and one
point per 100,000 Base64 characters, in addition to transport charges.

Expect higher peak CPU use when many clients start together. Monitor memory,
CPU, RPC latency, queued work and disconnects. On constrained hosts, reduce
concurrency or restore the default soft threshold of 1,000 and maximum delay
of 2,500 ms. Keep connection and bandwidth limits at the network edge,
especially when a reverse proxy hides client addresses from subnet grouping.
For example, set `CACHE_MB=256`, `MAX_SEND=2000000`, `MAX_RECV=1000000`,
`REQUEST_TIMEOUT=30`, `RAYON_NUM_THREADS=2` and `ANON_LOGS=1` as resources
permit. The server never generates Orchard proofs.

## Wire format and byte order

Transparent transactions retain their V3 format. Extended transactions use
`00` followed by flags: `01` transparent witness, `02` private effects,
`04` private authorization. Effects precede transparent witness; authorization
follows it; locktime is last. Private-only transactions may have empty vin and
vout. Effects have version 1, flags masked by 3, anchor, signed 64-bit value
balance and 1–50 actions. Each action has version 1, four 32-byte fields
`cv/nullifier/rk/cmx`, and CompactSize-prefixed 32/580/80-byte ciphertext fields.
Authorization has one 64-byte signature per action, a proof of
`2720 + 2272 * action_count` bytes, and a 64-byte binding signature.

The txid hashes serialization including effects and flag `02`, excluding both
kinds of authorization. The wtxid hashes all transaction bytes. Virtual size
is `ceil((3 * stripped_size + total_size) / 4)`. Canonical CompactSize,
truncation, unsupported versions/flags, superfluous witness records and size
inconsistencies are checked before indexing. This parser does not replace
Core's consensus, curve-point, proof or signature validation.

Block hashes and txids use conventional reversed display hex. Orchard fields
(`cmx`, nullifier, anchor and path elements) use raw 32-byte hex in the native
Orchard little-endian encoding. Do not reverse them as if they were RPC uint256
display strings. Compact ciphertext is the first 52 encrypted bytes; view tag
is its first byte XOR `02`. Action order is block transaction order followed
by action order; `commitment_index` is zero-based across the active chain.

## Version 2 RPC contract

All parameters are positional JSON-RPC parameters. No method takes an address,
seed, spending key or viewing key. Amounts are integer nitoshi, never binary
floating-point calculations; JavaScript clients must decode large JSON integers
without loss (for example, into BigInt using a lossless parser).

| Method | Parameters | Result |
| --- | --- | --- |
| `blockchain.nito.private.v2.get_state` | none | Index state plus observed daemon height and height-based `synced` indicator. |
| `blockchain.nito.private.v2.get_compact_range` | `start_height, count, expected_tip?` | Complete block records, including empty blocks, and `next_height`. |
| `blockchain.nito.private.v2.get_nullifiers` | `nullifiers, expected_tip?` | Public active-chain inclusion status keyed by raw nullifier hex. |
| `blockchain.nito.private.v2.get_witness` | `position_or_cmx, expected_tip?` | A real 32-level Orchard authentication path at the indexed tip. |
| `blockchain.nito.private.v2.mempool.subscribe` | none | Current mempool revision, or `null` while unavailable. Enables change notifications on this connection. |
| `blockchain.nito.private.v2.mempool.read` | `after?, target?, page?` | One page of the current snapshot or of changes since a revision. |
| `blockchain.nito.private.get_pools` | none | Core `getorchardpools` result. |
| `blockchain.nito.get_orchard_pools` | none | Alias of the same pool endpoint. |

When the confirmed Orchard index is available, responses to `get_state`,
`get_compact_range`, `get_nullifiers` and `get_witness` include
`api_version=2`, `network`, `genesis_hash`, `activation_height`,
`height`, `block_hash`, `previous_block_hash`, `action_count`, `orchard_root`,
`tree="orchard"`, `hash="sinsemilla"`, `depth=32`,
`commitment_encoding="raw-le"`, and `available=true`. These identify one
committed database snapshot; the root is defined even for an empty tree.
In transparent-only mode, `get_state` returns `available=false`. It can also
return `available=false` before activation if the index has yet to be initialized.
Use `block_hash` to check the indexed tip. The `synced` flag reports height
synchronization and can be true while the activation checkpoint is pending.

Ranges require non-negative integer height and integer `count` in 1–1000.
They return at most 2000 actions, stopping at a block boundary. If a single
block exceeds the cap the request fails explicitly; no partial block is
returned. Advance using `next_height`, not the requested count. `count` in the
response is the actual number of returned blocks; `more` indicates whether the
indexed snapshot contains further heights. At `height+1` a range is empty;
beyond that it is an error. Each block contains its hash, predecessor hash,
end-of-block root/count and ordered `actions`.

Nullifier queries accept at most 4096 fixed-length values. `spent=false` means
the confirmed index has no record of that nullifier through the response height.
A pending transaction can still spend the note. Wallets can check for pending
spends locally by matching nullifiers from the mempool feed.

A witness adds `commitment_index`, `cmx`, `auth_path` (leaf level first), and
`spend_compatible=true`. An ambiguous cmx lookup fails; use the position.
The witness root must equal the client's locally reconstructed tree at that
same block. The server offers current-tip witnesses, not arbitrary historical
anchors. A previously valid anchor can become invalid after a reorganization.

Pass the `block_hash` from `get_state` as `expected_tip` across a scan. Any tip
change, including normal growth, then returns a stale-tip error; obtain a new
state, check the saved height/hash against the active chain and resume or rewind.
This conservative token avoids mixing snapshots. RPC code 1 reports invalid,
unavailable or stale private requests; code 2 reports daemon failures. Existing
Electrum transport limits/rate accounting still apply. Errors never imply an
empty successful page. To follow the confirmed index, subscribe to
`blockchain.headers.subscribe` and call `get_state` when the tip changes. To
follow pending transactions, use the [Orchard mempool subscription](#unconfirmed-orchard-transactions).

The unversioned state/range/nullifier names are transitional aliases returning
v2 results. The old `private.get_witness` explicitly errors. The obsolete
`electrumx-compact-cmx-v1` / double-SHA256 proofs are neither served nor accepted
as Orchard witnesses.

## Compact range v3 and grouped subscriptions

These are independent optional transports on Nito networks. Discover them on
each connection using `server.features` after checking the genesis hash. Clients
can continue using the v2 methods and ordinary script subscriptions. Upgrading
requires neither reindexing nor a consensus change.

The feature flags describe server support. Read `v2.get_state` to check index
availability and synchronization before requesting a range. With a
transparent-only Core, grouped subscriptions still work. With Orchard
available, use the activation height reported by Core through ElectrumX.
Testnet starts at genesis, with a null parent. On Mainnet the first active
block is 1,165,432 and its parent is the checkpoint at 1,165,431. A wallet
may wait for another confirmation before scanning, but it must include the
activation block. Never infer the start height from the server version.

### Download confirmed Orchard actions

When `nito_orchard_compact_v3` is true, use
`blockchain.nito.private.v3.get_compact_range` with three positional parameters.

1. Read the synchronized v2 state. Record the tip hash, height, action count
   and root. Begin at the activation height or a verified checkpoint's successor.
2. Send `[start_height, count, expected_tip]`. The height is a nonnegative uint32,
   count is 1 to 1,000 blocks, and the required tip is the current block hash
   as 64 lowercase hex characters. It is the same for every page of the snapshot.
3. Expect the v2 range fields with `api_version` equal to 3, plus `last_header`.
   The server reads this 80-byte header from its header store and supplies 160
   hex characters. Verify its reversed double-SHA256 digest against the final
   block hash on this page. The server checks checkpoint continuity and
   verifies the terminal header hash and parent. It rechecks the indexed tip
   after reading the header. Keep the independent initial and final tip checks.
4. Verify continuity and process every block. Advance to `next_height`, never
   by the requested count. Each page contains at least one complete block,
   up to 2,000 actions, and a JSON result of at most 330 KiB. Use a single
   request with a short numeric ID. The server budgets 128 bytes for its
   JSON-RPC envelope within that limit. Batch framing and unusually long IDs
   are subject to the transport's separate `MAX_SEND` limit.
   A request past the tip or a block that cannot fit fails.
   Never interpret an error as an empty block.
5. On a changed tip, read fresh state and verify the last accepted checkpoint
   before reusing it. Reject inconsistent data. Only an unsupported method
   warrants switching to v2 during a scan.

Each block retains its cumulative `action_count`. The `actions` field is one
standard padded Base64 string, empty for an empty block. Decode it once. For
each successive 185-byte record read the following fields in order.

| Offset | Bytes | Field | Encoding |
| ---: | ---: | --- | --- |
| 0 | 1 | action_version | 1 |
| 1 | 4 | commitment_index | Unsigned little-endian position across the whole tree |
| 5 | 32 | txid | Display order, as in the v2 hexadecimal txid |
| 37 | 32 | nullifier | Raw bytes |
| 69 | 32 | cmx | Raw bytes |
| 101 | 32 | ephemeral_key | Raw bytes |
| 133 | 52 | compact_ciphertext | Raw bytes |

For example, a cumulative count moving from 40 to 42 requires exactly 370
decoded bytes, with indices 40 and 41. Reject noncanonical Base64, other
versions, gaps, incorrect counts, invalid parent hashes or a wrong root.
The client uses the same local decryption and tree logic as v2. The format
exposes public chain data only. It never requires wallet keys. The trust
assumptions in **Client responsibilities and trust** still apply.

### Subscribe to transparent addresses

When `nito_scripthash_subscribe_many` is 20, call
`blockchain.nito.scripthash.subscribe_many` with one positional argument,
an array of 1 to 20 distinct lowercase hex script hashes. Each is 64 characters.
The result is an array of objects with `scripthash` and `status` in input order.
The status is the usual 64-character hexadecimal history digest or explicit
JSON null for an unused address. Reject missing, repeated or misplaced rows.
The server validates the entire list before lookup. It rechecks each internal
key before installing the watch to catch conflicts with concurrent calls.

Install listeners before the call. A completed address may receive an ordinary
`blockchain.scripthash.subscribe` notification before the rest of the batch
finishes. Preserve that update. If a later read fails, some watches may already
be active and the failed call establishes no empty addresses. Reconcile on
retry. Resubscribe on reconnect. Each lookup retains its normal resource cost.
Server-side work within a batch is sequential. Clients should bound in-flight
batches to two. Remove individual watches with `blockchain.scripthash.unsubscribe`
where supported by the negotiated protocol. Grouping makes it easier for the
server to associate transparent scripts in a request. Orchard scanning and
decryption stay local and require no disclosure of viewing keys.

## Persistence and migration

Schema 2 stores all block checkpoints, actions, nullifiers and complete Orchard
subtrees in the same atomic LevelDB batch as transparent UTXO state. Readers
hold the same lock across each response. Pending private queues are cleared
only after commit. Appends and witnesses use bounded tree-depth work instead
of loading the entire commitment history. Rollback removes the indexed suffix,
including empty-block checkpoints, nullifiers, cmx positions and subtrees.
An equal-height or shorter daemon tip is also checked without waiting for a
forward block. Uncommitted data is replayed after a restart.

Core capability is negotiated at startup, never inferred only from its version
string. ElectrumX first consumes `privateTxActivationHeight` and `activated`
from the lightweight `getblockchaininfo` response when present. Only when those
fields are both absent does it make one `getorchardpools` fallback request. A
daemon exposing neither capability is treated as Core v3. Core v3 opens the
existing database in transparent-only mode, does not load the Rust Orchard
library, and leaves all Orchard keys alone.

For Core v4, schema 2 can be added to an existing transparent database. The
empty Orchard tree is anchored at `activation_height - 1`. If the transparent
tip is still below that checkpoint, the schema is initialized immediately with
a pending null block hash and is reported synchronized; no transparent block is
replayed. At the checkpoint height it is temporarily unsynchronized until the
real active-chain hash is bound atomically, before any activation block is
indexed. Existing ElectrumX UTXO database version 8 is upgraded to version 9 by
an atomic metadata update only; live transparent `u`/`h` keys and history are
not rewritten.

If the transparent
tip is already beyond activation, ElectrumX fetches and parses only blocks from
activation through that tip, writing Orchard checkpoints in durable 50-block
batches. Transparent history, UTXOs, metadata and transaction files are not
rebuilt. A restart resumes from the last committed Orchard checkpoint.

An obsolete or incomplete Orchard schema triggers the same Orchard-only repair.
For an explicit operator reset, stop the service and start it once with a unique
non-empty `NITO_ORCHARD_REPAIR` token. Only `OV`, `OS`, `OR`, `QS` and the
`QB`/`QN`/`QC`/`OB`/`ON` Orchard key spaces are deleted; a completed token is
recorded so reopening the database does not repeat the reset. Keep the same token
after an interruption to resume from the last durable checkpoint, then remove
the environment variable after success.

Repair requires Core to retain every block from activation through the current
transparent tip. A missing historical block produces an explicit pruned/missing
block error and leaves the transparent database usable and unchanged. Point the
server at an archival Core or restore the missing block data, then restart.
Deleting the full ElectrumX database and replaying from genesis is a last-resort
corruption recovery procedure, not the normal V3-to-V4 migration path. LevelDB
is the qualified storage engine; RocksDB is not claimed as qualified.

## Client responsibilities and trust

The 80-byte Nito header contains the transaction Merkle root; it has no
dedicated Orchard root field. A transaction inclusion proof authenticates its
effects through txid, but does not by itself prove that a compact server has
provided every Orchard action in the chain. A consistently fabricated compact
history/root cannot be ruled out by checking only server-provided witnesses.

A client checks network/genesis, contiguous heights and positions, parent
hashes, local note commitments, local nullifiers, tree roots, path depth/order,
amount conservation and fees. It must validate headers/PoW against a trusted
checkpoint and verify relevant transaction inclusion proofs. To establish
history completeness independently it needs full relevant blocks/transaction
lists tied to those headers and replay of every action, or a separate trusted
checkpoint/source. Cross-checking independent servers detects some omissions
but is not a cryptographic completeness proof. Pool amounts are accounting
from the daemon, not wallet balances or header-authenticated supply proofs.

The external qualification clients perform local scanning, decryption, tree
replay, witness checks, transaction construction and reorg replay. They are not
part of this server repository. Their qualification uses a trusted local Core
and checks real transaction inclusion. A production wallet still needs its own
SPV/checkpoint and freshness policy.

Prefer downloading whole compact ranges and tracking their nullifiers locally
over querying only wallet-owned nullifiers or notes. Such selective queries,
timing and transaction broadcast can correlate users. Nito defaults to anonymous
connection logs; anonymous mode also omits broadcast txids/errors from session
logs. Do not enable request-body/access logging in a reverse proxy. Encryption
protects transport, not the server's observations.

## Server-only boundary

ElectrumX parses the public Orchard action encoding and stores only the public
fields required for compact synchronization, nullifier tracking, checkpoints
and witnesses. It never accepts or stores a seed, spending key, full viewing
key, decrypted note, decrypted private amount, wallet identifier, or ownership
association. Address encoding, trial decryption, balance calculation, note
selection, proof creation and signing belong to wallet implementations.

The server uses Core's pinned `nito_orchard_ffi` only for public Orchard tree
operations: Sinsemilla roots, subtree nodes and witness paths. No wallet
cryptographic API or browser artifact is part of this repository.

## Public accounting

Both pool aliases relay `getorchardpools` with a shared 10-second cache and
single-flight requests. Compare `blocks` **and** `bestblockhash` before combining
values with an index snapshot; retry after the cache expires if they differ.
The server checks integer types and the equation:

```text
transparent.chainValueNitoshi + orchard.chainValueNitoshi = total.chainValueNitoshi
```

This is confirmed live value, not necessarily theoretical cumulative issuance.
Unspendable genesis value, destroyed outputs and unclaimed rewards explain
differences. Mempool balances are separate.

## Unconfirmed Orchard transactions

Two optional methods under `blockchain.nito.private.v2.mempool.` expose the local
Core mempool on the same Electrum connection. This view is shared across clients
and kept in RAM. It becomes available once the active Orchard index and Core
agree on the chain tip and the mempool poll is complete.

* `subscribe()` returns an opaque revision string (32 lowercase hexadecimal
  characters), or `null` while the feed is unavailable, including before Orchard
  activation. The subscription stays active on the open connection. A notification
  uses the same method name and carries the new revision or `null` as its only
  parameter. When a revision arrives, call `read` to fetch the changes.
* `read(after=null, target=null, page=0)` returns `revision`, `latest`, `tip`,
  `sample`, `rows` and `next`. Start with null cursors for a full snapshot,
  including transactions already present when connecting. Supply the last
  installed revision as `after` for its immediate successor. Across pages,
  keep `after` unchanged, pin `target` to the returned `revision`, and use the
  returned `next` integer until null. Apply only complete revisions. Continue
  until `revision == latest`. Reading from the current revision yields no rows.
  `sample` counts completed, available polls in this server process, including
  polls with unchanged membership. It is not a persistent cursor.
* Each row is `[txid, payload]`. A null payload removes the transaction. A
  non-null payload is standard base64 of consecutive 148-byte public actions
  in transaction order: nullifier (32), cmx (32), ephemeral key (32), and
  compact ciphertext (52). There are no commitment positions in this view.
  Trial-decrypt locally and match public nullifiers to locally held notes.
* Match the final page's `tip` to the confirmed compact index tip before
  displaying the combined balance. A removal can represent mining, replacement
  or eviction. Reconcile the confirmed scan first, then replace the pending
  effects atomically. Pending outputs have no witness and are not spendable.
* The server retains eight revisions, budgets 48 KiB per page for compact rows,
  and caps the live encoded entries at 8 MiB. The process also uses memory for
  metadata and retained revisions. If the live set exceeds the budget, the
  view becomes unavailable instead of returning a partial balance. An expired
  cursor or a server restart requires a fresh snapshot. On unavailable data or
  an older server without these methods, wallets can still show confirmed data.
* Large pages share an egress budget of 8192 KiB/s, adjustable with the positive
  integer `NITO_MEMPOOL_BULK_KIB_PER_SEC`. A 96 KiB burst is allowed. Pages below
  4 KiB, change notifications and standard Electrum traffic bypass this queue.

## Reproducible server qualification

Run the focused parser, index, schema and reorganization tests before the full
suite. `tools/qualify_core_compat.py` exercises one transparent database across
real Core v3 and v4 processes. `tools/qualify_operations.py` compares an
Orchard-only schema migration and interrupted repair with a fresh Orchard index.
`tools/qualify_disk_full.py` and `tools/qualify_disk_service.py` exercise bounded
ENOSPC recovery. These tools contain no wallet keys, decryption or proof logic.

Transaction-level qualification uses externally produced, Core-accepted raw
fixtures. For a mixed transaction, verify both the unchanged standard Electrum
script history and the Orchard compact action/checkpoint written by the same
atomic block batch. Keep all runtime data and evidence outside source Git.
