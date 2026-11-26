# PersistKV

A persistent, crash-safe key-value database written from scratch in Python, with a Redis-compatible (RESP) network server. The unmodified `redis-cli` and `redis-py` clients can talk to it.

Built as a 7th-semester B.Tech final-year project (Engineering College, Ajmer). **Version 0.2.0 — all planned phases are implemented and tested (125 tests).**

![architecture](docs/img/architecture.png)

## What it is

- **Storage engine:** one append-only file, indexed by a copy-on-write **B+ tree**. Nothing in the data area is ever modified in place.
- **Atomic commits:** new nodes are fsynced first, then one of **two CRC-protected superblock slots** is written. A crash leaves either the old or the new state, never a mix; a torn superblock write falls back to the previous commit.
- **Write-ahead log:** a write is acknowledged after one small sequential sync. The tree is checkpointed periodically; recovery replays the log.
- **Redis-compatible server:** asyncio, RESP2 plus the minimum of RESP3, 20 commands, transactions (`MULTI/EXEC`), and group commit (one fsync per network read).
- **Snapshot readers:** lock-free, read-only handles that see a consistent committed snapshot while a writer keeps working.
- **Compaction and range scans:** `compact()` rebuilds a packed tree and swaps it in atomically; `range()` / the `RANGE` command give sorted scans.

It is **wire-compatible with Redis for a defined subset**, not a Redis clone. See [Limitations](#limitations).

## Quickstart

```powershell
# Windows PowerShell (Linux/macOS: python -m venv .venv && source .venv/bin/activate)
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -e ".[dev]"

pytest -q                 # 125 tests, including crash-injection tests
python demo.py            # data survives a simulated restart
python bplus_demo.py      # watch the B+ tree split as keys are inserted
```

### Run the server

```powershell
python -m persistkv.server --db C:\temp\persistkv\data.db --port 6380
```

(`persistkv-server` is installed as a console script too.) Then, from another terminal:

```powershell
redis-cli -p 6380
# or:
python -c "import redis; r=redis.Redis(port=6380, decode_responses=True); print(r.ping(), r.set('name','sakshya'), r.get('name'))"
```

| Flag | Meaning |
|---|---|
| `--db PATH` | database file (required); also creates `PATH.wal` and `PATH.lock` |
| `--host`, `--port` | default `127.0.0.1` and `6380` (not 6379, so it can sit beside a real Redis) |
| `--no-wal` | commit the tree on every write instead of using the log |
| `--checkpoint-mb N` | checkpoint when the WAL exceeds N MB (default 4) |
| `--index bplus\|bst`, `--order N` | only needed when creating a file; recorded in the file afterwards |
| `--log-level` | `DEBUG`, `INFO`, ... |

Stopping with Ctrl+C does a final checkpoint and releases the lock. `--host 0.0.0.0` exposes the server to your network and there is **no authentication or TLS**; use it only on a trusted network.

### Supported commands

`PING ECHO SET GET DEL EXISTS MGET MSET KEYS DBSIZE RANGE MULTI EXEC DISCARD COMMAND CLIENT SELECT HELLO INFO QUIT`

Every write is durable before its reply is sent. `DEL` and `MSET` with several keys are atomic, and `MULTI/EXEC` runs as one batch with one sync. `RANGE start end [LIMIT n]` is PersistKV-specific (use `-` / `+` for unbounded). Details: [`docs/protocol-spec.md`](docs/protocol-spec.md).

## Using it as a library

```python
from persistkv.storage.database import Database

with Database("data.pkv", wal=True) as db:      # index kind and order are recorded in the file
    db.set("foo", "bar")
    db.mset([("a", "1"), ("b", "2")])           # atomic batch
    db.sync()                                   # durable now (WAL fsync)
    print(db.get("foo"), list(db.range("a", "b")))
# leaving the block checkpoints and releases the lock

reader = Database("data.pkv", readonly=True)    # lock-free snapshot reader
reader.refresh()                                # move to the newest committed state

db = Database("data.pkv", wal=True)
db.compact()                                    # reclaim append-only garbage (B+ tree files)
```

| Method | Notes |
|---|---|
| `get`, `set`, `delete`, `mget`, `mset`, `keys`, `items`, `range`, `len(db)`, `key in db` | `get`/`delete` raise `KeyNotFoundError` on a missing key |
| `sync()` | durability point: WAL fsync (without a WAL it is the same as `commit()`) |
| `commit()` | checkpoint: fsync the tree, flip the superblock, reset the WAL |
| `refresh()` | read-only handles: move to the newest committed snapshot |
| `compact()` | rewrite a packed file and swap it in; readers must reopen afterwards |
| `close(commit=True)` | other errors: `DatabaseLockedError`, `CorruptDatabaseError`, `ReadOnlyError`, `WALError` |

Keys and values are `str` (UTF-8 on disk).

## Durability model

- Without the WAL, a write is durable after `commit()`.
- With the WAL (`wal=True`, the server default), a write is durable after `sync()`.
- `set()`/`delete()` apply to the instance immediately, but readers see only committed (checkpointed) state.
- Acknowledged writes survive process crashes at any tested point (see [Testing](#testing)). Surviving real power loss additionally depends on the disk honouring fsync.

![write path](docs/img/writepath.png)

## Project layout

```
persistkv/
  storage/
    binary_format.py    # superblock v2 (two CRC slots) + legacy v1 + BST node format
    bplus_format.py     # B+ tree leaf/internal node (de)serialization
    storage.py          # file I/O, append cursor, atomic commit, lock file, read-only mode
    bplus_tree.py       # copy-on-write B+ tree (default) + bulk loader
    tree.py             # copy-on-write BST (fallback / comparison baseline)
    database.py         # public Database API: WAL, batches, snapshot readers, range, compact
    errors.py           # KeyNotFoundError, CorruptDatabaseError, DatabaseLockedError, ReadOnlyError
  wal/wal.py            # write-ahead log: CRC records, replay, torn-tail repair
  protocol/
    resp.py             # incremental RESP parser + encoders
    commands.py         # command table, Store adapter, transactions, group commit
  server.py             # asyncio server and CLI
  _faults.py            # crash-injection hook used by the tests
tests/                  # 11 files, 125 tests
benchmarks/bench.py     # durable SET / GET / batch vs SQLite (and Redis, over the network)
docs/                   # specs, benchmarks, limitations, diagrams
.github/workflows/ci.yml
demo.py  bplus_demo.py
```

## Testing

```powershell
pytest -q
```

| Area | What is checked |
|---|---|
| Storage and B+ tree | splitting, deletion, range order, durability, BST/B+ parity |
| Superblock v2 and locking | torn-slot fallback, corruption detection, legacy upgrade, lock behaviour, read-only |
| WAL | replay, torn tail, bit flips, atomic batches, stale records, foreign logs, auto-checkpoint |
| Crash injection | a child process is killed at exact points (before/after data fsync, mid superblock write, after WAL fsync, mid checkpoint, before compaction swap); the reopened database must equal a legal state |
| Model test | random operations and clean/unclean reopens compared with a Python dict |
| Snapshot readers | one writer against several readers; no torn snapshots |
| Protocol | parser fuzzing and every-byte splits, command replies, `redis-py` over real sockets, the real engine |

The official `redis-cli` (Redis Docker image) was also run manually against the server, including transactions and a restart. Crash tests kill processes; they do not simulate OS-level power loss. CI runs the suite on Linux and Windows.

## Benchmarks

`python benchmarks/bench.py [--resp-port 6380] [--redis-port 6379]`. Embedded API, 2,000 operations, 100-byte values, median of 3 runs (i5-13500H, NVMe SSD, Windows 11, Python 3.12):

| Workload | PersistKV + WAL | SQLite (WAL, `synchronous=FULL`) |
|---|---|---|
| Durable SET | ~3,700 ops/s | ~7,500 ops/s |
| GET (random) | ~17,900 ops/s | ~124,000 ops/s |
| SET in batches of 100 | ~9,200 ops/s | ~151,000 ops/s |

PersistKV is pure Python and copies a leaf-to-root path on every write, so it is far slower than SQLite and Redis except on durable single writes, where it is within about 2x of SQLite. Network results against Redis, with the caveats that matter (different disks, Docker), are in [`docs/benchmarks.md`](docs/benchmarks.md). Do not read them as "faster than Redis".

## Design notes

- **Copy-on-write and append-only** make atomic commit simple: old nodes are never mutated, so a crash can only leave extra unreferenced bytes at the end of the file (reclaimed by compaction), never a torn node.
- **Two superblock slots with CRCs** remove the single point of failure of a one-block commit: each commit writes the inactive slot, and open takes the valid slot with the highest transaction id.
- **Why a WAL on top of copy-on-write?** Not for atomicity. It makes durability cheaper (one small sequential write and sync instead of a path rewrite and two syncs), allows group commit, and gives a clean committed/in-flight boundary.
- **Group commit:** all commands from one network read share one sync, and replies are sent only after it completes.
- **Concurrency:** single writer (non-blocking lock on `<db>.lock`, so the data file stays readable on Windows) and any number of lock-free snapshot readers. Nodes are immutable, so a reader's pinned root is a consistent snapshot.
- **Why B+ tree over a BST:** the branching factor keeps height near log(n)/log(order), and a plain BST degrades to O(n) on sorted inserts. The BST is kept as a selectable fallback and baseline.
- **A bug found by testing:** the first B+ tree linked leaves with `next_leaf` pointers for range scans. Under copy-on-write those pointers go stale (a rewritten leaf gets a new address, and its neighbour isn't on the copied path). A shuffled-insert test caught missing entries; scans now walk parent-to-child links, which path copying keeps consistent.
- **Format versioning:** the index kind, order, transaction id, last WAL position and a database salt are recorded in the superblock. Old (v1) files are upgraded on first open.

## Limitations

- B+ tree deletion does not rebalance underfull nodes (correct, but sparse); `compact()` restores a packed tree. The file grows until compaction, and compaction is B+ tree only.
- One process and one event loop; storage calls are synchronous inside it. Snapshot readers exist at the storage level, not as a parallel read path in the server.
- Strings only. No authentication, TLS, replication, pub/sub or Lua. `KEYS` is O(n).
- `MULTI/EXEC` has no rollback if a queued command fails at execution time (as in Redis).
- Tree nodes are not individually checksummed (the superblock and WAL records are).
- Not tested against real power loss or disks that ignore fsync.
- Much slower than native C systems; no decoded-node cache.

More in [`docs/limitations.md`](docs/limitations.md).

## Documentation

- On-disk format v1 and v2, WAL, compaction: [`docs/storage-format-spec.md`](docs/storage-format-spec.md)
- Network protocol as implemented: [`docs/protocol-spec.md`](docs/protocol-spec.md)
- Benchmarks and caveats: [`docs/benchmarks.md`](docs/benchmarks.md)
- Limitations: [`docs/limitations.md`](docs/limitations.md)
- Implementation notes: [`docs/implementation-notes.md`](docs/implementation-notes.md)
- Changes: [`CHANGELOG.md`](CHANGELOG.md)

## Windows notes

Keep database files outside OneDrive-synced folders (for example `C:\temp\persistkv`): sync can lock files or add delays. If a killed server leaves a stray `python.exe`, stop it before reopening the database; a second writer fails immediately with `DatabaseLockedError`.

## Project team

Sakshya Raghav (23CS101), Krishna Mathur (23CS53), Devendra Bajiya (23CS26). Supervisor: Dr. Harji Ram Choudhary, Assistant Professor, Computer Science & Engineering Department, Engineering College, Ajmer. Started 26 July 2026.