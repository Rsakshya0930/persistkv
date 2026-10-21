"""Write-ahead (redo) log for PersistKV.

File layout:  [ header: magic(8) salt(Q) ] [ record ]*
Record:       body_len(I) crc32(body)(I) body
Body:         lsn(Q) then ONE op, or a BATCH of ops (atomic as a unit: one CRC)
Ops:          SET  1: klen(I) vlen(I) key value
              DEL  2: klen(I) key
              BATCH 3: n(I) then n x (op-code + payload)

The salt ties a WAL to the database that created it (copied from the
superblock), so a stale/foreign log is refused instead of replayed.
Replay stops at the first short or CRC-bad record (a torn tail) and the file
is truncated there.
"""
from __future__ import annotations

import os
import struct
import zlib
from typing import List, Tuple

MAGIC = b"PKVWAL01"
_HDR = struct.Struct("<8sQ")
_REC = struct.Struct("<II")
_LSN = struct.Struct("<Q")
_KV = struct.Struct("<II")
_K = struct.Struct("<I")
OP_SET, OP_DEL, OP_BATCH = 1, 2, 3
_MAX_BODY = 1 << 30

Op = Tuple[str, ...]          # ("set", key, value) | ("del", key)


class WALError(RuntimeError):
    pass


def _enc_op(op: Op) -> bytes:
    if op[0] == "set":
        kb, vb = op[1].encode("utf-8"), op[2].encode("utf-8")
        return bytes([OP_SET]) + _KV.pack(len(kb), len(vb)) + kb + vb
    kb = op[1].encode("utf-8")
    return bytes([OP_DEL]) + _K.pack(len(kb)) + kb


def _dec_op(buf: bytes, pos: int) -> Tuple[Op, int]:
    code = buf[pos]
    pos += 1
    if code == OP_SET:
        kl, vl = _KV.unpack_from(buf, pos)
        pos += _KV.size
        if pos + kl + vl > len(buf):
            raise ValueError("short SET")
        key = buf[pos:pos + kl].decode("utf-8")
        val = buf[pos + kl:pos + kl + vl].decode("utf-8")
        return ("set", key, val), pos + kl + vl
    if code == OP_DEL:
        (kl,) = _K.unpack_from(buf, pos)
        pos += _K.size
        if pos + kl > len(buf):
            raise ValueError("short DEL")
        return ("del", buf[pos:pos + kl].decode("utf-8")), pos + kl
    raise ValueError("bad op code")


def encode_record(lsn: int, ops: List[Op]) -> bytes:
    if len(ops) == 1:
        payload = _enc_op(ops[0])
    else:
        payload = bytes([OP_BATCH]) + _K.pack(len(ops)) + b"".join(_enc_op(o) for o in ops)
    body = _LSN.pack(lsn) + payload
    return _REC.pack(len(body), zlib.crc32(body)) + body


def decode_body(body: bytes) -> Tuple[int, List[Op]]:
    (lsn,) = _LSN.unpack_from(body, 0)
    pos = _LSN.size
    if body[pos] == OP_BATCH:
        (n,) = _K.unpack_from(body, pos + 1)
        pos += 1 + _K.size
        ops = []
        for _ in range(n):
            op, pos = _dec_op(body, pos)
            ops.append(op)
    else:
        op, pos = _dec_op(body, pos)
        ops = [op]
    if pos != len(body):
        raise ValueError("trailing bytes")
    return lsn, ops


class WAL:
    def __init__(self, path: str, salt: int):
        self.path, self.salt = path, salt
        fresh = not os.path.exists(path) or os.path.getsize(path) < _HDR.size
        self._fd = open(path, "w+b" if fresh else "r+b")
        if fresh:
            self._write_header()
        else:
            magic, got = _HDR.unpack(self._fd.read(_HDR.size))
            if magic != MAGIC or got != salt:
                self._fd.close()
                raise WALError(f"{path} does not belong to this database "
                               "(bad magic or salt); refusing to replay it")
        self._fd.seek(0, os.SEEK_END)
        self._end = self._fd.tell()

    def _write_header(self) -> None:
        self._fd.seek(0)
        self._fd.truncate()
        self._fd.write(_HDR.pack(MAGIC, self.salt))
        self._fd.flush()
        os.fsync(self._fd.fileno())
        self._end = _HDR.size

    @property
    def size(self) -> int:
        """Bytes of log records currently held (excludes the header)."""
        return self._end - _HDR.size

    def read_all(self, after_lsn: int):
        """Return ([(lsn, ops), ...] with lsn > after_lsn, valid_end_offset)."""
        self._fd.seek(_HDR.size)
        pos, out = _HDR.size, []
        while True:
            h = self._fd.read(_REC.size)
            if len(h) < _REC.size:
                break
            blen, crc = _REC.unpack(h)
            if blen < _LSN.size + 1 or blen > _MAX_BODY:
                break
            body = self._fd.read(blen)
            if len(body) < blen or zlib.crc32(body) != crc:
                break
            try:
                lsn, ops = decode_body(body)
            except (struct.error, ValueError, UnicodeDecodeError, IndexError):
                break
            pos += _REC.size + blen
            if lsn > after_lsn:
                out.append((lsn, ops))
        return out, pos

    def truncate_to(self, offset: int) -> None:
        if offset < self._end:
            self._fd.truncate(offset)
            self._fd.flush()
            os.fsync(self._fd.fileno())
            self._end = offset

    def append(self, lsn: int, ops: List[Op]) -> None:
        data = encode_record(lsn, ops)
        self._fd.seek(self._end)
        self._fd.write(data)
        self._fd.flush()                  # to the OS; durable only after sync()
        self._end += len(data)

    def sync(self) -> None:
        self._fd.flush()
        os.fsync(self._fd.fileno())

    def reset(self) -> None:
        """Discard all records (call only after a durable checkpoint)."""
        self._write_header()

    def close(self) -> None:
        if not self._fd.closed:
            self._fd.flush()
            self._fd.close()
