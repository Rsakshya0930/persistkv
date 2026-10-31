# Benchmarks

Tool: `python benchmarks/bench.py [--n N] [--resp-port 6380] [--redis-port 6379]`.
2,000 operations, 100-byte values, Intel Core i5-13500H (12 cores, 16 threads), 16 GB RAM, 512 GB WD PC SN740 NVMe SSD, Windows 11 Home (build 10.0.26300), Python 3.12.4; Redis 8.10.2 in Docker Desktop (WSL2). "Durable" = acknowledged only after reaching stable storage.

## Embedded API vs SQLite (median of 3 runs, ops/s)
| Workload | PersistKV + WAL | PersistKV, commit per write | SQLite (WAL, synchronous=FULL) |
|---|---|---|---|
| Durable SET | 3,663 | 2,408 | 7,552 |
| GET (random) | 17,865 | 19,503 | 123,956 |
| SET in batches of 100 | 9,186 | 8,525 | 151,084 |

Observed ranges across the three runs: WAL durable SET 3,403-3,796; batches 7,029-9,777.

## Over the network (single run, ops/s)
| Workload | PersistKV + WAL | Redis, `appendfsync always` | Redis, no persistence |
|---|---|---|---|
| Durable SET, 1 connection | 564 | 405 | 1,328 |
| GET, 1 connection | 2,243 | 1,602 | 1,446 |
| SET, pipelined | 4,440 | 13,765 | 70,427 |

Redis ran in Docker Desktop (WSL2):
```
docker run -d --name redis-bench -p 6379:6379 -v redis-bench-data:/data redis redis-server --appendonly yes --appendfsync always --save '""'
docker run -d --name redis-mem -p 6381:6379 redis redis-server --appendonly no --save '""'
```

## Reading the results
* The WAL makes durable single writes about 1.5x faster than committing the tree every time.
* PersistKV is within ~2x of SQLite on durable single writes, ~7x slower on reads and
  ~16x slower on batches (pure Python, copy-on-write path copying, no node cache).
* Group commit: pipelined writes are ~8x the single-connection rate.
* Redis is ~3x faster when pipelined with durability, ~16x without.

## Caveats
* **The durable single-write network comparison is not like for like and does not show
  that PersistKV beats Redis.** Redis fsynced inside Docker's Linux VM; PersistKV fsynced
  to the Windows disk. Treat it as "same order of magnitude".
* Redis traffic passes through Docker's port mapping; PersistKV ran natively.
* Embedded numbers vary up to ~30% between runs; network numbers are a single run.
* Reads come from the OS page cache in both systems.

