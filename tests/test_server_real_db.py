"""Runs the command layer against the REAL Database (storage is str-only,
so keys/values cross the boundary as UTF-8)."""
from persistkv.protocol.commands import Commands, Store
from persistkv.storage.database import Database


def run(c, *parts):
    return c.execute([p.encode() for p in parts])[0]


def test_real_database_roundtrip_and_restart(tmp_path):
    path = str(tmp_path / "t.db")
    db = Database(path)
    c = Commands(Store(db))
    assert run(c, "SET", "name", "sakshya") == b"+OK\r\n"
    assert run(c, "MSET", "a", "1", "b", "2") == b"+OK\r\n"
    assert run(c, "GET", "name") == b"$7\r\nsakshya\r\n"
    assert run(c, "DEL", "nope") == b":0\r\n"
    assert run(c, "DEL", "a") == b":1\r\n"
    assert run(c, "EXISTS", "b", "a") == b":1\r\n"
    assert run(c, "KEYS", "*") == b"*2\r\n$1\r\nb\r\n$4\r\nname\r\n"
    db.close(commit=False)       # nothing pending: every write already committed

    db = Database(path)          # simulated restart
    c = Commands(Store(db))
    assert run(c, "GET", "name") == b"$7\r\nsakshya\r\n"
    assert run(c, "GET", "a") == b"$-1\r\n"
    assert run(c, "DBSIZE") == b":2\r\n"
    db.close()


def test_multi_exec_atomic_on_real_database(tmp_path):
    from persistkv.protocol.commands import Session
    path = str(tmp_path / "t.db")
    db = Database(path)
    c, s = Commands(Store(db)), Session()
    for cmd in (["MULTI"], ["SET", "x", "1"], ["SET", "y", "2"], ["DEL", "x"]):
        c.execute([p.encode() for p in cmd], s)
    reply, _ = c.execute([b"EXEC"], s)
    assert reply == b"*3\r\n+OK\r\n+OK\r\n:1\r\n"
    db.close(commit=False)
    db = Database(path)
    assert list(db.items()) == [("y", "2")]
    db.close()


def test_wal_mode_acked_writes_survive_unclean_exit(tmp_path):
    path = str(tmp_path / "w.db")
    db = Database(path, wal=True)
    c = Commands(Store(db))
    run(c, "SET", "a", "1"); run(c, "MSET", "b", "2", "c", "3"); run(c, "DEL", "a")
    db._wal.close(); db._storage.close(); db._closed = True     # simulated crash
    db = Database(path, wal=True)
    assert dict(db.items()) == {"b": "2", "c": "3"} and len(db) == 2
    db.close()
