# Implementation notes (answers to the open questions in the handoff)

| Question | Answer | Where |
|---|---|---|
| Value types | `str` keys/values, UTF-8 on disk; RESP bytes are decoded at the protocol boundary (invalid UTF-8 -> `-ERR`) | `storage/database.py`, `protocol/commands.py` (`Store`) |
| Does `set()` make data visible before `commit()`? | Yes, to the same instance (in-memory root); durable only after `commit()`/`sync()` | `Database.set` |
| `keys()` order | Sorted (in-order tree walk) | `Database.keys` |
| `close()` commits? | Yes by default (`close(commit=False)` to skip) | `Database.close` |
| Where is the lock taken? | `<db>.lock`, non-blocking, in `Storage.__init__` (writers only) | `storage/storage.py` |
| Superblock location | Offset 0 (slot A) and 2048 (slot B), CRC-protected | `binary_format.py` |
| Open-time validation | Magic + CRC of each slot; `CorruptDatabaseError` if none valid | `Storage._load_superblock` |
| DEL of a missing key | `Database.delete` raises `KeyNotFoundError`; the RESP handler returns `:0` | `Store.delete` |
| Malformed RESP | `-ERR Protocol error: ...` then close (as real Redis) | `server.py` |
| Commit policy of the server | Every write command is durable before its reply; one sync per network read (group commit); WAL fsync (default) or tree commit (`--no-wal`) | `Store`, `server.py` |
| Delete rebalancing | Not implemented (correct but fill factor degrades); `compact()` restores a packed tree | `bplus_tree.py` |
