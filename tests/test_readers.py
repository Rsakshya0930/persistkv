import threading

from persistkv.storage.database import Database


def test_reader_snapshot_is_stable_until_refresh(tmp_path):
    p = str(tmp_path / "r.db")
    w = Database(p)
    w.set("a", "1"); w.commit()
    r = Database(p, readonly=True)
    w.set("a", "2"); w.set("b", "x"); w.commit()
    assert r.get("a") == "1" and "b" not in r and len(r) == 1     # pinned snapshot
    r.refresh()
    assert r.get("a") == "2" and r.get("b") == "x" and len(r) == 2
    w.set("c", "uncommitted")                                     # not visible to readers
    r.refresh()
    assert "c" not in r
    r.close(); w.close()


def test_concurrent_readers_always_see_a_consistent_snapshot(tmp_path):
    p = str(tmp_path / "r.db")
    w = Database(p, order=4)
    w.mset([("a", "0"), ("b", "0")]); w.commit()
    done, errors = threading.Event(), []

    def reader():
        r = Database(p, readonly=True)
        last = -1
        try:
            while not done.is_set():
                r.refresh()
                a, b = r.get("a"), r.get("b")
                if a != b:                           # torn snapshot => atomicity broken
                    errors.append(("mixed", a, b))
                if int(a) < last:
                    errors.append(("went backwards", a, last))
                last = int(a)
        except Exception as e:                       # any read error is a failure
            errors.append(repr(e))
        finally:
            r.close()

    threads = [threading.Thread(target=reader) for _ in range(3)]
    for t in threads:
        t.start()
    for n in range(1, 201):
        w.mset([("a", str(n)), ("b", str(n)), (f"extra{n}", "x" * (n % 50))])
        w.commit()
    done.set()
    for t in threads:
        t.join(10)
    w.close()
    assert not errors, errors[:3]
