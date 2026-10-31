# PersistKV

A persistent, crash-safe key-value database with a Redis-compatible (RESP) network protocol — built as a 7th-semester final year project.

## Status: Phase 1b complete (storage engine + B+ tree index)

What exists right now:

- **Append-only on-disk file format** with a fixed superblock (`persistkv/storage/binary_format.py`) holding the current tree root pointer and entry count.
- **Atomic, durable commit** (`persistkv/storage/storage.py`): new data is appended and fsynced *before* the superblock is overwritten, so a crash mid-write can never corrupt the file — a reopen just finds the last good root.
- **Two pluggable, copy-on-write index implementations**, both sitting behind the exact same `Database` API:
  - `persistkv/storage/tree.py` — the original Phase 1 BST prototype.
  - `persistkv/storage/bplus_tree.py` — the Phase 1b B+ tree upgrade, with node splitting on insert and configurable branching factor (`order`). **This is now the default.**
- **Public `Database` API** (`persistkv/storage/database.py`): `get`, `set`, `delete`, `mget`, `mset`, `keys`, `items`, `commit`, `close`. `Database(path, index="bplus"|"bst", order=N)` picks the backend.
- **24 passing tests** across `tests/test_storage_engine.py` (Database-level) and `tests/test_bplus_tree.py` (B+ tree-specific: splitting, deletion, range-scan ordering, durability, and a test that both backends behave identically).
- **`demo.py`** — run it twice in a row to see data persist across a simulated restart.
- **`bplus_demo.py`** — prints the B+ tree's actual structure, level by level, as it grows and splits under a deliberately tiny order. Good for actually *seeing* the data structure work, and a good screenshot for the project report.

## Quickstart

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

pytest -q             # run the test suite
python demo.py          # end-to-end persistence demo
python bplus_demo.py    # watch the B+ tree split as you insert
```

## Project layout

```
persistkv/
  storage/
    binary_format.py    # BST superblock + node record (de)serialization
    bplus_format.py       # B+ tree leaf/internal node (de)serialization
    storage.py             # file I/O, append cursor, atomic commit, locking
    tree.py                 # immutable copy-on-write BST index (Phase 1)
    bplus_tree.py            # immutable copy-on-write B+ tree index (Phase 1b)
    errors.py                 # shared KeyNotFoundError
    database.py                 # public Database API (picks the index backend)
  wal/                            # Phase 2: write-ahead log / crash recovery
  protocol/                       # Phase 3: RESP wire protocol + TCP server
tests/
  test_storage_engine.py
  test_bplus_tree.py
benchmarks/                       # Phase 5: throughput/latency vs SQLite & Redis
docs/
  storage-format-spec.md            # on-disk format spec (matches the implementation)
  protocol-spec-draft.md             # RESP protocol design draft for Phase 3
demo.py
bplus_demo.py
```

## Roadmap (per the project synopsis's 14-week plan)

| Phase | What | Status |
|---|---|---|
| 1–2 | Literature review, requirement analysis, storage format & protocol design | Done -- `docs/storage-format-spec.md` (matches implementation), `docs/protocol-spec-draft.md` (design draft for Phase 3) |
| 1 | Storage engine: append-only file, BST prototype, atomic commit | Done |
| 1b | Upgrade BST -> B+ tree for realistic on-disk performance | Done |
| 2 | Write-Ahead Log (WAL) + crash recovery | Not started |
| 3 | RESP protocol handler + asyncio TCP server (multi-client) | Not started |
| 4 | Integrate storage + network layer; implement command set | Not started |
| 5 | Testing (unit + integration) and bug fixing | Ongoing |
| 6 | Benchmarking vs SQLite/Redis | Not started |
| 7 | Documentation, report, final presentation | Not started |

## Design notes

- **Why copy-on-write / append-only?** It's what makes atomic commit trivial: since existing node records are never mutated in place, a crash can only ever leave *extra unreferenced bytes* at the end of the file (harmless, reclaimed later by compaction) — never a torn/corrupted node. The superblock update is the single atomic "commit point."
- **Concurrency model (current):** a single `Database` instance holds an exclusive file lock (via `portalocker`) for its lifetime — this is the "single-writer" half of the synopsis's single-writer/multiple-reader model. Multiple concurrent readers (via MVCC-style snapshot reads on old root pointers) come with the WAL phase.
- **Why B+ tree over BST:** branching factor `order` keeps the tree shallow (height ~ log(n)/log(order) instead of ~log2(n), and a plain BST can degrade to O(n) on sorted insert order). Data lives only in leaves; internal nodes hold routing keys only, keeping them small — the standard reason production engines (SQLite, InnoDB) use B+ trees over plain B-trees.
- **A real bug we hit and fixed:** the first B+ tree draft linked leaves together with a `next_leaf` pointer for cheap range scans (the textbook trick). Under copy-on-write this is wrong — rewriting one leaf leaves *other* leaves' `next_leaf` pointers stale, since those pointers live outside the current insert's root-to-leaf copy path. A test with shuffled insert order caught the corruption immediately. Fixed by scanning via a tree walk instead (`BPlusTree.in_order`), which only follows parent-child links that path-copying does keep consistent. Worth keeping in the report as a concrete "designed, tested, found a bug, fixed it" story.
- **Known limitation:** B+ tree deletion removes the key from its leaf and copies the path back to the root, but doesn't rebalance underflowed nodes (no borrowing/merging). Correctness holds — nothing findable becomes unfindable — but node fill factor can get sparse after many deletes. A future compaction pass is the natural fix, deferred the same way real LSM-based engines defer reclamation to background compaction.
- **Backend compatibility:** the BST and B+ tree use incompatible on-disk node layouts. A file must always be reopened with the same `index=` (and `order=`, for B+ trees) it was created with — nothing in the file currently records which backend wrote it. `_make_index` in `database.py` documents this.

## Running the Redis-compatible server

```
python -m persistkv.server --db data.db --port 6380      # WAL on by default
python -c "import redis; r=redis.Redis(port=6380, decode_responses=True); print(r.ping(), r.set('a','1'), r.get('a'))"
```

Supported: `PING ECHO SET GET DEL EXISTS MGET MSET KEYS DBSIZE RANGE MULTI/EXEC/DISCARD
COMMAND CLIENT SELECT HELLO(2|3) INFO QUIT`. Every write is durable before its reply.
Flags: `--no-wal`, `--checkpoint-mb`, `--index`, `--order`, `--log-level`.
Not supported: auth/TLS, replication, data types other than strings.

Library extras: `Database(path, wal=True)`, `Database(path, readonly=True)` +
`refresh()` (lock-free snapshot readers), `db.range(a, b)`, `db.compact()`.
Benchmarks: `python benchmarks/bench.py`. Tests: `pytest -q` (includes crash-injection tests).

## Documentation
* Architecture and write path: `docs/img/architecture.png`, `docs/img/writepath.png`
* On-disk format (v1 + v2, WAL, compaction): `docs/storage-format-spec.md`
* Network protocol as implemented: `docs/protocol-spec.md`
* Benchmarks and caveats: `docs/benchmarks.md` | Limitations: `docs/limitations.md`
* Implementation notes: `docs/implementation-notes.md` | Changes: `CHANGELOG.md`

![architecture](docs/img/architecture.png)
