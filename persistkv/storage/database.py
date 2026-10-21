"""Public storage-engine API: the `Database` class.

Usage:
    with Database("mydata.pkv") as db:
        db.set("foo", "bar")
        db.commit()
        db.get("foo")   # -> "bar"

    Database(path, wal=True)        # write-ahead log: sync() is the cheap ack point
    Database(path, readonly=True)   # lock-free snapshot reader (see refresh())

The index kind ("bplus"/"bst") and B+ order are recorded in the file's
superblock, so reopening needs no arguments; passing a conflicting explicit
value raises ValueError. Legacy (format v1) files are upgraded on open.

Durability model
  * without WAL: a write is durable after commit().
  * with WAL: a write is durable after sync() (one small sequential fsync);
    commit() is a checkpoint that folds the log into the tree and resets it.
  * set()/delete() always apply to this instance immediately.
"""

from __future__ import annotations

import os
from typing import Iterator, Tuple

from .. import _faults
from ..wal.wal import WAL, WALError
from .binary_format import INDEX_BPLUS, INDEX_BST, INDEX_UNKNOWN
from .bplus_tree import DEFAULT_MAX_KEYS, BPlusTree, bulk_load
from .errors import KeyNotFoundError, ReadOnlyError
from .storage import Storage
from .tree import BinaryTree

__all__ = ["Database", "KeyNotFoundError"]

_KIND_CODES = {"bst": INDEX_BST, "bplus": INDEX_BPLUS}
_KIND_NAMES = {v: k for k, v in _KIND_CODES.items()}
DEFAULT_CHECKPOINT_BYTES = 4 * 1024 * 1024


def _make_index(kind: str, storage: Storage, order: int):
    if kind == "bplus":
        return BPlusTree(storage, max_keys=order)
    if kind == "bst":
        return BinaryTree(storage)
    raise ValueError(f"Unknown index kind {kind!r}; expected 'bplus' or 'bst'")


class Database:
    def __init__(self, path: str, index: str = None, order: int = None, *,
                 readonly: bool = False, wal: bool = False,
                 checkpoint_bytes: int = DEFAULT_CHECKPOINT_BYTES):
        if index is not None and index not in _KIND_CODES:
            raise ValueError(f"Unknown index kind {index!r}; expected 'bplus' or 'bst'")
        want_kind = _KIND_CODES[index or "bplus"]
        want_order = order or DEFAULT_MAX_KEYS
        self._ro = readonly
        self._closed = False
        self._wal = None
        self._batch = None
        self._ckpt_bytes = checkpoint_bytes
        self.recovered_ops = 0
        self._storage = Storage(path, index_kind=want_kind,
                                order=want_order if want_kind == INDEX_BPLUS else 0,
                                readonly=readonly)
        try:
            self._setup(path, index, order, want_kind, want_order, wal)
        except BaseException:
            self._storage.close()
            raise

    def _setup(self, path, index, order, want_kind, want_order, use_wal):
        st = self._storage
        rec_kind, rec_order = st.index_kind, st.order
        if rec_kind != INDEX_UNKNOWN:
            if index is not None and _KIND_CODES[index] != rec_kind:
                raise ValueError(f"{path} was created with index={_KIND_NAMES[rec_kind]!r}; "
                                 f"cannot open it as {index!r}")
            kind = rec_kind
        else:
            kind = want_kind
        if kind == INDEX_BPLUS:
            if rec_order > 0 and order is not None and order != rec_order:
                raise ValueError(f"{path} was created with order={rec_order}; "
                                 f"cannot open it with order={order}")
            eff_order = rec_order if rec_order > 0 else want_order
        else:
            eff_order = DEFAULT_MAX_KEYS
        self._index_kind = _KIND_NAMES[kind]
        self._tree = _make_index(_KIND_NAMES[kind], st, eff_order)
        self._root_addr = st.root_addr
        self._entry_count = st.entry_count
        self._lsn = st.last_lsn
        if self._ro:
            return
        if st.is_legacy:                      # upgrade a v1 file to v2
            st.adopt_index(kind, eff_order if kind == INDEX_BPLUS else 0)
            st.commit(self._root_addr, self._entry_count)
        wal_path = path + ".wal"
        if use_wal:
            self._wal = WAL(wal_path, st.salt)
            self._recover()
        elif os.path.exists(wal_path) and os.path.getsize(wal_path) > 16:
            raise WALError(f"{wal_path} holds un-checkpointed writes; "
                           "open with wal=True to recover them first")

    # -- crash recovery -------------------------------------------------------

    def _recover(self) -> None:
        records, valid_end = self._wal.read_all(after_lsn=self._lsn)
        self._wal.truncate_to(valid_end)      # drop a torn tail
        for lsn, ops in records:
            for op in ops:
                try:
                    if op[0] == "set":
                        self._apply_set(op[1], op[2])
                    else:
                        self._apply_del(op[1])
                except KeyNotFoundError:
                    pass                      # idempotent replay
                self.recovered_ops += 1
            self._lsn = lsn
        if records:
            self.commit()                     # checkpoint recovered state
        elif self._wal.size:
            self._wal.reset()                 # only stale records <= last_lsn

    # -- reads ----------------------------------------------------------------

    def get(self, key: str) -> str:
        return self._tree.get(self._root_addr, key)

    def __contains__(self, key: str) -> bool:
        return self._tree.contains(self._root_addr, key)

    def mget(self, keys) -> list:
        results = []
        for key in keys:
            try:
                results.append(self.get(key))
            except KeyNotFoundError:
                results.append(None)
        return results

    def keys(self) -> Iterator[str]:
        for key, _value in self._tree.in_order(self._root_addr):
            yield key

    def items(self) -> Iterator[Tuple[str, str]]:
        yield from self._tree.in_order(self._root_addr)

    def __len__(self) -> int:
        return self._entry_count

    def range(self, start: str = None, end: str = None, limit: int = None):
        """Sorted (key, value) pairs with start <= key <= end (None = unbounded)."""
        n = 0
        for key, value in self._tree.in_order(self._root_addr):
            if start is not None and key < start:
                continue
            if end is not None and key > end:
                return
            if limit is not None and n >= limit:
                return
            n += 1
            yield key, value

    def refresh(self) -> None:
        """Snapshot readers: move to the newest committed state."""
        self._storage.refresh()
        self._root_addr = self._storage.root_addr
        self._entry_count = self._storage.entry_count

    # -- writes ---------------------------------------------------------------

    def _check_rw(self) -> None:
        if self._ro:
            raise ReadOnlyError("database was opened read-only")

    def _apply_set(self, key: str, value: str) -> None:
        self._root_addr, was_new = self._tree.insert(self._root_addr, key, value)
        if was_new:
            self._entry_count += 1

    def _apply_del(self, key: str) -> None:
        self._root_addr = self._tree.delete(self._root_addr, key)  # raises if missing
        self._entry_count -= 1

    def _log(self, op) -> None:
        if self._wal is None:
            return
        if self._batch is not None:
            self._batch.append(op)
            return
        self._lsn += 1
        self._wal.append(self._lsn, [op])

    def set(self, key: str, value: str) -> None:
        self._check_rw()
        self._apply_set(key, value)
        self._log(("set", key, value))

    def delete(self, key: str) -> None:
        self._check_rw()
        self._apply_del(key)
        self._log(("del", key))

    def begin_batch(self) -> None:
        """Group following writes into ONE atomic WAL record."""
        self._check_rw()
        if self._batch is None:
            self._batch = []

    def end_batch(self) -> None:
        ops, self._batch = self._batch, None
        if ops and self._wal is not None:
            self._lsn += 1
            self._wal.append(self._lsn, ops)

    def mset(self, pairs) -> None:
        """pairs: iterable of (key, value) -- one atomic batch."""
        nested = self._batch is not None
        if not nested:
            self.begin_batch()
        try:
            for key, value in pairs:
                self.set(key, value)
        finally:
            if not nested:
                self.end_batch()

    # -- durability ------------------------------------------------------------

    def sync(self) -> None:
        """Make all writes so far durable at the cheapest cost.
        WAL mode: fsync the log (checkpointing when it grows large).
        Otherwise: same as commit()."""
        self._check_rw()
        if self._wal is None:
            return self.commit()
        _faults.maybe_crash("wal:before_fsync")
        self._wal.sync()
        _faults.maybe_crash("wal:after_fsync")
        if self._wal.size >= self._ckpt_bytes:
            self.commit()

    def commit(self) -> None:
        """Checkpoint: fsync the tree + flip the superblock; reset the WAL."""
        self._check_rw()
        self._storage.commit(self._root_addr, self._entry_count, last_lsn=self._lsn)
        _faults.maybe_crash("ckpt:before_wal_reset")
        if self._wal is not None:
            self._wal.reset()

    def compact(self) -> Tuple[int, int]:
        """Rewrite the live tree into a fresh, perfectly packed file and swap it
        in atomically (reclaims the append-only garbage and restores fill factor).
        Returns (old_size, new_size) in bytes. B+ tree files only. Snapshot
        readers must reopen afterwards (a refreshed reader would still see the
        old file)."""
        self._check_rw()
        if self._index_kind != "bplus":
            raise NotImplementedError("compaction is implemented for the B+ tree index only")
        self.commit()                               # tree durable, WAL empty
        path = self._storage.path
        tmp = path + ".compact"
        for stale in (tmp, tmp + ".lock"):
            if os.path.exists(stale):
                os.remove(stale)
        old_size = os.path.getsize(path)
        n, order = self._entry_count, self._tree._max_keys
        new = Storage(tmp, index_kind=INDEX_BPLUS, order=order, salt=self._storage.salt)
        try:
            root = bulk_load(new, self.items(), n, order)
            new.commit(root, n, last_lsn=self._lsn)
        finally:
            new.close()
            if os.path.exists(tmp + ".lock"):
                os.remove(tmp + ".lock")
        _faults.maybe_crash("compact:before_swap")
        self._storage.replace_data_file(tmp)
        self._root_addr = self._storage.root_addr
        self._entry_count = self._storage.entry_count
        return old_size, os.path.getsize(path)

    def close(self, commit: bool = True) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if commit and not self._ro:
                self.commit()
        finally:
            if self._wal is not None:
                self._wal.close()
            self._storage.close()

    def __enter__(self) -> "Database":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close(commit=exc_type is None)
