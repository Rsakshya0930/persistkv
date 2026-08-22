"""Unit + durability tests for the Phase-1 storage engine.

Run with:  pytest -q
"""

import os

import pytest

from persistkv.storage import Database
from persistkv.storage.tree import KeyNotFoundError


@pytest.fixture
def db_path(tmp_path):
    return str(tmp_path / "test.pkv")


def test_set_and_get(db_path):
    with Database(db_path) as db:
        db.set("foo", "bar")
        assert db.get("foo") == "bar"


def test_get_missing_key_raises(db_path):
    with Database(db_path) as db:
        with pytest.raises(KeyNotFoundError):
            db.get("nope")


def test_overwrite_key(db_path):
    with Database(db_path) as db:
        db.set("foo", "one")
        db.set("foo", "two")
        assert db.get("foo") == "two"
        assert len(db) == 1  # overwrite must not double-count


def test_delete_key(db_path):
    with Database(db_path) as db:
        db.set("foo", "bar")
        db.delete("foo")
        with pytest.raises(KeyNotFoundError):
            db.get("foo")
        assert len(db) == 0


def test_delete_missing_key_raises(db_path):
    with Database(db_path) as db:
        with pytest.raises(KeyNotFoundError):
            db.delete("nope")


def test_many_keys_and_ordering(db_path):
    keys = [f"key{i:04d}" for i in range(200)]
    with Database(db_path) as db:
        for i, k in enumerate(keys):
            db.set(k, str(i))
        for i, k in enumerate(keys):
            assert db.get(k) == str(i)
        assert list(db.keys()) == sorted(keys)
        assert len(db) == len(keys)


def test_delete_node_with_two_children(db_path):
    # Build a small tree where the root has two children, forcing the
    # in-order-successor deletion path to run.
    with Database(db_path) as db:
        for k in ["m", "b", "t", "a", "c", "s", "z"]:
            db.set(k, k.upper())
        db.delete("m")  # root, has two children
        with pytest.raises(KeyNotFoundError):
            db.get("m")
        # everything else must survive
        for k in ["b", "t", "a", "c", "s", "z"]:
            assert db.get(k) == k.upper()


def test_mget_mset(db_path):
    with Database(db_path) as db:
        db.mset([("a", "1"), ("b", "2"), ("c", "3")])
        assert db.mget(["a", "b", "x", "c"]) == ["1", "2", None, "3"]


def test_durability_across_reopen_after_commit(db_path):
    with Database(db_path) as db:
        db.set("persisted", "yes")
        db.commit()

    # Simulate a fresh process: reopen the same file.
    with Database(db_path) as db2:
        assert db2.get("persisted") == "yes"


def test_uncommitted_write_lost_if_not_committed(db_path):
    db = Database(db_path)
    db.set("temp", "value")
    # Explicitly close WITHOUT committing, simulating a crash before commit.
    db._storage.close()  # bypass Database.close()'s auto-commit

    with Database(db_path) as db2:
        with pytest.raises(KeyNotFoundError):
            db2.get("temp")


def test_multiple_commits_each_durable(db_path):
    with Database(db_path) as db:
        db.set("a", "1")
        db.commit()
        db.set("b", "2")
        db.commit()

    with Database(db_path) as db2:
        assert db2.get("a") == "1"
        assert db2.get("b") == "2"
        assert len(db2) == 2


def test_reopen_preserves_entry_count(db_path):
    with Database(db_path) as db:
        db.mset([(f"k{i}", str(i)) for i in range(10)])
        db.commit()

    with Database(db_path) as db2:
        assert len(db2) == 10


def test_file_grows_append_only(db_path):
    with Database(db_path) as db:
        db.set("a", "1")
        db.commit()
    size_after_first = os.path.getsize(db_path)

    with Database(db_path) as db:
        db.set("a", "2")  # overwrite -> still appends a new node record
        db.commit()
    size_after_second = os.path.getsize(db_path)

    assert size_after_second > size_after_first
