"""Public storage-engine API: the `Database` class.

This is the surface the command layer (Phase 3, RESP handlers) and the
CLI/demo script are meant to call. Everything below it (Storage,
BinaryTree, binary_format) is an implementation detail that can change
(e.g. swapped for a B+ tree) without breaking callers of this class.

Usage:
    with Database("mydata.pkv") as db:
        db.set("foo", "bar")
        db.commit()
        db.get("foo")   # -> "bar"
"""

from __future__ import annotations

from typing import Iterator, Tuple

from .binary_format import NULL
from .storage import Storage
from .tree import BinaryTree, KeyNotFoundError

__all__ = ["Database", "KeyNotFoundError"]


class Database:
    def __init__(self, path: str):
        self._storage = Storage(path)
        self._tree = BinaryTree(self._storage)
        # In-memory "working" root: writes update this immediately so a
        # single session sees its own uncommitted writes, but it only
        # becomes durable (survives a crash/close) once commit() runs.
        self._root_addr = self._storage.root_addr
        self._entry_count = self._storage.entry_count

    # -- reads ------------------------------------------------------------

    def get(self, key: str) -> str:
        return self._tree.get(self._root_addr, key)

    def __contains__(self, key: str) -> bool:
        return self._tree.contains(self._root_addr, key)

    def mget(self, keys) -> list:
        """Return a value (or None if missing) for each key, in order --
        mirrors Redis's MGET semantics."""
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

    # -- writes -------------------------------------------------------------

    def set(self, key: str, value: str) -> None:
        self._root_addr, was_new = self._tree.insert(self._root_addr, key, value)
        if was_new:
            self._entry_count += 1

    def mset(self, pairs) -> None:
        """pairs: iterable of (key, value) -- mirrors Redis's MSET."""
        for key, value in pairs:
            self.set(key, value)

    def delete(self, key: str) -> None:
        self._root_addr = self._tree.delete(self._root_addr, key)
        self._entry_count -= 1

    # -- durability ----------------------------------------------------------

    def commit(self) -> None:
        """Make all writes since the last commit() durable. Uncommitted
        writes are visible to this Database instance but are lost if the
        process crashes or close() is never called."""
        self._storage.commit(self._root_addr, self._entry_count)

    def close(self, commit: bool = True) -> None:
        if commit:
            self.commit()
        self._storage.close()

    def __enter__(self) -> "Database":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        # Don't silently commit a transaction that failed with an
        # exception -- only auto-commit on a clean exit.
        self.close(commit=exc_type is None)
