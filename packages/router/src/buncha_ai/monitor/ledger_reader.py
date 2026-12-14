"""A read-only ledger connection that runs queries off the event loop (#603).

`analytics.routing_digest` reads exact quantiles by `OFFSET` from a sorted millisecond column, and no
millisecond column on `requestlog` is indexed — the table's three indexes are `(key_id, ts)`,
`(server_id, ts)` and `(ts)` — so each such read sorts the whole filtered population to return one row.
Measured on the live ledger (441,712 rows): 242 ms for one read, and the digest's 30-day window answered
in 8.9 s, all of it on the event loop, which is the router's own request path. #603's ruling of
2026-12-13 (option 2) moves those reads to a worker thread holding its own read-only SQLite connection:
WAL gives that connection a consistent snapshot without blocking the writer, so the fleet keeps routing
while a digest computes. The requester still waits; the loop does not.

What this module deliberately is **not**:

* **Not a second query definition.** A caller hands it the same `select()` it would have handed the
  async session; this module only compiles that statement for SQLite and executes the resulting string.
  The ruling names "a second implementation of the digest's reads" as the price of the thread move and
  carries a guard test to catch the drift that price implies; compiling the shared statement refuses the
  price instead, because there is one statement for both paths. The guard test
  (`tests/test_digest_offloop_agreement.py`) still runs, since the *shaping* of the rows can drift even
  when the SQL cannot.
* **Not a pool, a session, or a long-lived connection.** One connection per call, opened inside the
  worker thread that uses it and closed there. A request cancelled mid-digest therefore cannot leak a
  connection, and no read snapshot can hold the writer's WAL checkpoint back longer than one call.
* **Not a writer.** The file is opened `mode=ro` and `query_only=ON`, so a bug in a caller cannot damage
  a ledger, and this module never creates a database: a file that is not there is reported, not made.
"""
from __future__ import annotations

import sqlite3
import urllib.parse
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import anyio
from sqlalchemy.dialects import sqlite

from ..logging_config import get_logger

# Same ceiling the app's own connections ask for (`db._configure_sqlite`), so a read waiting on the
# WAL's shared-memory file behaves the same way as a write waiting on the same lock.
_BUSY_TIMEOUT_MS = 5000


def _compile(statement: Any) -> str:
    """The statement as the SQL text SQLite will be handed, with its binds written into it.

    `literal_binds` is what lets the thread take a plain string instead of a parameter list: SQLite's
    compiler renders a timestamp in the same naive-UTC text form `UTCDateTime` stores, so a window bound
    compares against the stored rows exactly as the session path's bound does. Nothing here is built by
    string concatenation, so the one place a value could be mis-quoted is the compiler's literal
    processor, which every other read in this module already relies on to write those values.
    """
    return str(statement.compile(dialect=sqlite.dialect(), compile_kwargs={"literal_binds": True}))


def database_file() -> Path | None:
    """The database file behind the engine's URL, or `None` when it is not a plain file.

    Read from the engine's URL rather than from `Settings.database_url`'s string, so an in-memory test
    database or some other non-file backend answers `None` here and its caller keeps using the session.
    A file that does not exist yet is also `None`: an empty deployment has no ledger to read, and
    opening a database this router has not created is not this module's job.
    """
    from ..db import get_engine

    url = get_engine().url
    if url.get_backend_name() != "sqlite":
        return None
    name = url.database
    if not name or ":memory:" in name:
        return None
    path = Path(name)
    return path if path.is_file() else None


class LedgerReader:
    """Runs compiled statements on one read-only connection, in a worker thread."""

    def __init__(self, path: Path) -> None:
        self._path = path

    async def fetch_all(self, statements: Sequence[Any]) -> list[list[tuple[Any, ...]]] | None:
        """Each statement in order on one connection; `None` when the file could not be opened.

        The statements of one call share a snapshot: the connection opens one deferred transaction, so a
        count and the quantile reads beside it see the same rows even while the writer is committing.
        Statements from *different* calls are separate snapshots, which is what today's session path
        already gives — those reads are separate awaits too.

        `None` means "this deployment's file is not openable read-only", and the caller falls back to the
        session it already has. That is a logged degradation, not a silence: the digest's job during an
        incident is to answer, and a stalled loop is a worse outcome than a warning line. A failure
        while a statement *executes* is not caught here, because that is a defect in the statement and
        re-running it on the loop would only hide it.
        """
        sqls = [_compile(statement) for statement in statements]
        return await anyio.to_thread.run_sync(self._fetch_sync, sqls)

    def _fetch_sync(self, sqls: Sequence[str]) -> list[list[tuple[Any, ...]]] | None:
        log = get_logger("ledger_reader")
        uri = f"file:{urllib.parse.quote(self._path.resolve().as_posix(), safe='/')}?mode=ro"
        try:
            # `isolation_level=None` so pysqlite does not open its own implicit transaction around the
            # PRAGMAs; the snapshot below is the transaction, stated here rather than assumed.
            connection = sqlite3.connect(uri, uri=True, isolation_level=None)
        except sqlite3.Error as exc:
            log.warning("digest_read_connection_unavailable", path=str(self._path), error=str(exc))
            return None
        try:
            connection.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
            connection.execute("PRAGMA query_only=ON")
            connection.execute("BEGIN")
            rows = [connection.execute(sql).fetchall() for sql in sqls]
            connection.execute("ROLLBACK")
            return rows
        finally:
            connection.close()


def ledger_reader() -> LedgerReader | None:
    """A reader for the router's own ledger file, or `None` when there is no file to read off-loop."""
    path = database_file()
    return None if path is None else LedgerReader(path)
