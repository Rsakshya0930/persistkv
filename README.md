# PersistKV

A persistent, crash-safe key-value database with a Redis-compatible (RESP) network protocol — built as a 7th-semester final year project.

## Status: Phase 1 complete (storage engine prototype)

What exists right now:

- **Append-only on-disk file format** with a fixed superblock (`persistkv/storage/binary_format.py`) holding the current tree root pointer and entry count.
- **Atomic, durable commit** (`persistkv/storage/storage.py`): new data is appended and fsynced *before* the superblock is overwritten, so a crash mid-write can never corrupt the file — a reopen just finds the last good root.
- **Immutable, copy-on-write binary search tree** (`persistkv/storage/tree.py`) as the index structure — this is the Phase 1 prototype the synopsis calls for, to be upgraded to a B+ tree in Phase 1b.
- **Public `Database` API** (`persistkv/storage/database.py`): `get`, `set`, `delete`, `mget`, `mset`, `keys`, `items`, `commit`, `close`.
- **13 passing unit/durability tests** (`tests/test_storage_engine.py`), including a test that proves an uncommitted write is lost on "crash" (close without commit) and a test that proves a committed write survives reopening the file.
- **`demo.py`** — run it twice in a row to see data persist across a simulated restart.

## Quickstart

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

pytest -q          # run the test suite
python demo.py      # end-to-end persistence demo
```

## Project layout

```
persistkv/
  storage/
    binary_format.py   # superblock + node record (de)serialization
    storage.py          # file I/O, append cursor, atomic commit, locking
    tree.py              # immutable copy-on-write BST index
    database.py          # public Database API
  wal/                    # Phase 2: write-ahead log / crash recovery
  protocol/               # Phase 3: RESP wire protocol + TCP server
tests/
  test_storage_engine.py
benchmarks/               # Phase 5: throughput/latency vs SQLite & Redis
docs/                      # storage format spec, RESP protocol spec
demo.py
```

## Roadmap (per the project synopsis's 14-week plan)

| Phase | What | Status |
|---|---|---|
| 1 | Storage engine: append-only file, BST prototype, atomic commit | Done |
| 1b | Upgrade BST -> B+ tree for realistic on-disk performance | Next |
| 2 | Write-Ahead Log (WAL) + crash recovery | Not started |
| 3 | RESP protocol handler + asyncio TCP server (multi-client) | Not started |
| 4 | Integrate storage + network layer; implement command set | Not started |
| 5 | Testing (unit + integration) and bug fixing | Ongoing |
| 6 | Benchmarking vs SQLite/Redis | Not started |
| 7 | Documentation, report, final presentation | Not started |

## Design notes

- **Why copy-on-write / append-only?** It's what makes atomic commit trivial: since existing node records are never mutated in place, a crash can only ever leave *extra unreferenced bytes* at the end of the file (harmless, reclaimed later by compaction) — never a torn/corrupted node. The superblock update is the single atomic "commit point."
- **Concurrency model (current):** a single `Database` instance holds an exclusive file lock (via `portalocker`) for its lifetime — this is the "single-writer" half of the synopsis's single-writer/multiple-reader model. Multiple concurrent readers (via MVCC-style snapshot reads on old root pointers) come with the WAL phase.
- **Known limitation:** the BST is unbalanced, so pathological insert orders (e.g. already-sorted keys) degrade to O(n) lookups. This is intentional for Phase 1 — the B+ tree upgrade (Phase 1b) fixes it while keeping the exact same `Database` public API, so nothing above the tree layer needs to change.
