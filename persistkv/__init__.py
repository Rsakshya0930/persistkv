"""PersistKV: a persistent, crash-safe key-value database with a
Redis-compatible (RESP) network protocol.

Package layout:
    persistkv.storage   -- disk-backed storage engine (append-only file,
                            tree index, atomic commit)
    persistkv.wal        -- write-ahead log / crash recovery
    persistkv.protocol   -- RESP wire protocol (the TCP server is persistkv.server)
"""

__version__ = "0.2.0"
