"""PersistKV: a persistent, crash-safe key-value database with a
Redis-compatible (RESP) network protocol.

Package layout:
    persistkv.storage   -- disk-backed storage engine (append-only file,
                            tree index, atomic commit)
    persistkv.wal        -- write-ahead log / crash recovery (Phase 2)
    persistkv.protocol   -- RESP wire protocol + TCP server (Phase 3)
"""

__version__ = "0.1.0"
