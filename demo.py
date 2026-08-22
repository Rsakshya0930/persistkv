#!/usr/bin/env python3
"""End-to-end demo of the Phase-1 storage engine: proves data survives
a simulated process restart.

Run:
    python demo.py
"""

import os

from persistkv.storage import Database

DB_PATH = "demo.pkv"


def main():
    fresh = not os.path.exists(DB_PATH)
    print(f"Opening {DB_PATH} ({'new file' if fresh else 'existing file'})")

    with Database(DB_PATH) as db:
        print(f"Currently {len(db)} keys stored.")

        print("Writing a few keys...")
        db.mset([
            ("user:1:name", "Sakshya"),
            ("user:1:role", "student"),
            ("project:title", "PersistKV"),
        ])
        db.commit()
        print("Committed (fsynced to disk).")

        print("\nReading back:")
        for key in ["user:1:name", "user:1:role", "project:title"]:
            print(f"  GET {key} -> {db.get(key)!r}")

        print("\nAll keys in sorted order:")
        for key, value in db.items():
            print(f"  {key} = {value}")

    print(
        f"\nClosed. Re-run this script -- it will reopen {DB_PATH} and show "
        "the same data was recovered from disk (that's the durability guarantee)."
    )


if __name__ == "__main__":
    main()
