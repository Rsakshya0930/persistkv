import os

import pytest

from persistkv.storage.database import Database
from persistkv.wal.wal import WAL, WALError


def unclean_exit(db):
    """Simulate a crash after the last sync(): nothing is committed or closed cleanly."""
    db._wal.sync()
    db._storage.close()
    db._wal.close()
    db._closed = True


def test_sync_is_durable_without_a_tree_commit(tmp_path):
    p = str(tmp_path / "w.db")
    db = Database(p, wal=True)
    txn = db._storage.txn_id
    db.set("a", "1"); db.set("b", "2"); db.sync()
    assert db._storage.txn_id == txn              # no tree commit happened
    unclean_exit(db)
    with Database(p, wal=True) as db2:
        assert db2.recovered_ops == 2
        assert dict(db2.items()) == {"a": "1", "b": "2"} and len(db2) == 2


def test_delete_and_overwrite_replay(tmp_path):
    p = str(tmp_path / "w.db")
    db = Database(p, wal=True)
    db.set("a", "1"); db.set("b", "2"); db.commit()
    db.set("a", "9"); db.delete("b"); db.set("c", "3"); db.sync()
    unclean_exit(db)
    with Database(p, wal=True) as db2:
        assert dict(db2.items()) == {"a": "9", "c": "3"} and len(db2) == 2


def test_checkpoint_resets_the_log(tmp_path):
    p = str(tmp_path / "w.db")
    db = Database(p, wal=True)
    db.set("a", "1"); db.sync()
    assert db._wal.size > 0
    db.commit()
    assert db._wal.size == 0
    db.close()


def test_torn_tail_is_discarded_earlier_records_survive(tmp_path):
    p = str(tmp_path / "w.db")
    db = Database(p, wal=True)
    db.set("a", "1"); db.set("b", "2"); db.sync()
    good = os.path.getsize(p + ".wal")
    db.set("c", "3"); db.sync()
    unclean_exit(db)
    with open(p + ".wal", "r+b") as f:            # tear the last record in half
        f.truncate(good + 5)
    with Database(p, wal=True) as db2:
        assert dict(db2.items()) == {"a": "1", "b": "2"}
    # the log was repaired, so a later open sees a clean file
    Database(p, wal=True).close()


def test_bit_flip_stops_replay_at_the_bad_record(tmp_path):
    p = str(tmp_path / "w.db")
    db = Database(p, wal=True)
    db.set("a", "1"); db.sync()
    first_end = os.path.getsize(p + ".wal")
    db.set("b", "2"); db.set("c", "3"); db.sync()
    unclean_exit(db)
    with open(p + ".wal", "r+b") as f:
        f.seek(first_end + 12)
        f.write(b"\xff")
    with Database(p, wal=True) as db2:
        assert dict(db2.items()) == {"a": "1"}    # policy: stop at first bad record


def test_batch_is_all_or_nothing(tmp_path):
    p = str(tmp_path / "w.db")
    db = Database(p, wal=True)
    db.set("base", "0"); db.sync()
    good = os.path.getsize(p + ".wal")
    db.mset([("x", "1"), ("y", "2"), ("z", "3")]); db.sync()
    unclean_exit(db)
    with open(p + ".wal", "r+b") as f:
        f.truncate(os.path.getsize(p + ".wal") - 1)   # tear the batch record
    with Database(p, wal=True) as db2:
        assert dict(db2.items()) == {"base": "0"}     # none of x, y, z


def test_batch_survives_when_intact(tmp_path):
    p = str(tmp_path / "w.db")
    db = Database(p, wal=True)
    db.mset([("x", "1"), ("y", "2")]); db.sync()
    unclean_exit(db)
    with Database(p, wal=True) as db2:
        assert dict(db2.items()) == {"x": "1", "y": "2"}


def test_stale_records_are_skipped_not_duplicated(tmp_path):
    p = str(tmp_path / "w.db")
    db = Database(p, wal=True)
    db.set("a", "1"); db.set("b", "2"); db.sync()
    saved = open(p + ".wal", "rb").read()
    db.commit()                                    # checkpoint resets the log
    db.close()
    open(p + ".wal", "wb").write(saved)            # crash between checkpoint and reset
    with Database(p, wal=True) as db2:
        assert dict(db2.items()) == {"a": "1", "b": "2"} and len(db2) == 2
        assert db2.recovered_ops == 0


def test_foreign_wal_is_refused(tmp_path):
    p, q = str(tmp_path / "one.db"), str(tmp_path / "two.db")
    Database(p, wal=True).close(); Database(q, wal=True).close()
    os.replace(q + ".wal", p + ".wal")
    with pytest.raises(WALError):
        Database(p, wal=True)


def test_opening_without_wal_refuses_to_lose_pending_writes(tmp_path):
    p = str(tmp_path / "w.db")
    db = Database(p, wal=True)
    db.set("a", "1"); db.sync()
    unclean_exit(db)
    with pytest.raises(WALError):
        Database(p)                                # would silently drop the write
    with Database(p, wal=True) as db2:
        assert db2.get("a") == "1"


def test_auto_checkpoint_when_log_is_large(tmp_path):
    p = str(tmp_path / "w.db")
    db = Database(p, wal=True, checkpoint_bytes=200)
    txn = db._storage.txn_id
    for i in range(20):
        db.set(f"key{i}", "v" * 20); db.sync()
    assert db._storage.txn_id > txn and db._wal.size < 200 + 100
    db.close()


def test_record_codec_roundtrip():
    from persistkv.wal.wal import decode_body, encode_record
    ops = [("set", "k", "väl"), ("del", "x"), ("set", "", "")]
    rec = encode_record(7, ops)
    assert decode_body(rec[8:]) == (7, ops)
