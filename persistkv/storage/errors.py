"""Exceptions shared across index implementations (BST, B+ tree, ...).

Living in their own module lets every index backend raise the exact
same exception type, so callers (Database, tests) don't need to care
which backend is in use underneath.
"""


class KeyNotFoundError(KeyError):
    pass
