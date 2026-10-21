"""A persistent, copy-on-write B+ tree index -- the Phase 1b upgrade
over the plain BST prototype in tree.py.

Why a B+ tree over a BST:
  * Branching factor: each node holds up to `max_keys` keys instead of
    1, so the tree is much shallower for the same number of entries
    (height ~ log(n) / log(max_keys) instead of ~ log2(n) for a
    balanced BST, and a plain unbalanced BST can degrade to O(n)).
  * All data lives in the leaves; internal nodes only hold routing
    keys. That keeps internal nodes small (more fan-out per disk
    block) which is the whole reason B+ trees, not plain B-trees, are
    the standard choice for on-disk indexes (SQLite, InnoDB, etc.).

Note on range scans: textbook B+ trees also link leaves together
(`next_leaf` pointers) so a range scan can walk leaf-to-leaf without
touching internal nodes. An earlier version of this module did that
and it was wrong under copy-on-write: rewriting one leaf leaves every
*other* leaf's next_leaf pointer stale, because those pointers aren't
on the current insert's root-to-leaf copy path. The test suite caught
this (shuffled-order inserts corrupted the scan). in_order() below
instead walks the tree structure itself, which path-copying does keep
internally consistent -- see bplus_format.py's docstring for the full
story.

Persistence strategy: identical "path copying" idea as the BST in
tree.py -- see that module's docstring for the full crash-safety
rationale. Every node record is immutable once written; an insert or
delete copies every node from the changed leaf up to the root and
returns the address of a brand-new root, leaving the old tree (and any
now-orphaned nodes) untouched on disk.

Known simplification (documented, not a bug): deletion removes the key
from its leaf and copies the path back up to the root, but does NOT
rebalance underflowed nodes (borrowing from a sibling or merging).
Correctness is unaffected -- every key that should be findable still
is, since internal routing keys are never removed -- but after many
deletes the tree can end up with sparser-than-optimal nodes. A
compaction pass to reclaim orphaned nodes and rebalance is left as
future work, same as real log-structured stores (LevelDB/RocksDB)
defer reclamation to a background compaction rather than doing it
inline on every write.
"""

from __future__ import annotations

import bisect
from typing import Iterator, List, Optional, Tuple

from .binary_format import NULL
from .bplus_format import BPlusNode, pack_internal, pack_leaf, unpack
from .errors import KeyNotFoundError
from .storage import Storage

__all__ = ["BPlusTree", "KeyNotFoundError", "DEFAULT_MAX_KEYS"]

# Max keys per node before it splits. 32 (fan-out ~33) is a reasonable
# stand-in for a real block-sized fan-out (production B+ trees size
# this so one node fits one disk page, typically fan-outs in the
# hundreds). Tests use a much smaller value to force splits after only
# a handful of inserts, which is what makes the splitting logic easy
# to see and verify.
DEFAULT_MAX_KEYS = 32

# A split, when one happens, is reported up as (separator_key, new_right_sibling_addr).
_Split = Optional[Tuple[str, int]]


class BPlusTree:
    """Persistent copy-on-write B+ tree index over a Storage instance."""

    def __init__(self, storage: Storage, max_keys: int = DEFAULT_MAX_KEYS):
        if max_keys < 2:
            raise ValueError("max_keys must be >= 2 for splitting to make sense")
        self._storage = storage
        self._max_keys = max_keys

    # -- node I/O helpers -------------------------------------------------

    def _read(self, addr: int) -> BPlusNode:
        return unpack(self._storage.read_record(addr))

    def _write_leaf(self, keys: List[str], values: List[str]) -> int:
        return self._storage.write_record(pack_leaf(keys, values))

    def _write_internal(self, keys: List[str], children: List[int]) -> int:
        return self._storage.write_record(pack_internal(keys, children))

    # -- reads --------------------------------------------------------------

    def get(self, root_addr: int, key: str) -> str:
        if root_addr == NULL:
            raise KeyNotFoundError(key)
        node = self._read(root_addr)
        while not node.is_leaf:
            i = bisect.bisect_right(node.keys, key)
            node = self._read(node.children[i])
        i = bisect.bisect_left(node.keys, key)
        if i < len(node.keys) and node.keys[i] == key:
            return node.values[i]
        raise KeyNotFoundError(key)

    def contains(self, root_addr: int, key: str) -> bool:
        try:
            self.get(root_addr, key)
            return True
        except KeyNotFoundError:
            return False

    def in_order(self, root_addr: int) -> Iterator[Tuple[str, str]]:
        """Yield (key, value) pairs in sorted order via an iterative
        depth-first walk of the tree structure (root -> internal nodes
        in key order -> leaves). O(n) total work; O(depth) auxiliary
        stack space. See the module docstring for why this walks the
        tree instead of a leaf-linked list."""
        if root_addr == NULL:
            return
        stack = [root_addr]
        while stack:
            addr = stack.pop()
            node = self._read(addr)
            if node.is_leaf:
                yield from zip(node.keys, node.values)
            else:
                # Push children in reverse so the leftmost is popped
                # (and therefore visited) first.
                stack.extend(reversed(node.children))

    # -- insert (copy-on-write; may split; returns new root) -----------------

    def insert(self, root_addr: int, key: str, value: str) -> Tuple[int, bool]:
        if root_addr == NULL:
            new_root = self._write_leaf([key], [value])
            return new_root, True

        new_addr, split, was_new = self._insert(root_addr, key, value)
        if split is None:
            return new_addr, was_new

        # The root itself split: grow the tree by one level with a
        # brand-new internal root pointing at both halves.
        split_key, right_addr = split
        new_root = self._write_internal([split_key], [new_addr, right_addr])
        return new_root, was_new

    def _insert(self, addr: int, key: str, value: str) -> Tuple[int, _Split, bool]:
        node = self._read(addr)

        if node.is_leaf:
            i = bisect.bisect_left(node.keys, key)
            was_new = not (i < len(node.keys) and node.keys[i] == key)
            keys = list(node.keys)
            values = list(node.values)
            if was_new:
                keys.insert(i, key)
                values.insert(i, value)
            else:
                values[i] = value

            if len(keys) <= self._max_keys:
                new_addr = self._write_leaf(keys, values)
                return new_addr, None, was_new

            # Overflow: split the leaf in half.
            mid = len(keys) // 2
            left_addr = self._write_leaf(keys[:mid], values[:mid])
            right_addr = self._write_leaf(keys[mid:], values[mid:])
            split_key = keys[mid]
            return left_addr, (split_key, right_addr), was_new

        # Internal node: descend, then possibly absorb a split from below.
        i = bisect.bisect_right(node.keys, key)
        child_addr, child_split, was_new = self._insert(node.children[i], key, value)

        children = list(node.children)
        children[i] = child_addr
        keys = list(node.keys)

        if child_split is None:
            new_addr = self._write_internal(keys, children)
            return new_addr, None, was_new

        split_key, sibling_addr = child_split
        keys.insert(i, split_key)
        children.insert(i + 1, sibling_addr)

        if len(keys) <= self._max_keys:
            new_addr = self._write_internal(keys, children)
            return new_addr, None, was_new

        # This internal node overflowed too -- split it and promote its
        # middle key up to the caller (which may itself be root, or may
        # overflow again, propagating all the way up if needed).
        mid = len(keys) // 2
        promote_key = keys[mid]
        left_addr = self._write_internal(keys[:mid], children[:mid + 1])
        right_addr = self._write_internal(keys[mid + 1:], children[mid + 1:])
        return left_addr, (promote_key, right_addr), was_new

    # -- delete ---------------------------------------------------------------

    def delete(self, root_addr: int, key: str) -> int:
        new_root, found = self._delete(root_addr, key)
        if not found:
            raise KeyNotFoundError(key)
        return new_root

    def _delete(self, addr: int, key: str) -> Tuple[int, bool]:
        if addr == NULL:
            return NULL, False

        node = self._read(addr)
        if node.is_leaf:
            i = bisect.bisect_left(node.keys, key)
            if i < len(node.keys) and node.keys[i] == key:
                keys = list(node.keys)
                values = list(node.values)
                del keys[i]
                del values[i]
                new_addr = self._write_leaf(keys, values)
                return new_addr, True
            return addr, False

        i = bisect.bisect_right(node.keys, key)
        child_addr, found = self._delete(node.children[i], key)
        if not found:
            return addr, False

        children = list(node.children)
        children[i] = child_addr
        new_addr = self._write_internal(node.keys, children)
        return new_addr, True

    # -- debugging / visualization --------------------------------------------

    def describe(self, root_addr: int) -> str:
        """Render the tree level by level as ASCII -- internal nodes as
        (separator | keys), leaves as [stored keys]. Handy for actually
        *seeing* a split happen instead of just trusting the tests."""
        if root_addr == NULL:
            return "(empty tree)"

        lines = []
        level = [root_addr]
        depth = 0
        while level:
            rendered = []
            next_level: List[int] = []
            for addr in level:
                node = self._read(addr)
                if node.is_leaf:
                    rendered.append("[" + ", ".join(node.keys) + "]")
                else:
                    rendered.append("(" + " | ".join(node.keys) + ")")
                    next_level.extend(node.children)
            kind = "leaves" if all(self._read(a).is_leaf for a in level) else "internal"
            lines.append(f"  depth {depth} ({kind}): " + "   ".join(rendered))
            level = next_level
            depth += 1
        return "\n".join(lines)



def _even_sizes(n: int, max_size: int):
    """Split n items into the fewest groups of <= max_size, as evenly as possible."""
    groups = -(-n // max_size)
    base, extra = divmod(n, groups)
    return [base + (1 if i < extra else 0) for i in range(groups)]


def bulk_load(storage: Storage, items, n: int, max_keys: int) -> int:
    """Write a perfectly packed B+ tree for `n` sorted (key, value) pairs
    straight into `storage` (no copy-on-write garbage); returns the root addr.
    Streams the leaves; memory is O(n / max_keys)."""
    from .bplus_format import pack_internal, pack_leaf
    if n == 0:
        return NULL
    it = iter(items)
    level = []                                  # [(min_key, addr)]
    for size in _even_sizes(n, max_keys):
        chunk = [next(it) for _ in range(size)]
        keys = [k for k, _ in chunk]
        level.append((keys[0], storage.write_record(pack_leaf(keys, [v for _, v in chunk]))))
    while len(level) > 1:
        nxt, i = [], 0
        for size in _even_sizes(len(level), max_keys + 1):
            group = level[i:i + size]
            i += size
            addr = storage.write_record(
                pack_internal([k for k, _ in group[1:]], [a for _, a in group]))
            nxt.append((group[0][0], addr))
        level = nxt
    return level[0][1]
