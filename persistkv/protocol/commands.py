"""Command dispatch and the Store adapter between RESP bytes and Database."""
import time
from fnmatch import fnmatchcase

from .resp import (OK, PONG, EMPTY_ARRAY, array, bulk, error, integer,
                   resp_map)

VERSION = "0.2.0"


class Session:
    """Per-connection state (currently just the negotiated RESP version)."""
    __slots__ = ("proto", "queue", "tx_error")

    def __init__(self):
        self.proto = 2
        self.queue = None      # list of (handler, args) while inside MULTI
        self.tx_error = False


class StoreError(Exception):
    """Value cannot be represented by the underlying Database."""


class Store:
    """Adapter: RESP deals in bytes; Database may want str.

    codec="utf-8" (default) decodes keys/values to str for Database and
    encodes results back; codec=None passes bytes through unchanged.
    Every mutating method leaves committing to the caller (see Commands).
    """

    def __init__(self, db, codec="utf-8"):
        self.db = db
        self.codec = codec
        self._depth = 0        # >0 while a batch (EXEC / MSET / DEL) is running
        self._group = False    # True while the server processes one network read
        self._dirty = False

    def enc(self, b):
        if self.codec is None:
            return b
        try:
            return b.decode(self.codec)
        except UnicodeDecodeError:
            raise StoreError("keys and values must be valid %s" % self.codec)

    def _out(self, v):
        if isinstance(v, (bytes, bytearray)):
            return bytes(v)
        if self.codec is None:
            return bytes(v)
        return str(v).encode(self.codec)

    def get(self, key):
        try:
            return self._out(self.db.get(self.enc(key)))
        except KeyError:  # KeyNotFoundError subclasses KeyError
            return None

    def set(self, key, value):
        self.db.set(self.enc(key), self.enc(value))

    def delete(self, key):
        try:
            self.db.delete(self.enc(key))
            return True
        except KeyError:
            return False

    def keys(self):
        return [self._out(k) for k in self.db.keys()]

    def size(self):
        try:
            return len(self.db)          # Database.__len__ is O(1)
        except TypeError:
            return len(self.keys())

    def exists(self, key):
        try:
            return self.enc(key) in self.db
        except TypeError:
            return self.get(key) is not None

    def _sync(self):
        # Database.sync(): WAL fsync (or commit() when no WAL). Fakes: commit().
        (getattr(self.db, "sync", None) or self.db.commit)()

    def range(self, start, end, limit):
        out = []
        for k, v in self.db.range(None if start is None else self.enc(start),
                                  None if end is None else self.enc(end), limit):
            out += [self._out(k), self._out(v)]
        return out

    def commit(self):
        """Request durability. Deferred inside a batch and inside a group."""
        if self._depth or self._group:
            self._dirty = True
        else:
            self._sync()

    def begin_batch(self):
        self._depth += 1
        if self._depth == 1:
            f = getattr(self.db, "begin_batch", None)
            if f:
                f()

    def end_batch(self):
        self._depth -= 1
        if self._depth == 0:
            f = getattr(self.db, "end_batch", None)
            if f:
                f()
            if self._dirty and not self._group:
                self._dirty = False
                self._sync()

    def begin_group(self):
        """Group commit: defer syncs until end_group() (one fsync per read)."""
        self._group = True

    def end_group(self):
        self._group = False
        if self._dirty and not self._depth:
            self._dirty = False
            self._sync()


def _wrong_args(name):
    return error("ERR wrong number of arguments for '%s' command"
                 % name.decode("latin-1").lower())


class Commands:
    def __init__(self, store, version=VERSION):
        self.store = store
        self.version = version
        self.started = time.time()
        self.clients = 0
        # name -> (arity, handler); arity >0 exact, <0 means at least -arity
        self._table = {
            b"PING": (-1, self._ping), b"ECHO": (2, self._echo),
            b"SET": (-3, self._set), b"GET": (2, self._get),
            b"DEL": (-2, self._del), b"EXISTS": (-2, self._exists),
            b"MGET": (-2, self._mget), b"MSET": (-3, self._mset),
            b"KEYS": (2, self._keys), b"DBSIZE": (1, self._dbsize),
            b"COMMAND": (-1, self._command), b"CLIENT": (-2, self._client),
            b"SELECT": (2, self._select), b"HELLO": (-1, self._hello),
            b"INFO": (-1, self._info), b"QUIT": (1, self._quit),
            b"RANGE": (-3, self._range),
            b"MULTI": (1, self._multi), b"EXEC": (1, self._exec),
            b"DISCARD": (1, self._discard),
        }

    def execute(self, args, session=None):
        """Run one command. Returns (reply_bytes, close_connection)."""
        session = session or Session()
        name = args[0].upper()
        entry = self._table.get(name)
        if entry is None:
            if session.queue is not None:
                session.tx_error = True
            shown = args[0][:64].decode("latin-1")
            return error("ERR unknown command '%s'" % shown), False
        arity, handler = entry
        if (arity > 0 and len(args) != arity) or (arity < 0 and len(args) < -arity):
            if session.queue is not None:
                session.tx_error = True
            return _wrong_args(name), False
        if session.queue is not None and name not in (
                b"MULTI", b"EXEC", b"DISCARD", b"QUIT"):
            session.queue.append((handler, args))
            return b"+QUEUED\r\n", False
        try:
            return handler(args, session), name == b"QUIT"
        except StoreError as e:
            return error("ERR %s" % e), False

    # --- handlers -------------------------------------------------------
    def _ping(self, a, s):
        if len(a) == 1:
            return PONG
        return bulk(a[1]) if len(a) == 2 else _wrong_args(a[0])

    def _echo(self, a, s):
        return bulk(a[1])

    def _set(self, a, s):
        if len(a) != 3:
            return error("ERR syntax error")
        self.store.set(a[1], a[2])
        self.store.commit()
        return OK

    def _get(self, a, s):
        return bulk(self.store.get(a[1]), s.proto)

    def _del(self, a, s):
        self.store.begin_batch()
        try:
            n = sum(1 for k in a[1:] if self.store.delete(k))
            if n:
                self.store.commit()
        finally:
            self.store.end_batch()
        return integer(n)

    def _exists(self, a, s):
        return integer(sum(1 for k in a[1:] if self.store.exists(k)))

    def _mget(self, a, s):
        return array([bulk(self.store.get(k), s.proto) for k in a[1:]])

    def _mset(self, a, s):
        if (len(a) - 1) % 2:
            return _wrong_args(a[0])
        pairs = a[1:]
        for item in pairs:       # validate everything before mutating
            self.store.enc(item)
        self.store.begin_batch()  # one WAL record / one commit => atomic
        try:
            for i in range(0, len(pairs), 2):
                self.store.set(pairs[i], pairs[i + 1])
            self.store.commit()
        finally:
            self.store.end_batch()
        return OK

    def _keys(self, a, s):
        pat = a[1].decode("latin-1")
        hits = sorted(k for k in self.store.keys()
                      if fnmatchcase(k.decode("latin-1"), pat))
        return array([bulk(k) for k in hits])

    def _dbsize(self, a, s):
        return integer(self.store.size())

    def _range(self, a, s):
        """RANGE start end [LIMIT n]  ('-' / '+' = unbounded). Flat k,v array."""
        limit = None
        if len(a) == 5 and a[3].upper() == b"LIMIT":
            try:
                limit = int(a[4])
            except ValueError:
                return error("ERR value is not an integer or out of range")
            if limit < 0:
                return error("ERR LIMIT must be >= 0")
        elif len(a) != 3:
            return error("ERR syntax error")
        start = None if a[1] == b"-" else a[1]
        end = None if a[2] == b"+" else a[2]
        return array([bulk(x) for x in self.store.range(start, end, limit)])

    def _command(self, a, s):
        return EMPTY_ARRAY

    def _client(self, a, s):
        sub = a[1].upper()
        if sub in (b"SETNAME", b"SETINFO"):
            return OK
        if sub == b"ID":
            return integer(1)
        return error("ERR unknown subcommand '%s'" % a[1][:32].decode("latin-1"))

    def _select(self, a, s):
        return OK if a[1] == b"0" else error("ERR DB index is out of range")

    def _hello(self, a, s):
        proto = s.proto
        if len(a) > 1:
            if a[1] not in (b"2", b"3"):
                return error("NOPROTO sorry, this protocol version is not supported")
            proto = int(a[1])
        if any(x.upper() == b"AUTH" for x in a[2:]):
            return error("ERR AUTH is not supported")
        s.proto = proto
        flat = [bulk(b"server"), bulk(b"persistkv"),
                bulk(b"version"), bulk(self.version.encode()),
                bulk(b"proto"), integer(proto),
                bulk(b"id"), integer(1),
                bulk(b"mode"), bulk(b"standalone"),
                bulk(b"role"), bulk(b"master"),
                bulk(b"modules"), EMPTY_ARRAY]
        return resp_map(flat) if proto == 3 else array(flat)

    def _info(self, a, s):
        text = ("# Server\r\npersistkv_version:%s\r\nuptime_in_seconds:%d\r\n"
                "# Clients\r\nconnected_clients:%d\r\n"
                "# Keyspace\r\nkeys:%d\r\n"
                % (self.version, int(time.time() - self.started),
                   self.clients, self.store.size()))
        return bulk(text.encode())

    def _quit(self, a, s):
        return OK

    def _multi(self, a, s):
        if s.queue is not None:
            return error("ERR MULTI calls can not be nested")
        s.queue, s.tx_error = [], False
        return OK

    def _discard(self, a, s):
        if s.queue is None:
            return error("ERR DISCARD without MULTI")
        s.queue, s.tx_error = None, False
        return OK

    def _exec(self, a, s):
        """Run queued commands; all writes share ONE commit (atomic batch)."""
        if s.queue is None:
            return error("ERR EXEC without MULTI")
        queue, bad = s.queue, s.tx_error
        s.queue, s.tx_error = None, False
        if bad:
            return error("EXECABORT Transaction discarded because of previous errors.")
        replies = []
        self.store.begin_batch()
        try:
            for handler, args in queue:
                try:
                    replies.append(handler(args, s))
                except StoreError as e:
                    replies.append(error("ERR %s" % e))
        finally:
            self.store.end_batch()
        return array(replies)
