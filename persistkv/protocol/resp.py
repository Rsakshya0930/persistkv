"""RESP2 parser and encoders. Pure functions/classes, no I/O."""
import re

CRLF = b"\r\n"
MAX_BULK_LEN = 64 * 1024 * 1024
MAX_ARRAY_LEN = 1_000_000
MAX_INLINE_LEN = 64 * 1024
MAX_BUFFER = MAX_BULK_LEN + 1024 * 1024

_INT = re.compile(rb"-?[0-9]{1,18}\Z")

OK = b"+OK\r\n"
PONG = b"+PONG\r\n"
NULL_BULK = b"$-1\r\n"
NULL_RESP3 = b"_\r\n"
EMPTY_ARRAY = b"*0\r\n"


class ProtocolError(Exception):
    """Malformed RESP input. The server replies with an error and closes."""


def _int(raw, what):
    raw = bytes(raw)
    if not _INT.match(raw):
        raise ProtocolError(what)
    return int(raw)


class Parser:
    """Incremental command parser.

    feed(data) appends bytes; next_command() returns one command (list of
    bytes) or None if more data is needed. Handles pipelining, partial reads,
    binary-safe bulk strings and inline (telnet-style) commands.
    """

    def __init__(self, max_bulk=MAX_BULK_LEN, max_array=MAX_ARRAY_LEN,
                 max_inline=MAX_INLINE_LEN, max_buffer=MAX_BUFFER):
        self._buf = bytearray()
        self._pos = 0
        self.max_bulk = max_bulk
        self.max_array = max_array
        self.max_inline = max_inline
        self.max_buffer = max_buffer

    def feed(self, data):
        self._buf += data
        if len(self._buf) - self._pos > self.max_buffer:
            raise ProtocolError("buffer limit exceeded")

    def next_command(self):
        while True:
            if self._pos >= len(self._buf):
                self._compact()
                return None
            res = self._parse_one()
            if res is None:
                self._compact()
                return None
            cmd, self._pos = res
            if cmd:
                if self._pos > (1 << 16):
                    self._compact()
                return cmd
            # empty command (blank line, *0, *-1): ignore and keep going

    def _compact(self):
        if self._pos:
            del self._buf[:self._pos]
            self._pos = 0

    def _parse_one(self):
        buf, pos = self._buf, self._pos
        if buf[pos] == 0x2A:  # '*'
            end = buf.find(CRLF, pos)
            if end == -1:
                if len(buf) - pos > self.max_inline:
                    raise ProtocolError("invalid multibulk length")
                return None
            n = _int(buf[pos + 1:end], "invalid multibulk length")
            p = end + 2
            if n > self.max_array:
                raise ProtocolError("invalid multibulk length")
            if n <= 0:
                return [], p
            args = []
            for _ in range(n):
                if p >= len(buf):
                    return None
                if buf[p] != 0x24:  # '$'
                    raise ProtocolError("expected '$', got '%s'" % chr(buf[p]))
                le = buf.find(CRLF, p)
                if le == -1:
                    if len(buf) - p > self.max_inline:
                        raise ProtocolError("invalid bulk length")
                    return None
                ln = _int(buf[p + 1:le], "invalid bulk length")
                if ln < 0 or ln > self.max_bulk:
                    raise ProtocolError("invalid bulk length")
                start = le + 2
                stop = start + ln
                if len(buf) < stop + 2:
                    return None
                if buf[stop:stop + 2] != CRLF:
                    raise ProtocolError("bulk string not terminated by CRLF")
                args.append(bytes(buf[start:stop]))
                p = stop + 2
            return args, p
        # inline command (e.g. from nc/telnet)
        nl = buf.find(b"\n", pos)
        if nl == -1:
            if len(buf) - pos > self.max_inline:
                raise ProtocolError("too big inline request")
            return None
        return bytes(buf[pos:nl]).rstrip(b"\r").split(), nl + 1


def _clean(s):
    b = s.encode() if isinstance(s, str) else s
    return b.replace(b"\r", b" ").replace(b"\n", b" ")


def simple_string(s):
    return b"+" + _clean(s) + CRLF


def error(msg):
    return b"-" + _clean(msg) + CRLF


def integer(n):
    return b":%d\r\n" % n


def bulk(value, proto=2):
    """Bulk string; None is $-1 in RESP2 and _ in RESP3."""
    if value is None:
        return NULL_BULK if proto == 2 else NULL_RESP3
    return b"$%d\r\n" % len(value) + value + CRLF


def resp_map(flat_encoded_pairs):
    """RESP3 map from [k1, v1, k2, v2, ...] (already encoded)."""
    return b"%%%d\r\n" % (len(flat_encoded_pairs) // 2) + b"".join(flat_encoded_pairs)


def array(encoded_items):
    return b"*%d\r\n" % len(encoded_items) + b"".join(encoded_items)
