# Changelog

## 0.2.0
* RESP2/RESP3 Redis-compatible server (`python -m persistkv.server`) with MULTI/EXEC,
  group commit, `RANGE`, 20 commands.
* Superblock v2: two CRC-protected slots, recorded index kind/order, txn id; v1 files upgrade on open.
* Write-ahead log with CRC records, atomic batches, replay, torn-tail truncation and safety guards.
* Lock moved to `<db>.lock` (non-blocking, `DatabaseLockedError`); lock-free read-only snapshot readers.
* `Database.compact()`, `Database.range()`, bulk loader.
* Crash-injection, model and concurrency tests (125 tests); benchmarks; CI.

## 0.1.0
* Append-only storage engine, copy-on-write BST, atomic commit.
* B+ tree index (default), BST kept as fallback; format and protocol design docs.
