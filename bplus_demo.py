#!/usr/bin/env python3
"""Watch the B+ tree index actually split as keys are inserted.

Uses a deliberately tiny `max_keys` (3) so splits happen almost
immediately and the tree structure stays small enough to print. A real
database would use a much larger order (dozens to hundreds of keys per
node) -- see DEFAULT_MAX_KEYS in persistkv/storage/bplus_tree.py.

Run:
    python bplus_demo.py
"""

import os

from persistkv.storage.bplus_tree import BPlusTree
from persistkv.storage.storage import Storage

PATH = "bplus_demo.pkv"
MAX_KEYS = 3


def main():
    if os.path.exists(PATH):
        os.remove(PATH)

    storage = Storage(PATH)
    tree = BPlusTree(storage, max_keys=MAX_KEYS)

    root = storage.root_addr
    count = 0
    keys = [f"{i:02d}" for i in range(1, 16)]

    print(f"Inserting {keys} one at a time, max_keys={MAX_KEYS} per node.\n")
    for key in keys:
        root, was_new = tree.insert(root, key, f"value-{key}")
        if was_new:
            count += 1
        print(f"after insert({key!r}):")
        print(tree.describe(root))
        print()

    storage.commit(root, count)
    storage.close()
    print(f"Committed {count} keys to {PATH}.\n")

    print("Reopening the file fresh and range-scanning via a tree walk:")
    storage = Storage(PATH)
    tree = BPlusTree(storage, max_keys=MAX_KEYS)
    scanned = [k for k, v in tree.in_order(storage.root_addr)]
    print(scanned)
    assert scanned == sorted(keys), "range scan must come back in sorted order"
    print("(matches sorted order -- range scan works)")
    storage.close()


if __name__ == "__main__":
    main()
