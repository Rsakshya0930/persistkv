import pytest

from persistkv.protocol.commands import Commands, Store

try:
    from .resp_fakes import FakeDB
except ImportError:
    from resp_fakes import FakeDB


@pytest.fixture
def env():
    db = FakeDB()
    return db, Commands(Store(db))


def run(cmds, *parts):
    return cmds.execute([p if isinstance(p, bytes) else p.encode() for p in parts])


def test_golden_vectors(env):
    _, c = env
    assert run(c, "PING") == (b"+PONG\r\n", False)
    assert run(c, "SET", "name", "sakshya")[0] == b"+OK\r\n"
    assert run(c, "GET", "name")[0] == b"$7\r\nsakshya\r\n"
    assert run(c, "GET", "missing")[0] == b"$-1\r\n"
    assert run(c, "DEL", "name")[0] == b":1\r\n"
    assert run(c, "DEL", "name")[0] == b":0\r\n"
    assert run(c, "FOO")[0].startswith(b"-ERR unknown command 'FOO'")


def test_case_insensitive_and_ping_message(env):
    _, c = env
    assert run(c, "ping", "hi")[0] == b"$2\r\nhi\r\n"
    assert run(c, "sEt", "a", "1")[0] == b"+OK\r\n"


def test_every_write_commits_before_reply(env):
    db, c = env
    run(c, "SET", "a", "1")
    assert db.durable == {"a": "1"}
    run(c, "MSET", "b", "2", "c", "3")
    assert db.durable == db.d and db.commits == 2
    run(c, "DEL", "a", "nope")
    assert db.durable == db.d and "a" not in db.durable
    before = db.commits
    run(c, "DEL", "nope")             # nothing deleted -> no commit needed
    assert db.commits == before


def test_mset_mget_exists_dbsize_keys(env):
    _, c = env
    assert run(c, "MSET", "k1", "v1", "k2", "v2")[0] == b"+OK\r\n"
    assert run(c, "MGET", "k1", "zz", "k2")[0] == \
        b"*3\r\n$2\r\nv1\r\n$-1\r\n$2\r\nv2\r\n"
    assert run(c, "EXISTS", "k1", "k2", "zz")[0] == b":2\r\n"
    assert run(c, "DBSIZE")[0] == b":2\r\n"
    assert run(c, "KEYS", "k*")[0] == b"*2\r\n$2\r\nk1\r\n$2\r\nk2\r\n"
    assert run(c, "KEYS", "x*")[0] == b"*0\r\n"


def test_arity_and_syntax_errors(env):
    db, c = env
    assert run(c, "GET")[0].startswith(b"-ERR wrong number of arguments for 'get'")
    assert run(c, "MSET", "a", "1", "b")[0].startswith(b"-ERR wrong number")
    assert run(c, "SET", "a", "1", "EX", "10")[0] == b"-ERR syntax error\r\n"
    assert db.d == {}


def test_invalid_utf8_rejected_without_mutation(env):
    db, c = env
    reply, _ = c.execute([b"MSET", b"ok", b"1", b"bad", b"\xff\xfe"])
    assert reply.startswith(b"-ERR keys and values must be valid")
    assert db.d == {}


def test_bytes_codec_passthrough():
    db = FakeDB()
    c = Commands(Store(db, codec=None))
    c.execute([b"SET", b"k", b"\xff\x00"])
    assert c.execute([b"GET", b"k"])[0] == b"$2\r\n\xff\x00\r\n"


def test_quit_closes_and_misc(env):
    _, c = env
    assert run(c, "QUIT") == (b"+OK\r\n", True)
    assert run(c, "SELECT", "0")[0] == b"+OK\r\n"
    assert run(c, "SELECT", "1")[0].startswith(b"-ERR DB index")
    assert run(c, "HELLO", "4")[0].startswith(b"-NOPROTO")
    assert run(c, "COMMAND", "DOCS")[0] == b"*0\r\n"
    assert run(c, "CLIENT", "SETINFO", "LIB-NAME", "x")[0] == b"+OK\r\n"
    assert b"persistkv_version" in run(c, "INFO")[0]


def test_resp3_negotiation_changes_nulls_and_hello_shape(env):
    from persistkv.protocol.commands import Session
    _, c = env
    s = Session()
    reply, _ = c.execute([b"HELLO", b"3"], s)
    assert reply.startswith(b"%7\r\n") and b":3\r\n" in reply and s.proto == 3
    assert c.execute([b"GET", b"missing"], s)[0] == b"_\r\n"
    c.execute([b"SET", b"k", b"v"], s)
    assert c.execute([b"MGET", b"k", b"zz"], s)[0] == b"*2\r\n$1\r\nv\r\n_\r\n"
    # a different connection stays on RESP2
    assert c.execute([b"GET", b"missing"], Session())[0] == b"$-1\r\n"
    reply, _ = c.execute([b"HELLO", b"2"], s)
    assert reply.startswith(b"*14\r\n") and s.proto == 2


def test_hello_auth_rejected(env):
    _, c = env
    assert run(c, "HELLO", "3", "AUTH", "u", "p")[0] == b"-ERR AUTH is not supported\r\n"


def test_multi_exec_is_one_atomic_commit(env):
    from persistkv.protocol.commands import Session
    db, c = env
    s = Session()
    assert c.execute([b"MULTI"], s)[0] == b"+OK\r\n"
    assert c.execute([b"SET", b"a", b"1"], s)[0] == b"+QUEUED\r\n"
    assert c.execute([b"SET", b"b", b"2"], s)[0] == b"+QUEUED\r\n"
    assert c.execute([b"GET", b"a"], s)[0] == b"+QUEUED\r\n"
    assert db.d == {} and db.commits == 0            # nothing applied yet
    reply, _ = c.execute([b"EXEC"], s)
    assert reply == b"*3\r\n+OK\r\n+OK\r\n$1\r\n1\r\n"
    assert db.commits == 1 and db.durable == {"a": "1", "b": "2"}


def test_multi_discard_nested_and_errors(env):
    from persistkv.protocol.commands import Session
    db, c = env
    s = Session()
    assert c.execute([b"EXEC"], s)[0] == b"-ERR EXEC without MULTI\r\n"
    assert c.execute([b"DISCARD"], s)[0] == b"-ERR DISCARD without MULTI\r\n"
    c.execute([b"MULTI"], s)
    assert c.execute([b"MULTI"], s)[0].startswith(b"-ERR MULTI calls")
    c.execute([b"SET", b"a", b"1"], s)
    assert c.execute([b"DISCARD"], s)[0] == b"+OK\r\n"
    assert db.d == {}
    c.execute([b"MULTI"], s)
    c.execute([b"SET", b"a", b"1"], s)
    c.execute([b"FOO"], s)                           # unknown cmd poisons the tx
    assert c.execute([b"EXEC"], s)[0].startswith(b"-EXECABORT")
    assert db.d == {} and db.commits == 0


def test_group_commit_one_sync_for_many_commands(env):
    db, c = env
    c.store.begin_group()
    for i in range(50):
        assert run(c, "SET", f"k{i}", "v")[0] == b"+OK\r\n"
    assert db.commits == 0 and db.durable == {}      # nothing synced mid-group
    c.store.end_group()
    assert db.commits == 1 and len(db.durable) == 50  # one sync covered all 50
    c.store.end_group()                                # nothing pending: no extra sync
    assert db.commits == 1
