"""Low-level binary (de)serialization for PersistKV's on-disk format.

On-disk layout
--------------
    [ SUPERBLOCK  | fixed size, offset 0            ]
    [ NODE RECORD | variable length, appended        ]
    [ NODE RECORD | variable length, appended        ]
    [ ...                                            ]

The superblock is the single fixed-location structure in the file. Every
other record (tree nodes) is appended and never overwritten in place --
this is what makes the storage engine "append-only" / copy-on-write, and
is what makes a torn write during a crash safe to detect (the superblock
is only updated, atomically, once the new data is fully on disk).

Superblock format (SUPERBLOCK_SIZE bytes, the rest zero-padded):
    magic       : 8s   b"PKVDB001"
    root_addr   : Q    file offset of the current tree root node
                        (0 means "empty tree")
    entry_count : Q    number of live keys (informational)

Node record format (variable length):
    key_len     : I
    key         : key_len bytes (utf-8)
    val_len     : I   (0xFFFFFFFF sentinel means "no value / internal use",
                        currently unused -- reserved for future tombstones)
    val         : val_len bytes (utf-8)
    left_addr   : Q   file offset of left child, 0 = no child
    right_addr  : Q   file offset of right child, 0 = no child

Addresses are byte offsets into the file. Offset 0 is inside the
superblock and can therefore never be a real node address, so it
doubles as a safe "null pointer" sentinel.
"""

from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass
from typing import Optional

MAGIC = b"PKVDB001"
SUPERBLOCK_STRUCT = struct.Struct("<8sQQ")
SUPERBLOCK_SIZE = 4096  # padded out to a full block for future WAL/lock use

NODE_HEADER_STRUCT = struct.Struct("<II")
NODE_ADDR_STRUCT = struct.Struct("<QQ")

NULL = 0  # sentinel address meaning "no node"


@dataclass(frozen=True)
class Superblock:
    root_addr: int
    entry_count: int

    def pack(self) -> bytes:
        body = SUPERBLOCK_STRUCT.pack(MAGIC, self.root_addr, self.entry_count)
        return body + b"\x00" * (SUPERBLOCK_SIZE - len(body))

    @classmethod
    def unpack(cls, raw: bytes) -> "Superblock":
        magic, root_addr, entry_count = SUPERBLOCK_STRUCT.unpack_from(raw)
        if magic != MAGIC:
            raise ValueError(
                f"Not a PersistKV file (bad magic {magic!r}); "
                "refusing to open -- file may be corrupt or foreign."
            )
        return cls(root_addr=root_addr, entry_count=entry_count)

    @classmethod
    def empty(cls) -> "Superblock":
        return cls(root_addr=NULL, entry_count=0)


@dataclass(frozen=True)
class NodeRecord:
    key: str
    value: str
    left_addr: int = NULL
    right_addr: int = NULL

    def pack(self) -> bytes:
        key_b = self.key.encode("utf-8")
        val_b = self.value.encode("utf-8")
        header = NODE_HEADER_STRUCT.pack(len(key_b), len(val_b))
        addrs = NODE_ADDR_STRUCT.pack(self.left_addr, self.right_addr)
        return header + key_b + val_b + addrs

    @classmethod
    def unpack_from(cls, raw: bytes, offset: int = 0) -> "NodeRecord":
        key_len, val_len = NODE_HEADER_STRUCT.unpack_from(raw, offset)
        pos = offset + NODE_HEADER_STRUCT.size
        key = raw[pos:pos + key_len].decode("utf-8")
        pos += key_len
        value = raw[pos:pos + val_len].decode("utf-8")
        pos += val_len
        left_addr, right_addr = NODE_ADDR_STRUCT.unpack_from(raw, pos)
        return cls(key=key, value=value, left_addr=left_addr, right_addr=right_addr)

    @staticmethod
    def header_size() -> int:
        return NODE_HEADER_STRUCT.size

    @staticmethod
    def trailer_size() -> int:
        return NODE_ADDR_STRUCT.size


# ---------------------------------------------------------------------------
# Superblock v2 (format version 2)
#
# The 4096-byte superblock region holds TWO independent 2048-byte slots
# (A at offset 0, B at offset 2048) so the data area still starts at 4096.
# Each commit writes the slot that is NOT currently authoritative; on open
# the valid slot (magic + CRC32 ok) with the highest txn_id wins. A torn
# superblock write therefore damages only the new slot and the previous
# commit remains readable.
#
# Slot layout (little endian), then a CRC32 of those bytes, zero padded:
#     magic       8s   b"PKVDB002"
#     version     H    2
#     index_kind  B    0=unknown(legacy) 1=bst 2=bplus
#     (pad)       x
#     order       I    B+ tree max_keys (0 for bst)
#     root_addr   Q
#     entry_count Q
#     txn_id      Q    increases by 1 on every commit
#     last_lsn    Q    last WAL record folded into this commit
#     salt        Q    random id, copied into the WAL header
#     crc32       I
# ---------------------------------------------------------------------------

MAGIC_V2 = b"PKVDB002"
FORMAT_VERSION = 2
SLOT_SIZE = SUPERBLOCK_SIZE // 2
SLOT_STRUCT = struct.Struct("<8sHBxIQQQQQ")
_CRC_STRUCT = struct.Struct("<I")

INDEX_UNKNOWN, INDEX_BST, INDEX_BPLUS = 0, 1, 2


@dataclass(frozen=True)
class SuperblockV2:
    index_kind: int
    order: int
    root_addr: int
    entry_count: int
    txn_id: int
    last_lsn: int
    salt: int

    def pack(self) -> bytes:
        body = SLOT_STRUCT.pack(MAGIC_V2, FORMAT_VERSION, self.index_kind, self.order,
                                self.root_addr, self.entry_count, self.txn_id,
                                self.last_lsn, self.salt)
        return (body + _CRC_STRUCT.pack(zlib.crc32(body))).ljust(SLOT_SIZE, b"\x00")

    @classmethod
    def unpack(cls, raw: bytes) -> Optional["SuperblockV2"]:
        """Return the slot, or None if it is not a valid v2 slot (wrong magic,
        short, or CRC mismatch -- e.g. a torn write)."""
        n = SLOT_STRUCT.size
        if len(raw) < n + _CRC_STRUCT.size or raw[:8] != MAGIC_V2:
            return None
        body = bytes(raw[:n])
        (crc,) = _CRC_STRUCT.unpack_from(raw, n)
        if zlib.crc32(body) != crc:
            return None
        _m, ver, kind, order, root, count, txn, lsn, salt = SLOT_STRUCT.unpack(body)
        if ver != FORMAT_VERSION:
            return None
        return cls(kind, order, root, count, txn, lsn, salt)
