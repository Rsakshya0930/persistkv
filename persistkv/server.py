"""Asyncio RESP server for PersistKV.

Run:  python -m persistkv.server --db data.db --port 6380
"""
import argparse
import asyncio
import logging

from .protocol.commands import Commands, Session, Store
from .protocol.resp import Parser, ProtocolError, error

log = logging.getLogger("persistkv.server")


def _run(commands, cmd, session):
    try:
        return commands.execute(cmd, session)
    except Exception:  # never let one bad command kill the connection/server
        log.exception("internal error executing %r", cmd[:1])
        return error("ERR internal error"), False


async def handle_client(reader, writer, commands):
    parser = Parser()
    session = Session()
    commands.clients += 1
    peer = writer.get_extra_info("peername")
    log.debug("client connected %s", peer)
    try:
        while True:
            data = await reader.read(65536)
            if not data:
                break
            out, close = [], False
            commands.store.begin_group()      # group commit: one sync per read
            try:
                parser.feed(data)
                while True:
                    cmd = parser.next_command()
                    if cmd is None:
                        break
                    reply, close = _run(commands, cmd, session)
                    out.append(reply)
                    if close:
                        break
            except ProtocolError as e:
                out.append(error("ERR Protocol error: %s" % e))
                close = True
            try:
                commands.store.end_group()    # replies are sent only after this
            except Exception:
                log.exception("durability sync failed")
                out = [error("ERR durability failure, closing connection")]
                close = True
            if out:
                writer.write(b"".join(out))
                await writer.drain()
            if close:
                break
    except (ConnectionError, asyncio.IncompleteReadError):
        pass
    finally:
        commands.clients -= 1
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
        log.debug("client disconnected %s", peer)


async def start_server(commands, host="127.0.0.1", port=6380):
    return await asyncio.start_server(
        lambda r, w: handle_client(r, w, commands), host, port)


async def _serve(commands, host, port):
    server = await start_server(commands, host, port)
    log.info("PersistKV listening on %s:%d", host, port)
    async with server:
        await server.serve_forever()


def main(argv=None):
    ap = argparse.ArgumentParser(prog="persistkv.server")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=6380)
    ap.add_argument("--db", required=True, help="path to the database file")
    ap.add_argument("--index", default=None, choices=["bplus", "bst"],
                    help="only needed for new files; recorded in the file afterwards")
    ap.add_argument("--order", type=int, default=None)
    ap.add_argument("--no-wal", action="store_true",
                    help="disable the write-ahead log (commit the tree on every write)")
    ap.add_argument("--checkpoint-mb", type=float, default=4.0,
                    help="checkpoint when the WAL exceeds this many MB")
    ap.add_argument("--log-level", default="INFO")
    args = ap.parse_args(argv)
    logging.basicConfig(level=args.log_level.upper(),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    from persistkv.storage.database import Database  # lazy: keeps tests light
    from persistkv.storage.errors import CorruptDatabaseError, DatabaseLockedError
    from persistkv.wal.wal import WALError
    try:
        db = Database(args.db, index=args.index, order=args.order, wal=not args.no_wal,
                      checkpoint_bytes=int(args.checkpoint_mb * 1024 * 1024))
    except (DatabaseLockedError, CorruptDatabaseError, WALError, ValueError) as e:
        log.error("cannot open %s: %s", args.db, e)
        raise SystemExit(2)
    if db.recovered_ops:
        log.info("recovered %d operations from the write-ahead log", db.recovered_ops)
    store = Store(db)  # Database stores str; RESP bytes are UTF-8 decoded
    commands = Commands(store)
    try:
        asyncio.run(_serve(commands, args.host, args.port))
    except KeyboardInterrupt:
        log.info("shutting down")
    finally:
        try:
            db.close()                        # final checkpoint + release lock
            log.info("database closed")
        except Exception:
            log.exception("error while closing the database")


if __name__ == "__main__":
    main()
