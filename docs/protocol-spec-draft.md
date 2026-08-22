# PersistKV Network Protocol — Design Draft

**Status: DRAFT / not yet implemented.** This is the design produced
during the Weeks 1–2 planning stage of the synopsis's timeline, before
any of Phase 3 (RESP handler + TCP server) has been built. Nothing in
this document should be read as "how it works" — it's "how it's
planned to work," and is expected to be revised once implementation
starts and reality pushes back on a few of these decisions (it always
does). When Phase 3 is actually built, this file should be updated to
match what was built, with any deviations from the plan noted and
explained — that delta is itself worth including in the final report.

## 1. Goal

Any existing Redis client — `redis-cli`, `redis-py`, `ioredis`,
whatever — should be able to connect to a PersistKV server and issue
`GET`/`SET`/`DEL`/etc. without knowing it isn't talking to real Redis.
That requires implementing enough of RESP (**RE**dis **S**erialization
**P**rotocol) to be wire-compatible, not reimplementing Redis itself.

## 2. RESP wire format (what we're adopting, not inventing)

RESP is a simple, human-readable-ish, type-prefixed text protocol.
Each message starts with a one-byte type marker:

| Marker | Type          | Example wire bytes              |
|--------|---------------|-----------------------------------|
| `+`    | Simple String | `+OK\r\n`                          |
| `-`    | Error         | `-ERR unknown command\r\n`          |
| `:`    | Integer       | `:1000\r\n`                          |
| `$`    | Bulk String   | `$5\r\nhello\r\n` (length-prefixed, binary-safe, `$-1\r\n` for null) |
| `*`    | Array         | `*2\r\n$3\r\nGET\r\n$3\r\nfoo\r\n` (a client command is always sent as an array of bulk strings) |

Every line is terminated `\r\n`. Full reference:
Redis Serialization Protocol specification, redis.io/docs (already
cited in the project synopsis's literature review).

**Client → server:** always a RESP array of bulk strings — e.g. `SET
foo bar` is sent as `*3\r\n$3\r\nSET\r\n$3\r\nfoo\r\n$3\r\nbar\r\n`.

**Server → client:** whichever type fits the reply — simple string
`+OK` for a successful `SET`, bulk string for a `GET` value, integer
for `DEL`'s count of keys removed, array for `MGET`, error for a bad
command or wrong number of arguments.

## 3. Planned command set → storage engine mapping

| RESP command       | Arguments           | Maps to (`persistkv.storage.Database`)          | Reply type                     |
|---------------------|----------------------|----------------------------------------------------|-----------------------------------|
| `GET key`            | 1 key                 | `db.get(key)`                                        | Bulk string, or `$-1\r\n` if missing |
| `SET key value`       | key + value             | `db.set(key, value)`                                   | Simple string `+OK`                |
| `DEL key`              | 1 key                    | `db.delete(key)`                                         | Integer (`1` if it existed, `0` if not — note: current `Database.delete` raises `KeyNotFoundError` instead of returning a count; the handler will need to catch that and translate, or `Database.delete` gains a `strict=False` mode) |
| `MGET key [key ...]`    | 1+ keys                    | `db.mget(keys)`                                            | Array of bulk strings / nulls        |
| `MSET key value [key value ...]` | pairs                          | `db.mset(pairs)`                                              | Simple string `+OK`                    |
| `EXISTS key`              | 1 key                          | `key in db`                                                     | Integer `0`/`1`                          |
| `KEYS pattern` *(stretch)*  | glob pattern                     | filter over `db.keys()`                                          | Array of bulk strings                     |
| `RANGE start end` *(stretch, PersistKV-specific, not real Redis)* | 2 keys | walk `db.items()` bounded by `[start, end)` | Array of key/value pairs |
| `COMMAND`, `PING`, `HELLO` | — | protocol-negotiation no-ops needed for `redis-cli`/`redis-py` to consider the server usable | varies |

`SET`/`DEL`/etc. that mutate the database will need to decide, per
command, whether to call `db.commit()` immediately (safer, matches
Redis's default `AOF`-off-but-in-memory-safe-until-crash behavior
loosely) or batch commits (faster, needs the WAL from Phase 2 to make
that safe). **This decision is deferred to when the WAL exists** —
right now every `Database.set()` is uncommitted until an explicit
`commit()`, which is fine for a library but not yet for a server that
needs to decide this policy on the client's behalf.

## 4. Planned server architecture

```
                     TCP socket (asyncio)
                            |
                 +----------+-----------+
                 |   connection handler  |   (one asyncio Task per client)
                 |   (read loop)          |
                 +----------+-----------+
                            |
                   RESP parser (bytes -> [str, str, ...])
                            |
                   command dispatcher (name -> handler function)
                            |
                   command handler (validates arg count/types)
                            |
                   persistkv.storage.Database (already built)
                            |
                   RESP encoder (Python value -> bytes) -> write back to socket
```

- **`asyncio.start_server`**, one coroutine per connection — chosen
  (per the synopsis) over a thread-per-connection model because the
  storage engine is single-writer anyway (Section 7 of the storage
  spec), so there's no benefit to OS-level threads for the write path;
  `asyncio` gives cheap concurrency for many *idle-most-of-the-time*
  client connections, which matches how Redis itself is architected
  (single-threaded event loop).
- **The RESP parser needs to handle partial reads** — a command can
  arrive split across multiple TCP packets. This is the fiddliest part
  of Phase 3 and is where most implementation time will likely go;
  `asyncio.StreamReader.readexactly()`/`readline()` should cover most
  of it since RESP is length-prefixed.
- **One `Database` instance shared across all connections**, guarded
  by an `asyncio.Lock` for writes (matches the file-level exclusive
  lock `Storage` already holds — the in-process lock avoids every
  command re-acquiring the OS lock).

## 5. Open questions to resolve when Phase 3 actually starts

- Does every `SET`/`DEL` auto-commit, or does PersistKV need an
  explicit `MULTI`/`EXEC` or `COMMIT` command? (Real Redis has no
  concept of "uncommitted" at all, since it's in-memory-first with
  optional AOF/RDB persistence — PersistKV's durability model is
  different by construction, so this is a genuine design decision, not
  just "copy what Redis does.")
- How does `DEL` on a missing key avoid raising `KeyNotFoundError` up
  through the handler and closing the connection? (`Database.delete`
  currently raises — the RESP handler layer needs to catch this,
  or `Database` gains a non-raising variant.)
- What happens on `RESP` protocol errors (malformed input)? Real Redis
  closes the connection; that's the simplest correct choice here too.

## 6. Why this is a draft and not a spec

Nothing above has been tested against a real client yet. Once Phase 3
starts, the first concrete step should be: get `redis-cli PING` to
return `PONG` from a PersistKV server, then `SET`/`GET` a single key,
before building out the rest of the command table. That's the same
"prove the smallest possible thing end-to-end first" approach that
made Phase 1's `demo.py` and Phase 1b's `bplus_demo.py` useful — a
real client talking to a real server is a much stronger correctness
signal than any number of handler unit tests written against a mocked
socket.
