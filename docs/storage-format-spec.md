# PersistKV Storage Format Specification

**Status:** matches the implementation as of Phase 1b (B+ tree index).
**Scope:** the on-disk file format only. The network/RESP protocol is
covered separately in `protocol-spec-draft.md`.

This document exists to satisfy the synopsis's Weeks 1–2 deliverable
("storage format & protocol design") as a standalone reference,
written up after the fact from the implementation rather than before
it — the design decisions were made while writing
`persistkv/storage/binary_format.py` and `bplus_format.py`, and this
document is that same design pulled out into one place instead of
scattered across docstrings.

## 1. Design goals

1. **Crash safety.** A process crash or power loss at any point must
   leave the file in a state where reopening it recovers the last
   *fully committed* write — never a half-written, corrupted structure.
2. **Simplicity over space efficiency.** This is a teaching/learning
   implementation. Old, superseded node records are left on disk
   (never overwritten, never reclaimed automatically) rather than
   implementing in-place mutation or garbage collection. The trade-off
   is a file that only grows, in exchange for a much simpler and more
   obviously-correct crash-safety argument. Reclaiming that space via
   a compaction pass is listed as future work.
3. **Pluggable indexing.** The file format separates "how bytes are
   framed and located" (Storage, generic) from "what those bytes mean"
   (the index — BST or B+ tree). This is what let Phase 1b swap the
   index implementation without touching the storage layer.

## 2. Overall file layout

```
byte offset 0                                    SUPERBLOCK_SIZE (4096)
+----------------------------------------------------------------------+
|                          SUPERBLOCK (fixed)                          |
+----------------------------------------------------------------------+
|  record  |  record  |  record  |  record  |  record  |   ...        |
|  (index node, variable length, appended in insertion order)          |
+----------------------------------------------------------------------+
                                                          ^
                                                    end of file =
                                                    next append position
```

Everything after the superblock is a flat, append-only sequence of
variable-length records. There is no separate "index" or "table of
contents" listing where each record is — the only entry point into the
data is the **root address** stored in the superblock; every other
record is reached by following pointers from the root, the same way a
tree in memory is reached by following pointers from its root node.
This means the file's logical structure *is* the tree structure; there
is no additional bookkeeping layer to keep in sync.

Addresses are simply byte offsets into the file (Python `int`,
serialized as an 8-byte unsigned little-endian integer, `struct`
format `Q`). Offset `0` falls inside the superblock and can therefore
never be a valid record address, so `0` doubles safely as a null
pointer sentinel (see `binary_format.NULL`).

## 3. Superblock

Fixed size: `SUPERBLOCK_SIZE = 4096` bytes (padded with zero bytes
past the packed fields — the size is deliberately larger than
currently needed, leaving headroom for future fields such as a WAL
checkpoint pointer or an index-kind tag, without changing the offset
where node data begins).

| Field         | Type              | Meaning                                             |
|---------------|-------------------|------------------------------------------------------|
| `magic`       | `8s` (8 bytes)    | Literal `b"PKVDB001"`. Refuses to open anything else, so a non-PersistKV file (or a version-incompatible one) fails loudly instead of being silently misread. |
| `root_addr`   | `Q` (8 bytes)     | File offset of the current index root node. `0` (NULL) means an empty tree. |
| `entry_count` | `Q` (8 bytes)     | Number of live keys. Informational — supports `len(db)` in O(1) without a tree walk. |

Implemented in `persistkv/storage/binary_format.py` (`Superblock`
class).

The superblock is the **only** structure in the file that is ever
overwritten in place. Every other byte, once written, is never
modified. That single asymmetry is what makes the commit protocol
(Section 6) simple to reason about.

## 4. Index node formats

Two incompatible node formats exist, one per index backend. A file is
committed to whichever backend created it — see Section 7.

### 4.1 BST node format (`binary_format.NodeRecord`)

Written via `Storage.write_node` / read via `Storage.read_node`,
which frame the record themselves (this predates, and is independent
of, the generic record framing in 4.2):

| Field        | Type                        | Meaning                          |
|--------------|-----------------------------|-------------------------------------|
| `key_len`    | `I` (4 bytes)               | Length of the UTF-8 encoded key    |
| `key`        | `key_len` bytes             | The key, UTF-8                      |
| `val_len`    | `I` (4 bytes)               | Length of the UTF-8 encoded value  |
| `val`        | `val_len` bytes             | The value, UTF-8                    |
| `left_addr`  | `Q` (8 bytes)               | Address of left child, or NULL      |
| `right_addr` | `Q` (8 bytes)               | Address of right child, or NULL     |

One record = one tree node = one key-value pair plus two child
pointers. A plain, unbalanced binary search tree.

### 4.2 B+ tree node format (`bplus_format`)

Written via the generic `Storage.write_record` / `read_record` (a
4-byte length prefix followed by the payload below), so the length
prefix is *not* part of the payload shown here — it's added by the
storage layer, not by `bplus_format.py`.

Both leaf and internal payloads start with:

| Field   | Type          | Meaning                                          |
|---------|---------------|----------------------------------------------------|
| `flag`  | `B` (1 byte)  | `1` = leaf, `0` = internal                        |
| `count` | `H` (2 bytes) | Number of keys in this node                       |

**Leaf node** (`flag = 1`) — holds actual key/value data:

| Field                       | Meaning                        |
|------------------------------|--------------------------------|
| `count` × (`key_len:I`, key bytes) | The keys, in sorted order       |
| `count` × (`val_len:I`, val bytes) | The corresponding values         |

**Internal node** (`flag = 0`) — holds routing information only, no
values:

| Field                             | Meaning                                       |
|-------------------------------------|-------------------------------------------------|
| `count` × (`key_len:I`, key bytes)   | Separator keys, sorted                          |
| `count + 1` × (`child_addr:Q`)        | Child addresses (one more child than keys)      |

**Routing rule:** for an internal node with keys `k0 < k1 < ...` and
children `c0, c1, ...`, child `ci` covers keys in the half-open range
`[k(i-1), ki)` — `c0` covers everything below `k0`, and the last child
covers everything `>= ` the last key. In code, given a target `key`,
the child to descend into is `children[bisect_right(keys, key)]`
(Python's `bisect` module).

**Deliberately absent field: leaf-to-leaf sibling pointers.** A first
draft included a `next_leaf` pointer per leaf so range scans could
walk leaf-to-leaf without touching internal nodes — the standard
textbook B+ tree trick. It was removed after testing revealed it was
unsound under copy-on-write: rewriting leaf `L` (which any insert or
delete touching it does — see Section 5) gives `L` a new address, but
any *other* leaf whose `next_leaf` pointed at `L`'s *old* address is
not on the current operation's root-to-leaf copy path, so that pointer
silently goes stale. A test inserting 50 keys in shuffled order
caught this directly (the range scan came back with entries missing).
Range scans instead walk the tree via parent-child pointers
(`BPlusTree.in_order`), which — unlike a same-level sibling pointer —
*are* kept consistent by path copying, because they're exactly the
links path copying is designed to keep correct.

## 5. Copy-on-write / path copying

No record, once written, is ever mutated. An insert or delete that
needs to change node `N` instead:

1. Reads `N`.
2. Constructs a new node (with the key added/removed/updated, or a
   child pointer updated to point at a copy made one level down).
3. Appends that new node as a brand-new record at a brand-new address.
4. Returns the new address to its caller.

This repeats up the path from the changed leaf to the root, so a
single insert/delete touches and rewrites `O(depth)` nodes — every
node *on the path*, nothing else. Every subtree not on that path is
shared, untouched, between the old tree and the new one. The caller
(`Database`) receives the address of a brand new root; the *old* root
and old tree are still fully intact on disk at their old addresses
until the file is eventually compacted (not yet implemented).

This is the same idea used by the DBDB reference implementation cited
in the project synopsis, and by real persistent structures like LMDB's
copy-on-write B+ tree.

## 6. Atomic commit / crash safety

`Storage.commit(new_root_addr, new_entry_count)` does exactly two
things, in this order:

1. `flush()` + `fsync()` the file — this forces every record written
   since the last commit (which by construction, per Section 5, never
   touched anything the *old* tree depended on) to be physically on
   disk, not just sitting in an OS buffer.
2. Only then, overwrite the superblock (`root_addr`, `entry_count`)
   and `flush()` + `fsync()` again.

**Why this ordering is crash-safe:** consider a crash at any point
during this sequence.

- **Before step 1 completes:** the superblock hasn't been touched.
  Reopening the file reads the *old* superblock, finds the *old* root,
  and gets the *old*, fully intact tree. The newly appended (and
  possibly incompletely flushed) records past the old tree are simply
  unreferenced bytes — dead weight, harmless, never reached by any
  traversal starting from the old root.
- **After step 2 completes:** the new superblock is durable, and every
  record it can reach was durable *before* the superblock was written
  (guaranteed by doing step 1 first). Reopening finds the new root and
  a fully valid new tree.
- **There is no state in between** where a reopen can see a root
  pointing at a node that isn't fully written, because the superblock
  update — the only thing that changes what's reachable — is the very
  last thing to happen, and it's a single `fsync`'d write to a fixed,
  small location.

In short: **appending can be interrupted safely (the appended bytes
are simply ignored until referenced); overwriting the superblock
cannot be interrupted usefully (it's a small, single, fsync'd write).**
That asymmetry is the entire crash-safety argument.

## 7. Concurrency model

A single `Storage` instance holds an OS-level exclusive lock
(`portalocker.LOCK_EX`) on the file for its entire lifetime — one
writer at a time, enforced by the operating system, not just an
in-process convention. This matches the synopsis's "single-writer"
requirement.

Multiple-reader support (the other half of "single-writer /
multiple-reader") falls out naturally from the copy-on-write design
described in Section 5, but isn't wired up as a separate read-only
mode yet — that's planned alongside the WAL work (Phase 2), since a
concurrent reader needs a stable snapshot root address to read from
while a writer is mid-transaction, which is naturally where the WAL's
notion of "committed" vs "in-flight" becomes relevant.

## 8. Known limitations (by design, not oversights)

- **No space reclamation.** Superseded records accumulate forever;
  the file only grows. A compaction pass (walk the current tree,
  rewrite only *live* nodes into a fresh file, atomically swap) is
  the natural fix and is future work.
- **B+ tree deletion doesn't rebalance.** Removing a key updates the
  leaf and copies the path to the root, but never borrows from or
  merges with sibling nodes on underflow. Correctness is unaffected
  (every key that should be findable still is), but node fill factor
  can degrade after many deletes. See `bplus_tree.py`'s module
  docstring.
- **A file is tied to the index backend that created it.** The BST and
  B+ tree formats are incompatible, and nothing in the superblock
  currently records which one wrote a given file (a natural follow-up:
  a one-byte "index kind" field, for which the superblock's 4096-byte
  padding already leaves room). Reopen a file with the same `index=`
  (and `order=`, for B+ trees) it was created with.

## 9. Where this is implemented

| Concern                              | File                                    |
|----------------------------------------|--------------------------------------------|
| Superblock format                     | `persistkv/storage/binary_format.py`       |
| BST node format                        | `persistkv/storage/binary_format.py`       |
| B+ tree node format                     | `persistkv/storage/bplus_format.py`        |
| File I/O, append cursor, commit, locking | `persistkv/storage/storage.py`           |
| BST algorithms                          | `persistkv/storage/tree.py`                |
| B+ tree algorithms                        | `persistkv/storage/bplus_tree.py`         |
| Public API tying it together              | `persistkv/storage/database.py`           |


---

# Format version 2 (Phase 2 hardening + WAL)

Files written by this version carry a **v2 superblock**. v1 files are still
readable and are upgraded in place on first open (the first v2 commit goes to
slot B, leaving the v1 bytes in slot A intact until a later commit).

## Superblock region (4096 bytes, data still starts at offset 4096)

Two independent 2048-byte slots: **A at offset 0, B at offset 2048**.

| field | type | notes |
|---|---|---|
| magic | 8s | `PKVDB002` |
| version | H | 2 |
| index_kind | B | 0 unknown (legacy), 1 bst, 2 bplus |
| (pad) | x | |
| order | I | B+ tree `max_keys` (0 for bst) |
| root_addr | Q | 0 = empty tree |
| entry_count | Q | |
| txn_id | Q | +1 on every commit |
| last_lsn | Q | last WAL record folded into this commit |
| salt | Q | random id; copied into the WAL header |
| crc32 | I | over all preceding bytes of the slot |

**Open:** read both slots; a slot is valid iff magic and CRC check out; the
valid slot with the highest `txn_id` wins. **Commit:** fsync appended nodes,
then write the *other* slot with `txn_id+1` and fsync it. A torn superblock
write therefore damages only the new slot; the previous commit stays
readable. If neither slot is valid (and the file is not a v1 file) opening
raises `CorruptDatabaseError`.

`index_kind` and `order` are recorded, so reopening needs no arguments and a
conflicting explicit `index=`/`order=` raises `ValueError`.

## Locking

The writer lock is a **separate file** `<db>.lock` (non-blocking exclusive
lock; a second writer gets `DatabaseLockedError` immediately). The data file
is never locked, so read-only snapshot readers work on Windows too.

## Write-ahead log (`<db>.wal`, optional)

Header: `PKVWAL01` + salt (must equal the superblock salt, else the log is
refused). Records: `body_len(I) crc32(I) body`; body = `lsn(Q)` + one op or a
BATCH (atomic: one CRC). Ops: SET, DEL, BATCH.
`Database.sync()` fsyncs the log (the durability point when WAL is on);
`commit()` is a checkpoint (tree fsync, superblock with `last_lsn`, then the
log is reset). Recovery on open: load the best superblock, replay records with
`lsn > last_lsn`, stop and truncate at the first short/CRC-bad record,
checkpoint. Opening a database that has un-checkpointed WAL records *without*
`wal=True` is refused so writes are never silently dropped.

## Compaction

`Database.compact()` bulk-loads the live keys into `<db>.compact` as a
perfectly packed B+ tree (no copy-on-write garbage), commits it, then swaps it
over the original with `os.replace` while the writer lock is held. Snapshot
readers must reopen afterwards. A crash before the swap leaves the original
untouched (the stray `.compact` is removed by the next compaction).
