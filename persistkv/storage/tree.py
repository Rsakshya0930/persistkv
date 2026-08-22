"""An immutable, copy-on-write binary search tree stored on disk.

This is the Phase-1 prototype index structure (matching the synopsis's
"initial binary tree prototype" step, before the B+ tree upgrade). It is
deliberately the simplest possible persistent index so the durability and
commit machinery (storage.py) can be built and tested independently of
tree balancing.

Persistence strategy -- "path copying":
    Because node records in the file are never overwritten, an insert or
    delete cannot mutate an existing node. Instead we copy every node
    along the root-to-leaf path that changes, wire the copies to the
    *existing* (untouched) subtrees that didn't change, and write only
    the new/copied nodes. The caller gets back the address of a brand
    new root; the old root and old tree are still on disk, unmodified,
    until a future compaction reclaims the space.

    This is the same idea used by the DBDB reference implementation and
    by real systems like LMDB/immutable B-trees -- it's what makes
    Storage.commit() a simple pointer swap instead of an in-place
    mutation that could tear on a crash.

Complexity note: an unbalanced BST degrades to O(n) on adversarial
insert order. That's acceptable for the prototype; the B+ tree upgrade
(Phase 1b) replaces this module's internals while keeping the same
public get/insert/delete interface.
"""

from __future__ import annotations

from typing import Optional

from .binary_format import NULL, NodeRecord
from .errors import KeyNotFoundError
from .storage import Storage

__all__ = ["BinaryTree", "KeyNotFoundError"]


class BinaryTree:
    """Persistent copy-on-write BST index over a Storage instance."""

    def __init__(self, storage: Storage):
        self._storage = storage

    # -- reads --------------------------------------------------------

    def get(self, root_addr: int, key: str) -> str:
        addr = root_addr
        while addr != NULL:
            node = self._storage.read_node(addr)
            if key == node.key:
                return node.value
            addr = node.left_addr if key < node.key else node.right_addr
        raise KeyNotFoundError(key)

    def contains(self, root_addr: int, key: str) -> bool:
        try:
            self.get(root_addr, key)
            return True
        except KeyNotFoundError:
            return False

    def in_order(self, root_addr: int):
        """Yield (key, value) pairs in sorted key order. Used for range
        scans (e.g. the MGET-adjacent future KEYS/RANGE commands) and
        for tests/benchmarks."""
        stack = []
        addr = root_addr
        while stack or addr != NULL:
            while addr != NULL:
                node = self._storage.read_node(addr)
                stack.append((addr, node))
                addr = node.left_addr
            addr, node = stack.pop()
            yield node.key, node.value
            addr = node.right_addr

    # -- writes (return the NEW root address; do not mutate in place) --

    def insert(self, root_addr: int, key: str, value: str) -> tuple[int, bool]:
        """Insert or update `key`. Returns (new_root_addr, was_new_key)."""
        new_root, was_new = self._insert(root_addr, key, value)
        return new_root, was_new

    def _insert(self, addr: int, key: str, value: str) -> tuple[int, bool]:
        if addr == NULL:
            new_node = NodeRecord(key=key, value=value, left_addr=NULL, right_addr=NULL)
            return self._storage.write_node(new_node), True

        node = self._storage.read_node(addr)
        if key == node.key:
            # Overwrite: copy this node with the new value, children unchanged.
            new_node = NodeRecord(
                key=key, value=value, left_addr=node.left_addr, right_addr=node.right_addr
            )
            return self._storage.write_node(new_node), False
        elif key < node.key:
            new_left, was_new = self._insert(node.left_addr, key, value)
            new_node = NodeRecord(
                key=node.key, value=node.value, left_addr=new_left, right_addr=node.right_addr
            )
            return self._storage.write_node(new_node), was_new
        else:
            new_right, was_new = self._insert(node.right_addr, key, value)
            new_node = NodeRecord(
                key=node.key, value=node.value, left_addr=node.left_addr, right_addr=new_right
            )
            return self._storage.write_node(new_node), was_new

    def delete(self, root_addr: int, key: str) -> int:
        """Delete `key`. Returns the new root address.

        Raises KeyNotFoundError if the key isn't present, matching the
        semantics of `get`.
        """
        new_root, found = self._delete(root_addr, key)
        if not found:
            raise KeyNotFoundError(key)
        return new_root

    def _delete(self, addr: int, key: str) -> tuple[int, bool]:
        if addr == NULL:
            return NULL, False

        node = self._storage.read_node(addr)
        if key < node.key:
            new_left, found = self._delete(node.left_addr, key)
            if not found:
                return addr, False
            new_node = NodeRecord(
                key=node.key, value=node.value, left_addr=new_left, right_addr=node.right_addr
            )
            return self._storage.write_node(new_node), True
        elif key > node.key:
            new_right, found = self._delete(node.right_addr, key)
            if not found:
                return addr, False
            new_node = NodeRecord(
                key=node.key, value=node.value, left_addr=node.left_addr, right_addr=new_right
            )
            return self._storage.write_node(new_node), True
        else:
            # Found the node to delete.
            if node.left_addr == NULL:
                return node.right_addr, True
            if node.right_addr == NULL:
                return node.left_addr, True
            # Two children: replace with the in-order successor
            # (leftmost node of the right subtree), then delete the
            # successor from the right subtree.
            succ_key, succ_value = self._min_kv(node.right_addr)
            new_right, _ = self._delete(node.right_addr, succ_key)
            new_node = NodeRecord(
                key=succ_key, value=succ_value, left_addr=node.left_addr, right_addr=new_right
            )
            return self._storage.write_node(new_node), True

    def _min_kv(self, addr: int) -> tuple[str, str]:
        node = self._storage.read_node(addr)
        while node.left_addr != NULL:
            node = self._storage.read_node(node.left_addr)
        return node.key, node.value
