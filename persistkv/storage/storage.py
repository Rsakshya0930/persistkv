"""File-level storage manager: owns the open file handle, the append
cursor, the superblock, and atomic commit.

This module knows nothing about trees or keys -- it just knows how to
append raw node bytes and durably swap the "current root" pointer. That
separation keeps the crash-safety logic (this file) independent of the
indexing data structure (tree.py), so the B+ tree upgrade later only
touches tree.py.
"""

from __future__ import annotations

import os
import struct
from typing import Optional

import portalocker

from .binary_format import NULL, NodeRecord, Superblock, SUPERBLOCK_SIZE

_RECORD_LEN_STRUCT = struct.Struct("<I")


class Storage:
    """Owns a single PersistKV database file on disk.

    Responsibilities:
      * create a fresh file with an empty superblock if one doesn't exist
      * append-only writes of node records, returning their file offset
      * read a node record back given its offset
      * atomic commit: fsync data, then fsync an updated superblock
      * an exclusive file lock for the lifetime of the handle (single
        writer -- see docs/storage-format.md for the concurrency model)
    """

    def __init__(self, path: str):
        self.path = path
        is_new = not os.path.exists(path) or os.path.getsize(path) == 0
        # Open for read/write, create if missing.
        self._fd = open(path, "r+b" if not is_new else "w+b")
        portalocker.lock(self._fd, portalocker.LOCK_EX)

        if is_new:
            self._superblock = Superblock.empty()
            self._fd.write(self._superblock.pack())
            self._fd.flush()
            os.fsync(self._fd.fileno())
        else:
            self._fd.seek(0)
            raw = self._fd.read(SUPERBLOCK_SIZE)
            self._superblock = Superblock.unpack(raw)

        # Append cursor always starts at end-of-file.
        self._fd.seek(0, os.SEEK_END)
        self._write_offset = self._fd.tell()
        if self._write_offset < SUPERBLOCK_SIZE:
            self._write_offset = SUPERBLOCK_SIZE

    # -- superblock / root pointer -----------------------------------

    @property
    def root_addr(self) -> int:
        return self._superblock.root_addr

    @property
    def entry_count(self) -> int:
        return self._superblock.entry_count

    # -- node I/O -------------------------------------------------------

    def read_node(self, addr: int) -> NodeRecord:
        if addr == NULL:
            raise ValueError("Attempted to read the NULL address")
        self._fd.seek(addr)
        header = self._fd.read(NodeRecord.header_size())
        key_len, val_len = struct.unpack("<II", header)
        rest = self._fd.read(key_len + val_len + NodeRecord.trailer_size())
        return NodeRecord.unpack_from(header + rest)

    def write_node(self, node: NodeRecord) -> int:
        """Append a node record; returns its file offset (its address)."""
        addr = self._write_offset
        data = node.pack()
        self._fd.seek(addr)
        self._fd.write(data)
        self._write_offset = addr + len(data)
        return addr

    # -- generic length-prefixed records ---------------------------------
    #
    # A type-agnostic append/read pair used by the B+ tree index (and
    # reusable later by the WAL): every record is stored as a 4-byte
    # little-endian length prefix followed by that many bytes of caller-
    # defined payload. Unlike write_node/read_node above (which know the
    # BST's specific on-disk shape), this layer has no opinion about what
    # the payload means -- bplus_format.py does the (de)serialization.

    def write_record(self, payload: bytes) -> int:
        """Append an arbitrary byte payload; returns its file offset."""
        addr = self._write_offset
        self._fd.seek(addr)
        self._fd.write(_RECORD_LEN_STRUCT.pack(len(payload)))
        self._fd.write(payload)
        self._write_offset = addr + _RECORD_LEN_STRUCT.size + len(payload)
        return addr

    def read_record(self, addr: int) -> bytes:
        if addr == NULL:
            raise ValueError("Attempted to read the NULL address")
        self._fd.seek(addr)
        (length,) = _RECORD_LEN_STRUCT.unpack(self._fd.read(_RECORD_LEN_STRUCT.size))
        return self._fd.read(length)

    # -- atomic commit ---------------------------------------------------

    def commit(self, new_root_addr: int, new_entry_count: int) -> None:
        """Durably make `new_root_addr` the current tree root.

        Ordering is what makes this crash-safe: all node data for the new
        tree has already been appended (write_node calls happen before
        commit() is invoked) and is flushed/fsynced *before* the
        superblock -- the single source of truth for "what is committed"
        -- is overwritten. If the process dies between the two fsyncs,
        reopening the file finds the *old* superblock and therefore the
        *old*, still-fully-valid, root. Nothing is ever half-committed.
        """
        self._fd.flush()
        os.fsync(self._fd.fileno())

        self._superblock = Superblock(root_addr=new_root_addr, entry_count=new_entry_count)
        self._fd.seek(0)
        self._fd.write(self._superblock.pack())
        self._fd.flush()
        os.fsync(self._fd.fileno())

    # -- lifecycle --------------------------------------------------------

    def close(self) -> None:
        if self._fd.closed:
            return
        self._fd.flush()
        os.fsync(self._fd.fileno())
        portalocker.unlock(self._fd)
        self._fd.close()

    def __enter__(self) -> "Storage":
        return self

    def __exit__(self, *exc) -> None:
        self.close()
