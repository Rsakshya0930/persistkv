# Known limitations

* B+ tree deletion does not rebalance underfull nodes (correct, but fill factor can
  degrade). `Database.compact()` rebuilds a perfectly packed tree.
* The data file only grows until compaction. Compaction supports the B+ tree index only
  and snapshot readers must reopen afterwards (on Windows `os.replace` fails while another
  process has the data file open).
* The server is one process with one event loop; storage calls run synchronously in it.
  Snapshot readers exist at the storage API level, not as a parallel read path in the server.
* Strings only (UTF-8). No authentication, TLS, replication, pub/sub or Lua. `KEYS` is O(n).
  Run the server with `--host 0.0.0.0` only on a trusted network.
* Transactions (`MULTI/EXEC`) have no rollback if a queued command errors at execution time.
* Crash tests kill processes (`os._exit`); they do not simulate OS page-cache loss in a real
  power cut. fsync behaviour depends on the disk and filesystem.
* Throughput is far below native C systems (see `benchmarks.md`): every write copies a
  leaf-to-root path and there is no decoded-node cache.
