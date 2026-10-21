class FakeDB:
    """Dict-backed stand-in with Database-like semantics (explicit commit)."""

    def __init__(self):
        self.d = {}
        self.durable = {}
        self.commits = 0

    def get(self, k):
        if k not in self.d:
            raise KeyError(k)
        return self.d[k]

    def set(self, k, v):
        self.d[k] = v

    def delete(self, k):
        if k not in self.d:
            raise KeyError(k)
        del self.d[k]

    def keys(self):
        return list(self.d)

    def commit(self):
        self.durable = dict(self.d)
        self.commits += 1

    def close(self):
        pass
