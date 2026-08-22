"""Tests for the Phase 1b B+ tree index (persistkv/storage/bplus_tree.py).

Covers, at the BPlusTree level: basic get/insert/overwrite, splitting
under a tiny order, delete, and range scan ordering via the leaf-linked
list. Also includes a `Database`-level test that both index backends
(bst, bplus) produce identical externally-visible behavior, since they
sit behind the same public API.
"""

import random

import pytest

from persistkv.storage import Database
from persistkv.storage.bplus_tree import BPlusTree
from persistkv.storage.errors import KeyNotFoundError
from persistkv.storage.storage import Storage


@pytest.fixture
def db_path(tmp_path):
    return str(tmp_path / "bplus_test.pkv")


def test_basic_insert_and_get(db_path):
    storage = Storage(db_path)
    tree = BPlusTree(storage, max_keys=4)
    root, was_new = tree.insert(storage.root_addr, "a", "1")
    assert was_new
    assert tree.get(root, "a") == "1"
    storage.close()


def test_overwrite_does_not_duplicate(db_path):
    storage = Storage(db_path)
    tree = BPlusTree(storage, max_keys=4)
    root, _ = tree.insert(storage.root_addr, "a", "1")
    root, was_new = tree.insert(root, "a", "2")
    assert not was_new
    assert tree.get(root, "a") == "2"
    storage.close()


def test_missing_key_raises(db_path):
    storage = Storage(db_path)
    tree = BPlusTree(storage, max_keys=4)
    with pytest.raises(KeyNotFoundError):
        tree.get(storage.root_addr, "nope")
    storage.close()


def test_min_max_keys_validation(db_path):
    storage = Storage(db_path)
    with pytest.raises(ValueError):
        BPlusTree(storage, max_keys=1)
    storage.close()


def test_root_splits_into_internal_node_with_small_order(db_path):
    storage = Storage(db_path)
    tree = BPlusTree(storage, max_keys=3)  # forces a split almost immediately
    root = storage.root_addr
    keys = [f"{i:03d}" for i in range(30)]
    for k in keys:
        root, _ = tree.insert(root, k, f"v{k}")

    # A single leaf can hold at most 3 keys, so after 30 inserts the
    # root must have split at least once into an internal node.
    root_node = tree._read(root)
    assert not root_node.is_leaf, "root should have split into an internal node"

    for k in keys:
        assert tree.get(root, k) == f"v{k}"
    storage.close()


def test_range_scan_is_sorted_regardless_of_insert_order(db_path):
    storage = Storage(db_path)
    tree = BPlusTree(storage, max_keys=3)
    keys = [f"{i:03d}" for i in range(50)]
    shuffled = keys[:]
    random.Random(42).shuffle(shuffled)

    root = storage.root_addr
    for k in shuffled:
        root, _ = tree.insert(root, k, k)

    scanned = [k for k, _ in tree.in_order(root)]
    assert scanned == keys
    storage.close()


def test_delete_then_get_raises_others_survive(db_path):
    storage = Storage(db_path)
    tree = BPlusTree(storage, max_keys=3)
    keys = [f"{i:03d}" for i in range(20)]
    root = storage.root_addr
    for k in keys:
        root, _ = tree.insert(root, k, k)

    root = tree.delete(root, "010")
    with pytest.raises(KeyNotFoundError):
        tree.get(root, "010")
    for k in keys:
        if k != "010":
            assert tree.get(root, k) == k
    storage.close()


def test_delete_missing_key_raises(db_path):
    storage = Storage(db_path)
    tree = BPlusTree(storage, max_keys=4)
    root, _ = tree.insert(storage.root_addr, "a", "1")
    with pytest.raises(KeyNotFoundError):
        tree.delete(root, "nope")
    storage.close()


def test_durability_of_bplus_index_across_reopen(db_path):
    with Database(db_path, index="bplus", order=4) as db:
        for i in range(25):
            db.set(f"k{i:03d}", str(i))
        db.commit()

    with Database(db_path, index="bplus", order=4) as db2:
        for i in range(25):
            assert db2.get(f"k{i:03d}") == str(i)
        assert len(db2) == 25


def test_bst_and_bplus_backends_agree_on_behavior(tmp_path):
    """Both index implementations sit behind the same Database API and
    must behave identically from the caller's point of view -- this is
    what makes swapping the default in Phase 1b a safe, non-breaking
    change."""
    for index in ("bst", "bplus"):
        path = str(tmp_path / f"agree_{index}.pkv")
        with Database(path, index=index) as db:
            db.mset([(f"k{i}", str(i)) for i in range(15)])
            db.delete("k5")
            db.commit()
        with Database(path, index=index) as db2:
            assert sorted(db2.keys()) == sorted(f"k{i}" for i in range(15) if i != 5)
            assert len(db2) == 14


def test_database_default_index_is_bplus(db_path):
    with Database(db_path) as db:
        assert db._index_kind == "bplus"
