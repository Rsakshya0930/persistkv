"""On-disk (de)serialization for B+ tree nodes.

Unlike the BST's NodeRecord (binary_format.py), these payloads are
written through Storage.write_record/read_record (storage.py), which
handles the outer length-prefix framing generically. This module only
needs to pack/unpack the payload bytes themselves.

Two node shapes share one on-disk format, distinguished by a leading
flag byte:

Leaf node (flag = 1):
    flag        : B     = 1
    count       : H     number of keys (== number of values) in this leaf
    [key_len:I, key bytes]   x count
    [val_len:I, val bytes]   x count

Note: earlier drafts of this format included a `next_leaf` pointer so
range scans could walk leaf-to-leaf without touching internal nodes --
the classic real-world B+ tree trick. It was removed: under copy-on-
write, when leaf L is rewritten (any insert/delete touching it
produces a new address for L), every *other* leaf whose next_leaf
pointed at L's old address goes stale, and fixing that means also
rewriting every node to L's left -- which is not on the current
operation's root-to-leaf copy path, so it silently doesn't happen.
bplus_tree.py's test suite caught this exact bug (shuffled-order
inserts corrupted the sibling chain). Range scans instead walk the
tree structure itself (see BPlusTree.in_order), which -- unlike a side
pointer -- is always internally consistent for any given root, because
it's built entirely from parent/child links that path-copying does
keep consistent.

Internal node (flag = 0):
    flag        : B     = 0
    count       : H     number of separator keys (there are count+1
                          children)
    [key_len:I, key bytes]      x count
    [child_addr:Q]                x count + 1

Routing convention for an internal node with keys k0 < k1 < ... and
children c0, c1, ...: child ci covers the key range [k(i-1), ki) --
c0 covers everything below k0, and the last child covers everything
>= the last key. A search/insert for `key` therefore always descends
into children[bisect_right(keys, key)].
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import List

from .binary_format import NULL

_FLAG = struct.Struct("<B")
_COUNT = struct.Struct("<H")
_ADDR = struct.Struct("<Q")
_LEN = struct.Struct("<I")

LEAF_FLAG = 1
INTERNAL_FLAG = 0


@dataclass(frozen=True)
class BPlusNode:
    is_leaf: bool
    keys: List[str] = field(default_factory=list)
    values: List[str] = field(default_factory=list)     # leaf only
    children: List[int] = field(default_factory=list)   # internal only


def pack_leaf(keys: List[str], values: List[str]) -> bytes:
    assert len(keys) == len(values)
    parts = [_FLAG.pack(LEAF_FLAG), _COUNT.pack(len(keys))]
    for k in keys:
        kb = k.encode("utf-8")
        parts.append(_LEN.pack(len(kb)))
        parts.append(kb)
    for v in values:
        vb = v.encode("utf-8")
        parts.append(_LEN.pack(len(vb)))
        parts.append(vb)
    return b"".join(parts)


def pack_internal(keys: List[str], children: List[int]) -> bytes:
    assert len(children) == len(keys) + 1
    parts = [_FLAG.pack(INTERNAL_FLAG), _COUNT.pack(len(keys))]
    for k in keys:
        kb = k.encode("utf-8")
        parts.append(_LEN.pack(len(kb)))
        parts.append(kb)
    for addr in children:
        parts.append(_ADDR.pack(addr))
    return b"".join(parts)


def unpack(payload: bytes) -> BPlusNode:
    pos = 0
    (flag,) = _FLAG.unpack_from(payload, pos)
    pos += _FLAG.size
    (count,) = _COUNT.unpack_from(payload, pos)
    pos += _COUNT.size

    if flag == LEAF_FLAG:
        keys = []
        for _ in range(count):
            (klen,) = _LEN.unpack_from(payload, pos)
            pos += _LEN.size
            keys.append(payload[pos:pos + klen].decode("utf-8"))
            pos += klen

        values = []
        for _ in range(count):
            (vlen,) = _LEN.unpack_from(payload, pos)
            pos += _LEN.size
            values.append(payload[pos:pos + vlen].decode("utf-8"))
            pos += vlen

        return BPlusNode(is_leaf=True, keys=keys, values=values)

    keys = []
    for _ in range(count):
        (klen,) = _LEN.unpack_from(payload, pos)
        pos += _LEN.size
        keys.append(payload[pos:pos + klen].decode("utf-8"))
        pos += klen

    children = []
    for _ in range(count + 1):
        (addr,) = _ADDR.unpack_from(payload, pos)
        pos += _ADDR.size
        children.append(addr)

    return BPlusNode(is_leaf=False, keys=keys, children=children)
