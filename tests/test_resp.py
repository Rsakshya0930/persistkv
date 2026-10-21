import random

import pytest

from persistkv.protocol.resp import (Parser, ProtocolError, array, bulk,
                                     error, integer, simple_string)

SET = b"*3\r\n$3\r\nSET\r\n$4\r\nname\r\n$7\r\nsakshya\r\n"


def drain(p):
    out = []
    while (c := p.next_command()) is not None:
        out.append(c)
    return out


def test_parse_set():
    p = Parser()
    p.feed(SET)
    assert drain(p) == [[b"SET", b"name", b"sakshya"]]


def test_split_at_every_byte_boundary():
    p, got = Parser(), []
    for i in range(len(SET)):
        p.feed(SET[i:i + 1])
        got += drain(p)
    assert got == [[b"SET", b"name", b"sakshya"]]


def test_pipelined_commands():
    p = Parser()
    p.feed(SET + b"*1\r\n$4\r\nPING\r\n" + SET)
    assert [c[0] for c in drain(p)] == [b"SET", b"PING", b"SET"]


def test_binary_safe_bulk():
    p = Parser()
    p.feed(b"*3\r\n$3\r\nSET\r\n$1\r\nk\r\n$4\r\na\r\nb\r\n")
    assert drain(p) == [[b"SET", b"k", b"a\r\nb"]]


def test_inline_and_blank_lines():
    p = Parser()
    p.feed(b"PING\r\n\r\nGET  foo\n")
    assert drain(p) == [[b"PING"], [b"GET", b"foo"]]


def test_empty_and_null_arrays_ignored():
    p = Parser()
    p.feed(b"*0\r\n*-1\r\n*1\r\n$4\r\nPING\r\n")
    assert drain(p) == [[b"PING"]]


@pytest.mark.parametrize("bad", [
    b"*x\r\n", b"*1\r\nfoo\r\n", b"*1\r\n$-5\r\n", b"*1\r\n$3\r\nabcXX",
    b"*1\r\n$999999999999\r\n", b"*99999999\r\n", b"*1\r\n$a\r\n",
])
def test_protocol_errors(bad):
    p = Parser()
    p.feed(bad)
    with pytest.raises(ProtocolError):
        drain(p)


def test_buffer_limit():
    p = Parser(max_buffer=10)
    with pytest.raises(ProtocolError):
        p.feed(b"*3\r\n$3\r\nSET\r\n")


def test_encoders():
    assert simple_string("OK") == b"+OK\r\n"
    assert error("ERR x\r\ny") == b"-ERR x  y\r\n"
    assert integer(-3) == b":-3\r\n"
    assert bulk(b"hi") == b"$2\r\nhi\r\n"
    assert bulk(None) == b"$-1\r\n"
    assert array([bulk(b"a"), integer(1)]) == b"*2\r\n$1\r\na\r\n:1\r\n"


def test_fuzz_never_crashes_or_hangs():
    rng = random.Random(1234)
    alphabet = b"*$:+-\r\n0123456789abcXYZ "
    for _ in range(3000):
        data = bytes(rng.choice(alphabet) for _ in range(rng.randint(0, 60)))
        p = Parser(max_bulk=50, max_array=20, max_inline=40, max_buffer=200)
        try:
            p.feed(data)
            for _ in range(100):  # bounded: a hang would exceed this
                if p.next_command() is None:
                    break
            else:
                pytest.fail("parser did not terminate on %r" % data)
        except ProtocolError:
            pass
