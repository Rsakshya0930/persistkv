"""File-level storage manager: owns the open file handle, the append
cursor, the superblock, and atomic commit.

This module knows nothing about trees or keys -- it just knows how to
append raw node bytes and durably swap the "current root" pointer. That
separation keeps the crash-safety logic (this file) independent of the
indexing data structure (tree.py), so the B+ tree upgrade later only
touches tree.py.
"""

from __future__ import annotations

import dataclasses
import os
import struct

import portalocker

from .. import _faults
from .binary_format import (INDEX_UNKNOWN, MAGIC, NULL, SLOT_SIZE, SUPERBLOCK_SIZE,
                            NodeRecord, Superblock, SuperblockV2)
from .errors import CorruptDatabaseError, DatabaseLockedError, ReadOnlyError

_RECORD_LEN_STRUCT = struct.Struct("<I")


class Storage:
    """Owns a single PersistKV database file on disk.

    * creates a fresh file (two superblock slots) if none exists
    * append-only writes of records, returning their file offset
    * atomic commit: fsync data, then write+fsync the *inactive* superblock
      slot with txn_id+1 (a torn write can only damage the new slot)
    * writer exclusivity via a separate "<path>.lock" file (non-blocking;
      raises DatabaseLockedError) so the data file stays readable
    * readonly=True opens a lock-free snapshot reader; refresh() moves it to
      the newest committed state
    """

    def __init__(self, path: str, index_kind: int = INDEX_UNKNOWN, order: int = 0,
                 readonly: bool = False, salt: int = None):
        self.path = path
        self.readonly = readonly
        self._lock_fd = None
        self._fd = None
        self.is_legacy = False
        try:
            if readonly:
                if not os.path.exists(path):
                    raise FileNotFoundError(path)
                self._fd = open(path, "rb")
                self._load_superblock()
            else:
                self._acquire_lock()
                is_new = not os.path.exists(path) or os.path.getsize(path) == 0
                self._fd = open(path, "w+b" if is_new else "r+b")
                if is_new:
                    self._sb = SuperblockV2(index_kind, order, NULL, 0, 1, 0,
                                            salt if salt is not None
                                            else int.from_bytes(os.urandom(8), "little"))
                    self._slot = 0
                    self._fd.write(self._sb.pack().ljust(SUPERBLOCK_SIZE, b"\x00"))
                    self._fd.flush()
                    os.fsync(self._fd.fileno())
                else:
                    self._load_superblock()
        except BaseException:
            self._release()
            raise
        self._fd.seek(0, os.SEEK_END)
        self._write_offset = max(self._fd.tell(), SUPERBLOCK_SIZE)

    # -- locking ----------------------------------------------------------

    def _acquire_lock(self) -> None:
        self._lock_fd = open(self.path + ".lock", "a+b")
        try:
            portalocker.lock(self._lock_fd, portalocker.LOCK_EX | portalocker.LOCK_NB)
        except portalocker.exceptions.LockException:
            raise DatabaseLockedError(
                f"{self.path} is already open for writing by another instance/process")

    def _release(self) -> None:
        if self._lock_fd is not None and not self._lock_fd.closed:
            try:
                portalocker.unlock(self._lock_fd)
            finally:
                self._lock_fd.close()
        if self._fd is not None and not self._fd.closed:
            self._fd.close()

    # -- superblock -------------------------------------------------------

    def _load_superblock(self) -> None:
        self._fd.seek(0)
        raw = self._fd.read(SUPERBLOCK_SIZE)
        cands = []
        for slot in (0, 1):
            sb = SuperblockV2.unpack(raw[slot * SLOT_SIZE:(slot + 1) * SLOT_SIZE])
            if sb is not None:
                cands.append((sb.txn_id, slot, sb))
        if cands:
            _txn, self._slot, self._sb = max(cands, key=lambda t: t[0])
            self.is_legacy = False
            return
        if raw[:8] == MAGIC and len(raw) >= 24:      # format v1 file
            v1 = Superblock.unpack(raw)
            self._sb = SuperblockV2(INDEX_UNKNOWN, 0, v1.root_addr, v1.entry_count, 0, 0,
                                    int.from_bytes(os.urandom(8), "little"))
            self._slot = None                        # first v2 commit goes to slot B
            self.is_legacy = True
            return
        raise CorruptDatabaseError(
            f"{self.path}: not a PersistKV file (bad magic), or both superblocks are corrupt")

    def refresh(self) -> None:
        """Re-read the superblock (readers: move to the newest committed snapshot)."""
        self._load_superblock()

    def adopt_index(self, kind: int, order: int) -> None:
        """Record index kind/order for a legacy file (persisted by the next commit)."""
        self._sb = dataclasses.replace(self._sb, index_kind=kind, order=order)

    @property
    def root_addr(self) -> int:
        return self._sb.root_addr

    @property
    def entry_count(self) -> int:
        return self._sb.entry_count

    @property
    def index_kind(self) -> int:
        return self._sb.index_kind

    @property
    def order(self) -> int:
        return self._sb.order

    @property
    def last_lsn(self) -> int:
        return self._sb.last_lsn

    @property
    def salt(self) -> int:
        return self._sb.salt

    @property
    def txn_id(self) -> int:
        return self._sb.txn_id

    def _check_writable(self) -> None:
        if self.readonly:
            raise ReadOnlyError("storage was opened read-only")

    # -- node I/O -----------------------------------------------------------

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
        self._check_writable()
        addr = self._write_offset
        data = node.pack()
        self._fd.seek(addr)
        self._fd.write(data)
        self._write_offset = addr + len(data)
        return addr

    # Generic length-prefixed records (used by the B+ tree).

    def write_record(self, payload: bytes) -> int:
        """Append an arbitrary byte payload; returns its file offset."""
        self._check_writable()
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

    # -- atomic commit ------------------------------------------------------

    def commit(self, new_root_addr: int, new_entry_count: int, last_lsn=None) -> None:
        """Durably make `new_root_addr` the current tree root.

        1. fsync all appended node data.
        2. write the *inactive* superblock slot (txn_id+1, CRC) and fsync.
        A crash before 2 completes leaves the previous slot authoritative; a
        torn slot fails its CRC and is ignored on open. Nothing is ever
        half-committed.
        """
        self._check_writable()
        _faults.maybe_crash("commit:before_fsync_data")
        self._fd.flush()
        os.fsync(self._fd.fileno())
        _faults.maybe_crash("commit:after_fsync_data")

        sb = dataclasses.replace(
            self._sb, root_addr=new_root_addr, entry_count=new_entry_count,
            txn_id=self._sb.txn_id + 1,
            last_lsn=self._sb.last_lsn if last_lsn is None else last_lsn)
        slot = 1 if self._slot is None else 1 - self._slot
        data = sb.pack()
        self._fd.seek(slot * SLOT_SIZE)
        self._fd.write(data[:30])
        self._fd.flush()
        _faults.maybe_crash("commit:mid_superblock")    # torn superblock write
        self._fd.write(data[30:])
        self._fd.flush()
        _faults.maybe_crash("commit:after_superblock_write")
        os.fsync(self._fd.fileno())
        _faults.maybe_crash("commit:after_superblock_fsync")
        self._sb, self._slot, self.is_legacy = sb, slot, False

    def replace_data_file(self, new_path: str) -> None:
        """Atomically swap in a fully written, committed file (compaction).
        The writer lock (a separate file) is held throughout. On Windows this
        fails if another process still has the data file open; the original
        file is reopened and the error re-raised."""
        self._check_writable()
        self._fd.flush()
        os.fsync(self._fd.fileno())
        self._fd.close()
        try:
            os.replace(new_path, self.path)
        finally:
            self._fd = open(self.path, "r+b")
            self._load_superblock()
            self._fd.seek(0, os.SEEK_END)
            self._write_offset = max(self._fd.tell(), SUPERBLOCK_SIZE)

    # -- lifecycle ------------------------------------------------------------

    def close(self) -> None:
        if self._fd is None or self._fd.closed:
            return
        if not self.readonly:
            self._fd.flush()
            os.fsync(self._fd.fileno())
        self._release()

    def __enter__(self) -> "Storage":
        return self

    def __exit__(self, *exc) -> None:
        self.close()
