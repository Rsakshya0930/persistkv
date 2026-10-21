"""PersistKV benchmark: durable writes, batch writes, point reads.

    python benchmarks/bench.py                 # embedded PersistKV vs SQLite
    python benchmarks/bench.py --n 20000
    python benchmarks/bench.py --resp-port 6380 --redis-port 6379   # over the network too

"Durable" = every write is acknowledged only after it reached stable storage
(PersistKV: WAL fsync; SQLite: WAL journal + synchronous=FULL; Redis: run it
with appendonly yes / appendfsync always for a fair comparison).
Numbers depend heavily on the disk and fsync behaviour; record your machine.
"""
import argparse
import os
import random
import sqlite3
import statistics
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from persistkv.storage.database import Database  # noqa: E402


def timed(fn, n):
    lat = []
    t0 = time.perf_counter()
    for i in range(n):
        s = time.perf_counter()
        fn(i)
        lat.append(time.perf_counter() - s)
    total = time.perf_counter() - t0
    lat.sort()
    return n / total, lat[len(lat) // 2] * 1e3, lat[int(len(lat) * 0.99) - 1] * 1e3


def row(name, workload, res):
    ops, p50, p99 = res
    print(f"{name:<34}{workload:<22}{ops:>10,.0f} ops/s   p50 {p50:7.3f} ms   p99 {p99:7.3f} ms")


def bench_persistkv(tmp, n, value, wal):
    name = "PersistKV embedded (%s)" % ("WAL" if wal else "commit/write")
    db = Database(os.path.join(tmp, f"p{wal}.db"), wal=wal)
    row(name, "durable SET", timed(lambda i: (db.set(f"key{i:08d}", value), db.sync()), n))
    keys = [f"key{i:08d}" for i in range(n)]
    random.Random(1).shuffle(keys)
    row(name, "GET (random)", timed(lambda i: db.get(keys[i]), n))
    db.close()
    db = Database(os.path.join(tmp, f"batch{wal}.db"), wal=wal)
    t0 = time.perf_counter()
    for start in range(0, n, 100):
        db.mset((f"key{i:08d}", value) for i in range(start, min(n, start + 100)))
        db.sync()
    print(f"{name:<34}{'SET batch of 100':<22}{n / (time.perf_counter() - t0):>10,.0f} ops/s")
    db.close()


def bench_sqlite(tmp, n, value):
    conn = sqlite3.connect(os.path.join(tmp, "s.db"), isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute("CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT) WITHOUT ROWID")
    row("SQLite (WAL, synchronous=FULL)", "durable SET",
        timed(lambda i: conn.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", (f"key{i:08d}", value)), n))
    keys = [f"key{i:08d}" for i in range(n)]
    random.Random(1).shuffle(keys)
    row("SQLite (WAL, synchronous=FULL)", "GET (random)",
        timed(lambda i: conn.execute("SELECT v FROM kv WHERE k=?", (keys[i],)).fetchone(), n))
    t0 = time.perf_counter()
    for start in range(0, n, 100):
        conn.execute("BEGIN")
        conn.executemany("INSERT OR REPLACE INTO kv VALUES (?,?)",
                         [(f"b{i:08d}", value) for i in range(start, min(n, start + 100))])
        conn.execute("COMMIT")
    print(f"{'SQLite (WAL, synchronous=FULL)':<34}{'SET batch of 100':<22}"
          f"{n / (time.perf_counter() - t0):>10,.0f} ops/s")
    conn.close()


def bench_resp(label, port, n, value):
    import redis
    r = redis.Redis(port=port, decode_responses=True)
    r.flushall() if label.startswith("Redis") else None
    row(label, "durable SET (1 conn)", timed(lambda i: r.set(f"key{i:08d}", value), n))
    keys = [f"key{i:08d}" for i in range(n)]
    random.Random(1).shuffle(keys)
    row(label, "GET (random, 1 conn)", timed(lambda i: r.get(keys[i]), n))
    t0 = time.perf_counter()
    with r.pipeline(transaction=False) as p:
        for i in range(n):
            p.set(f"pipe{i:08d}", value)
        p.execute()
    print(f"{label:<34}{'SET pipelined':<22}{n / (time.perf_counter() - t0):>10,.0f} ops/s")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=2000)
    ap.add_argument("--value-size", type=int, default=100)
    ap.add_argument("--resp-port", type=int, help="running PersistKV server port")
    ap.add_argument("--redis-port", type=int, help="running Redis port")
    a = ap.parse_args()
    val = "x" * a.value_size
    print(f"n={a.n} value={a.value_size}B  python={sys.version.split()[0]}  platform={sys.platform}\n")
    with tempfile.TemporaryDirectory() as tmp:
        bench_persistkv(tmp, a.n, val, wal=True)
        bench_persistkv(tmp, a.n, val, wal=False)
        bench_sqlite(tmp, a.n, val)
    if a.resp_port:
        bench_resp("PersistKV over RESP", a.resp_port, a.n, val)
    if a.redis_port:
        bench_resp("Redis", a.redis_port, a.n, val)
