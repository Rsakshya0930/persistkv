import pytest

from persistkv.storage.binary_format import (SLOT_SIZE, SUPERBLOCK_SIZE, Superblock,
                                              SuperblockV2)
from persistkv.storage.database import Database
from persistkv.storage.errors import (CorruptDatabaseError, DatabaseLockedError,
                                      ReadOnlyError)


def slots(path):
    raw = open(path, "rb").read(SUPERBLOCK_SIZE)
    return [SuperblockV2.unpack(raw[i * SLOT_SIZE:(i + 1) * SLOT_SIZE]) for i in (0, 1)]


def test_index_kind_and_order_are_recorded(tmp_path):
    p = str(tmp_path / "a.db")
    with Database(p, order=8) as db:
        db.set("a", "1")
    with Database(p) as db:                      # no arguments needed any more
        assert db._index_kind == "bplus" and db._tree._max_keys == 8
        assert db.get("a") == "1"
    with pytest.raises(ValueError):
        Database(p, index="bst")
    with pytest.raises(ValueError):
        Database(p, order=64)
    Database(p).close()                          # failed opens did not leak the lock


def test_bst_file_reopens_as_bst(tmp_path):
    p = str(tmp_path / "b.db")
    with Database(p, index="bst") as db:
        db.set("k", "v")
    with Database(p) as db:
        assert db._index_kind == "bst" and db.get("k") == "v"


def test_commits_alternate_slots_and_bump_txn(tmp_path):
    p = str(tmp_path / "c.db")
    db = Database(p)
    for i in range(4):
        db.set(f"k{i}", "v")
        db.commit()
    db.close(commit=False)
    a, b = slots(p)
    assert a and b and abs(a.txn_id - b.txn_id) == 1


def test_corrupt_newest_slot_falls_back_to_previous_commit(tmp_path):
    p = str(tmp_path / "d.db")
    db = Database(p)
    db.set("k1", "v1"); db.commit()
    db.set("k2", "v2"); db.commit()
    db.close(commit=False)
    sl = slots(p)
    newest = 0 if sl[0].txn_id > sl[1].txn_id else 1
    with open(p, "r+b") as f:                     # flip one byte inside the newest slot
        f.seek(newest * SLOT_SIZE + 20)
        f.write(b"\xff")
    with Database(p) as db:
        assert sorted(db.keys()) == ["k1"]        # previous commit, fully intact
        assert len(db) == 1


def test_both_slots_corrupt_or_foreign_file_is_rejected(tmp_path):
    p = str(tmp_path / "e.db")
    Database(p).close()
    with open(p, "r+b") as f:
        f.write(b"\x00" * SUPERBLOCK_SIZE)
    with pytest.raises(CorruptDatabaseError):
        Database(p)
    q = tmp_path / "foreign.db"
    q.write_bytes(b"hello world" * 1000)
    with pytest.raises(ValueError):
        Database(str(q))


def test_legacy_v1_file_is_readable_and_upgraded(tmp_path):
    p = str(tmp_path / "f.db")
    with Database(p) as db:
        db.set("old", "data")
    root = slots(p)
    best = max((s for s in root if s), key=lambda s: s.txn_id)
    with open(p, "r+b") as f:                     # rewrite header as a format-v1 superblock
        f.write(Superblock(best.root_addr, best.entry_count).pack())
    with Database(p) as db:
        assert db.get("old") == "data"
        db.set("new", "x")
    with Database(p) as db:
        assert db.get("old") == "data" and db.get("new") == "x"
        assert db._index_kind == "bplus"


def test_second_writer_fails_fast_but_readers_are_allowed(tmp_path):
    p = str(tmp_path / "g.db")
    w = Database(p)
    w.set("a", "1"); w.commit()
    with pytest.raises(DatabaseLockedError):
        Database(p)
    r = Database(p, readonly=True)               # lock-free
    assert r.get("a") == "1"
    with pytest.raises(ReadOnlyError):
        r.set("b", "2")
    with pytest.raises(ReadOnlyError):
        r.commit()
    r.close()
    w.close()
    Database(p).close()                           # lock released on close
