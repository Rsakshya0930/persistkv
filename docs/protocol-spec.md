# PersistKV network protocol (implemented)

This replaces `protocol-spec-draft.md`. It describes what the server in
`persistkv/server.py` actually does. Wire format: **RESP2**, plus the minimum
of **RESP3** that modern clients negotiate with `HELLO 3`.

## Framing and parsing
Commands are arrays of bulk strings (`*N\r\n$len\r\n...`). Bulk strings are
binary safe. Inline commands (`PING\r\n`, as typed into `nc`/telnet) are accepted.
The parser (`protocol/resp.py`) is incremental: it copes with partial reads,
many pipelined commands in one packet, and any byte split.

Limits: bulk string 64 MB, array length 1,000,000, inline line 64 KB, buffered
unparsed bytes 65 MB. Violations, bad prefixes, bad lengths and missing CRLF
produce `-ERR Protocol error: <reason>` and the connection is closed (as Redis does).
Command names are case-insensitive. Keys and values are UTF-8 text (the storage
engine stores `str`); invalid UTF-8 is rejected with `-ERR`.

## Commands
| Command | Reply |
|---|---|
| `PING [msg]` | `+PONG` or bulk `msg` |
| `ECHO msg` | bulk |
| `SET key value` | `+OK` (options such as `EX`/`NX` -> `-ERR syntax error`) |
| `GET key` | bulk, or null if missing |
| `DEL key [key ...]` | integer count deleted (missing keys count 0); one atomic batch |
| `EXISTS key [key ...]` | integer count present |
| `MGET key [key ...]` | array of bulk/null |
| `MSET k v [k v ...]` | `+OK`; odd argument count -> wrong-arity error; atomic |
| `KEYS pattern` | sorted array; glob via `fnmatch` (O(n)) |
| `DBSIZE` | integer |
| `RANGE start end [LIMIT n]` | flat array `k1 v1 k2 v2 ...` sorted, inclusive; `-` and `+` mean unbounded. PersistKV-specific |
| `MULTI` / `EXEC` / `DISCARD` | transactions (below) |
| `COMMAND`, `COMMAND DOCS` | empty array |
| `CLIENT SETNAME/SETINFO/ID` | `+OK` / `:1` |
| `SELECT 0` | `+OK` (any other index -> `-ERR DB index is out of range`) |
| `HELLO [2\|3]` | server info (array for 2, map for 3); other versions -> `-NOPROTO`; `AUTH` -> `-ERR` |
| `INFO` | text: version, uptime, clients, key count |
| `QUIT` | `+OK`, then the connection closes |

Wrong arity: `-ERR wrong number of arguments for '<cmd>' command`. Unknown
command: `-ERR unknown command '<name>'`.

## RESP3 (minimal)
After `HELLO 3` on a connection: a missing value is `_\r\n` instead of `$-1\r\n`,
and `HELLO` replies with a map. All other replies are identical in RESP2 and RESP3.
This state is per connection.

## Durability and transactions
* Every write command is durable before its reply is sent: with the WAL (default)
  the log is fsynced; with `--no-wal` the tree is committed.
* **Group commit:** all commands parsed from one network read share a single
  sync; replies are written only after it completes.
* `MULTI` queues commands (`+QUEUED`); `EXEC` runs them as one batch with one
  sync (one atomic WAL record). A queued command with an unknown name or wrong
  arity poisons the transaction (`-EXECABORT`). As in Redis there is **no
  rollback** if a queued command fails at execution time.

## Changes from the original draft
* RESP3 handshake support added (current `redis-py` sends `HELLO 3`).
* `MULTI/EXEC/DISCARD`, `RANGE`, `INFO`, `CLIENT`, `SELECT`, `HELLO` added.
* Open questions resolved: auto-commit per write (durable before reply, with
  group commit); `DEL` of a missing key returns `0` (handled in the command layer,
  `Database.delete` still raises); protocol errors reply then close.
* Default port is 6380 so it can coexist with a local Redis.
