"""Exceptions shared across index implementations and the storage layer.

Living in their own module lets every index backend raise the exact
same exception type, so callers (Database, tests) don't need to care
which backend is in use underneath.
"""


class KeyNotFoundError(KeyError):
    pass


class CorruptDatabaseError(ValueError):
    """The file is not a PersistKV database, or both superblocks are damaged."""


class DatabaseLockedError(RuntimeError):
    """Another Database/Storage instance already holds the writer lock."""


class ReadOnlyError(RuntimeError):
    """A write was attempted on a read-only (snapshot reader) handle."""
