import asyncio
import socket
import threading

import pytest

from persistkv.protocol.commands import Commands, Store
from persistkv.server import start_server

try:
    from .resp_fakes import FakeDB
except ImportError:
    from resp_fakes import FakeDB


@pytest.fixture
def server():
    db = FakeDB()
    cmds = Commands(Store(db))
    loop = asyncio.new_event_loop()
    ready, box = threading.Event(), {}

    def run():
        asyncio.set_event_loop(loop)

        async def boot():
            box["srv"] = await start_server(cmds, "127.0.0.1", 0)
            box["port"] = box["srv"].sockets[0].getsockname()[1]
            ready.set()
        loop.run_until_complete(boot())
        loop.run_forever()

    t = threading.Thread(target=run, daemon=True)
    t.start()
    assert ready.wait(5)
    yield box["port"], db

    async def shutdown():
        box["srv"].close()
        tasks = [x for x in asyncio.all_tasks() if x is not asyncio.current_task()]
        for x in tasks:
            x.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        loop.stop()

    asyncio.run_coroutine_threadsafe(shutdown(), loop)
    t.join(3)
    loop.close()


def recv_n(sock, n):
    data = b""
    while len(data) < n:
        chunk = sock.recv(n - len(data))
        if not chunk:
            break
        data += chunk
    return data


def connect(port):
    s = socket.create_connection(("127.0.0.1", port), timeout=3)
    return s


def test_raw_set_get(server):
    port, db = server
    with connect(port) as s:
        s.sendall(b"*3\r\n$3\r\nSET\r\n$4\r\nname\r\n$7\r\nsakshya\r\n")
        assert recv_n(s, 5) == b"+OK\r\n"
        s.sendall(b"*2\r\n$3\r\nGET\r\n$4\r\nname\r\n")
        assert recv_n(s, 13) == b"$7\r\nsakshya\r\n"
    assert db.durable == {"name": "sakshya"}


def test_pipeline_and_partial_writes(server):
    port, _ = server
    with connect(port) as s:
        s.sendall(b"*1\r\n$4\r\nPING\r\n*1\r\n$4\r\nPING\r\n")
        assert recv_n(s, 14) == b"+PONG\r\n+PONG\r\n"
        for byte in b"*1\r\n$4\r\nPING\r\n":
            s.sendall(bytes([byte]))
        assert recv_n(s, 7) == b"+PONG\r\n"


def test_garbage_gets_error_then_close_and_server_survives(server):
    port, _ = server
    with connect(port) as s:
        s.sendall(b"*1\r\nXXXX\r\n")
        reply = s.recv(200)
        assert reply.startswith(b"-ERR Protocol error")
        assert s.recv(10) == b""          # connection closed by server
    with connect(port) as s:              # server still healthy
        s.sendall(b"PING\r\n")
        assert recv_n(s, 7) == b"+PONG\r\n"


def test_quit_closes(server):
    port, _ = server
    with connect(port) as s:
        s.sendall(b"QUIT\r\n")
        assert recv_n(s, 5) == b"+OK\r\n"
        assert s.recv(10) == b""


@pytest.mark.parametrize("protocol", [None, 2, 3])
def test_redis_py_roundtrip(server, protocol):
    redis = pytest.importorskip("redis")
    port, db = server
    kw = {} if protocol is None else {"protocol": protocol}
    r = redis.Redis(port=port, decode_responses=True, **kw)
    assert r.ping() is True
    assert r.set("a", "1") is True
    assert r.get("a") == "1"
    assert r.get("nope") is None
    assert r.mset({"b": "2", "c": "3"}) is True
    assert r.mget(["a", "b", "zz"]) == ["1", "2", None]
    assert r.exists("a", "b") == 2
    assert sorted(r.keys("*")) == ["a", "b", "c"]
    assert r.dbsize() == 3
    assert r.delete("a", "zz") == 1
    assert r.delete("a") == 0
    with r.pipeline() as p:
        p.set("x", "10").get("x").delete("x")
        assert p.execute() == [True, "10", 1]
    assert db.durable == db.d
