import os
import random

import pytest

from persistkv.protocol.commands import Commands, Store
from persistkv.storage.database import Database


def test_compaction_shrinks_file_and_preserves_data(tmp_path):
    p = str(tmp_path / "c.db")
    db = Database(p, order=4)
    for rnd in range(5):                               # lots of overwrite garbage
        for i in range(200):
            db.set(f"k{i:04d}", f"value-{rnd}-{i}")
        db.commit()
    for i in range(0, 200, 2):
        db.delete(f"k{i:04d}")
    db.commit()
    before = dict(db.items())
    old, new = db.compact()
    assert new < old / 3
    assert dict(db.items()) == before and len(db) == 100
    db.close()
    with Database(p) as db2:                            # persisted, order remembered
        assert dict(db2.items()) == before and db2._tree._max_keys == 4


@pytest.mark.parametrize("n", [0, 1, 2, 3, 4, 5, 17, 100, 1000])
@pytest.mark.parametrize("order", [2, 4, 32])
def test_bulk_loaded_tree_is_valid_for_many_shapes(tmp_path, n, order):
    p = str(tmp_path / f"b{n}_{order}.db")
    db = Database(p, order=order)
    expected = {f"k{i:05d}": str(i) for i in range(n)}
    for k, v in expected.items():
        db.set(k, v)
    db.compact()
    assert dict(db.items()) == expected and list(db.keys()) == sorted(expected)
    rng = random.Random(n * 31 + order)
    for step in range(120):                             # keep mutating the packed tree
        k = f"k{rng.randint(0, n + 20):05d}"
        if rng.random() < 0.6:
            db.set(k, f"n{step}"); expected[k] = f"n{step}"
        elif k in expected:
            db.delete(k); del expected[k]
    assert dict(db.items()) == expected and len(db) == len(expected)
    for k, v in expected.items():
        assert db.get(k) == v
    db.close()


def test_compaction_with_wal_and_bst_guard(tmp_path):
    p = str(tmp_path / "w.db")
    db = Database(p, wal=True, order=4)
    for i in range(50):
        db.set(f"k{i}", "v")
    db.sync()
    db.compact()
    db.set("after", "compact"); db.sync()
    db._wal.close(); db._storage.close(); db._closed = True      # crash
    with Database(p, wal=True) as db2:
        assert len(db2) == 51 and db2.get("after") == "compact"
    q = str(tmp_path / "bst.db")
    with Database(q, index="bst") as b:
        with pytest.raises(NotImplementedError):
            b.compact()


def test_range_scan(tmp_path):
    with Database(str(tmp_path / "r.db"), order=4) as db:
        for k in "abcdefghij":
            db.set(k, k.upper())
        assert list(db.range("c", "f")) == [("c", "C"), ("d", "D"), ("e", "E"), ("f", "F")]
        assert [k for k, _ in db.range(None, "b")] == ["a", "b"]
        assert [k for k, _ in db.range("h", None)] == ["h", "i", "j"]
        assert [k for k, _ in db.range("c", "z", limit=2)] == ["c", "d"]
        assert list(db.range("x", "z")) == []


def test_range_command(tmp_path):
    with Database(str(tmp_path / "r.db")) as db:
        c = Commands(Store(db))
        run = lambda *p: c.execute([x.encode() for x in p])[0]
        run("MSET", "a", "1", "b", "2", "c", "3", "d", "4")
        assert run("RANGE", "b", "c") == b"*4\r\n$1\r\nb\r\n$1\r\n2\r\n$1\r\nc\r\n$1\r\n3\r\n"
        assert run("RANGE", "-", "+", "LIMIT", "1") == b"*2\r\n$1\r\na\r\n$1\r\n1\r\n"
        assert run("RANGE", "x", "z") == b"*0\r\n"
        assert run("RANGE", "a", "b", "LIMIT", "x").startswith(b"-ERR value is not an integer")
        assert run("RANGE", "a").startswith(b"-ERR wrong number")
        assert run("RANGE", "a", "b", "c").startswith(b"-ERR syntax")
