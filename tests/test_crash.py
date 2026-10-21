"""Crash-injection: a child process dies (os._exit) at an exact point; the
parent reopens the file and checks the recovered state is a legal one."""
import os
import subprocess
import sys

import pytest

from persistkv.storage.database import Database

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OLD = {"k0": "v0"}
NEW = {"k0": "v0", "k1": "v1"}

CHILD = '''
import sys
from persistkv.storage.database import Database
path, mode = sys.argv[1], sys.argv[2]
db = Database(path, wal=mode.startswith("wal"))
db.set("k0", "v0"); db.commit()
db.set("k1", "v1")
if mode == "commit":     db.commit()
elif mode == "wal_sync": db.sync()
elif mode == "wal_ckpt": db.sync(); db.commit()
print("DONE")
'''

CASES = [
    # mode,       crash point,                     skip, allowed states
    ("commit",   "commit:before_fsync_data",        1, [OLD]),
    ("commit",   "commit:after_fsync_data",         1, [OLD]),
    ("commit",   "commit:mid_superblock",           1, [OLD]),          # torn superblock write
    ("commit",   "commit:after_superblock_write",   1, [OLD, NEW]),
    ("commit",   "commit:after_superblock_fsync",   1, [NEW]),
    ("wal_sync", "wal:before_fsync",                0, [OLD, NEW]),     # not acknowledged yet
    ("wal_sync", "wal:after_fsync",                 0, [NEW]),          # acknowledged => must survive
    ("wal_ckpt", "ckpt:before_wal_reset",           1, [NEW]),          # replay must not duplicate
]


@pytest.mark.parametrize("mode,point,skip,allowed", CASES)
def test_crash_point(tmp_path, mode, point, skip, allowed):
    path = str(tmp_path / "c.db")
    env = dict(os.environ, PYTHONPATH=ROOT, PERSISTKV_CRASH_AT=point,
               PERSISTKV_CRASH_SKIP=str(skip))
    r = subprocess.run([sys.executable, "-c", CHILD, path, mode], cwd=ROOT, env=env,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 137, f"crash hook did not fire: {r.stdout} {r.stderr}"
    with Database(path, wal=mode.startswith("wal")) as db:
        items = dict(db.items())
        assert items in allowed, items
        assert len(db) == len(items)              # entry_count stayed consistent
        db.set("after", "crash"); db.commit()     # and the DB is fully usable
    with Database(path) as db:
        assert db.get("after") == "crash"


def test_random_ops_match_a_dict_model_across_clean_and_unclean_reopens(tmp_path):
    import random
    for seed in range(6):
        rng = random.Random(seed)
        wal = seed % 2 == 0
        path = str(tmp_path / f"m{seed}.db")
        db = Database(path, wal=wal, order=4)
        live, acked = {}, {}
        for step in range(250):
            r = rng.random()
            k = f"k{rng.randint(0, 25)}"
            if r < 0.55:
                v = f"v{step}"
                db.set(k, v); live[k] = v
            elif r < 0.75 and k in live:
                db.delete(k); del live[k]
            elif r < 0.85:
                db.commit(); acked = dict(live)
            elif r < 0.93:
                db.sync(); acked = dict(live)
            elif r < 0.97:                          # clean reopen
                db.close(); db = Database(path, wal=wal); acked = dict(live)
            else:                                   # unclean exit after an acked sync
                db.sync(); acked = dict(live)
                if wal:
                    db._wal.close()
                db._storage.close(); db._closed = True
                db = Database(path, wal=wal)
                assert dict(db.items()) == acked
                live = dict(acked)
            assert dict(db.items()) == live
            assert len(db) == len(live)
        db.close()


def test_crash_during_compaction_leaves_original_intact(tmp_path):
    path = str(tmp_path / "k.db")
    code = '''
import sys
from persistkv.storage.database import Database
db = Database(sys.argv[1], order=4)
for i in range(100): db.set("k%03d" % i, "v")
db.commit()
db.compact()
'''
    env = dict(os.environ, PYTHONPATH=ROOT, PERSISTKV_CRASH_AT="compact:before_swap")
    r = subprocess.run([sys.executable, "-c", code, path], cwd=ROOT, env=env,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 137
    assert os.path.exists(path + ".compact")           # fully written temp, never swapped in
    with Database(path) as db:
        assert len(db) == 100 and db.get("k042") == "v"
        db.compact()                                     # retries cleanly over the stale temp
        assert len(db) == 100
    assert not os.path.exists(path + ".compact")
