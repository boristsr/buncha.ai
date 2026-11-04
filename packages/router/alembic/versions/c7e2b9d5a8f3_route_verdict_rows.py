"""the route matrix becomes rows, one per (server, route) (#332)

Replaces ``server.route_matrix_json`` — #197's single bounded JSON document — with ``route_verdict``: one
row per routed surface, carrying its verdict, the signal names that reached it, whether the battery carried
the server's engine key, when it ran, and the source column **#329** needs so that ticket ships no second
migration. This is the storage shape the maintainer chose on #308, and #332's body records the measurements.

Two things the document could not do are the reason, neither of them speed (the parse and the indexed read
measured within 8 µs of each other on a five-machine fleet):

* a per-route fact needs a per-route row — #329 records a *source* per verdict and #330 decides routing
  authority from it, and a document holds one source for nine routes;
* the document's size bound failed quietly. Over it the serializer raised, discovery logged
  ``discovery_route_matrix_rejected`` and wrote nothing, so widening the vocabulary cost a machine its whole
  matrix — and after #330 that is a machine losing its load skips and its candidate exclusions. Rows have
  no ceiling; the per-route signal cap in ``proxy/route_matrix.py`` still bounds evidence.

A fleet-wide question ("which of my machines lack ``/v1/responses``?", #327 and #330) is only joinable
against rows, and dispatch's read becomes one batched query per request instead of a parse per candidate.

**Backfilled, not reset.** Every verdict in a stored document becomes rows, so a server that has been
probed keeps its answer across the upgrade; an empty document means *never probed* and produces no rows,
which is the same state readers already treat as unknown rather than as a row of refusals (#239's rule).
``downgrade`` rebuilds the documents from the rows, so the climb back is a real reversal rather than data
loss — the discipline ``tests/test_migration_recovery.py`` exists to enforce.

Both directions go through #257's skew-tolerant helpers: a database that ``create_all`` already forward-
filled to this model has the table and gets the skips, and a database that never held the column skips the
backfill rather than failing on a SELECT of a column that is not there.

Revision ID: c7e2b9d5a8f3
Revises: b7c1e4a9d2f5
Create Date: 2026-11-05 01:20:00

"""
from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from alembic import op

from llm_router.schema_migrations import (
    add_column_if_missing,
    column_exists,
    create_index_if_missing,
    create_table_if_missing,
    drop_column_if_present,
    drop_index_if_present,
    drop_table_if_present,
    table_exists,
)

revision = 'c7e2b9d5a8f3'
down_revision = 'b7c1e4a9d2f5'
branch_labels = None
depends_on = None

# Written verbatim, not through `route_matrix.SOURCE_ORIGIN_ANSWER`: a revision must not import app code it
# can drift from (#329 adds the other two sources, and rows written by this build are this build's answer).
SOURCE_ORIGIN_ANSWER = 'origin-answer'

# The rows this revision writes, typed so a bound datetime is stored as a date and a bound bool as 0/1 on
# every dialect, including SQLite — a bare `sa.text` insert would hand the driver objects it cannot bind.
_ROW = sa.table(
    'route_verdict',
    sa.column('server_id', sa.Integer),
    sa.column('route', sa.Text),
    sa.column('verdict', sa.Text),
    sa.column('signals_json', sa.Text),
    sa.column('probed_at', sa.DateTime),
    sa.column('authenticated', sa.Boolean),
    sa.column('source', sa.Text),
)


def _stamp(value: Any) -> datetime | None:
    """The stored ISO stamp as a UTC datetime; None when absent or unreadable.

    The document wrote ``datetime.isoformat()`` of an aware UTC time, and a hand-edited row could hold
    anything. An unreadable stamp is dropped rather than guessed at: the card then says the battery has
    never run here, which is the honest reading of "we cannot tell when", and #254's residual ask is
    answered by a readable age, not by inventing one.

    A naive stamp is read as UTC. SQLite stores a DATETIME without an offset and the app's
    ``UTCDateTime`` re-attaches UTC on the way back out, so UTC is what a column value means here — the
    same assumption ``llm_router.models.utcnow`` documents.
    """
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
    else:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _verdict_rows() -> list[dict[str, Any]]:
    """Expand every stored document into rows — the upgrade's whole data migration.

    A server whose document is empty, unparseable, or holds no verdicts contributes no rows: that is
    *never probed*, and inventing rows for it would turn an absence into nine `unmeasured` claims, which is
    the lie #239 removed for protocols. Signal names are re-sorted and coerced to strings so the rows read
    back exactly as :func:`llm_router.proxy.route_matrix.document_from_rows` expects.
    """
    if not column_exists('server', 'route_matrix_json'):
        # Already moved, or a database that never carried #197's column: nothing to carry over.
        return []
    documents = op.get_bind().execute(
        sa.text("SELECT id, route_matrix_json FROM server")
    ).fetchall()
    rows: list[dict[str, Any]] = []
    for server_id, raw in documents:
        try:
            blob = json.loads(raw or '{}')
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(blob, dict):
            continue
        verdicts = blob.get('verdicts')
        if not isinstance(verdicts, dict) or not verdicts:
            continue
        signals = blob.get('signals')
        signals = signals if isinstance(signals, dict) else {}
        authenticated = blob.get('authenticated')
        authenticated = authenticated if isinstance(authenticated, bool) else True
        probed_at = _stamp(blob.get('probed_at'))
        for route, verdict in verdicts.items():
            if not isinstance(verdict, str):
                continue
            found = signals.get(str(route))
            rows.append({
                'server_id': server_id,
                'route': str(route),
                'verdict': verdict,
                'signals_json': json.dumps(
                    sorted(str(name) for name in found) if isinstance(found, list) else []
                ),
                'probed_at': probed_at,
                'authenticated': authenticated,
                'source': SOURCE_ORIGIN_ANSWER,
            })
    return rows


def upgrade() -> None:
    create_table_if_missing(
        'route_verdict',
        sa.Column('server_id', sa.Integer(), nullable=False),
        sa.Column('route', sa.Text(), nullable=False),
        sa.Column('verdict', sa.Text(), nullable=False),
        sa.Column('signals_json', sa.Text(), nullable=False, server_default='[]'),
        sa.Column('probed_at', sa.DateTime(), nullable=True),
        sa.Column('authenticated', sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column('source', sa.Text(), nullable=False, server_default=SOURCE_ORIGIN_ANSWER),
        sa.ForeignKeyConstraint(['server_id'], ['server.id'], ),
        sa.PrimaryKeyConstraint('server_id', 'route'),
    )
    # Dispatch's read is "this route, across these candidate servers" (#332 scope 4): route first, so the
    # equality predicate narrows before the `IN`. Same shape as eligibility's ServerModel lookup.
    create_index_if_missing('ix_route_verdict_route_server', 'route_verdict', ['route', 'server_id'])

    for row in _verdict_rows():
        op.execute(sa.insert(_ROW).values(**row))

    # Dropped last: the rows above are read out of it. `batch_alter_table` copies the table on SQLite, so
    # the servers keep every other column and their ids.
    drop_column_if_present('server', 'route_matrix_json')


def _document(rows: list[tuple[Any, ...]]) -> str:
    """Rebuild one server's document from its rows — the mirror of ``route_matrix.matrix_json``.

    Deliberately a copy rather than an import: a revision that reads current app code changes what it
    writes whenever that code changes, and a data migration has to keep producing the shape the *older*
    build on the other side of this downgrade expects. Key order and separators match that serializer, and
    the stamp is re-emitted as aware-UTC ``isoformat()`` — the same text ``utcnow()`` produced on the way
    in, because SQLite holds a DATETIME without an offset — so a round trip through upgrade and downgrade
    leaves the document byte-identical.

    The two assembly rules are the module's: ``authenticated`` is False if **any** row says so, and
    ``probed_at`` is the latest stamp.
    """
    verdicts: dict[str, str] = {}
    signals: dict[str, list[str]] = {}
    authenticated = True
    probed_at: datetime | None = None
    for _server_id, route, verdict, signals_json, stamp, flag in rows:
        verdicts[str(route)] = str(verdict)
        try:
            found = json.loads(signals_json or '[]')
        except (json.JSONDecodeError, TypeError):
            found = []
        if isinstance(found, list) and found:
            signals[str(route)] = sorted(str(name) for name in found)
        authenticated = authenticated and bool(flag)
        parsed = _stamp(stamp)
        if parsed is not None and (probed_at is None or parsed > probed_at):
            probed_at = parsed
    blob = {
        'verdicts': verdicts,
        'signals': signals,
        'authenticated': authenticated,
        'probed_at': probed_at.isoformat() if probed_at is not None else None,
    }
    return json.dumps(blob, sort_keys=True, separators=(',', ':'))


def downgrade() -> None:
    # server_default '{}' backfills every row to *never probed* first, and the UPDATE below only touches
    # servers that actually have rows, so a fleet that was never probed comes back exactly as it went in.
    add_column_if_missing(
        'server', sa.Column('route_matrix_json', sa.Text(), nullable=False, server_default='{}')
    )
    if not table_exists('route_verdict'):
        drop_index_if_present('ix_route_verdict_route_server', 'route_verdict')
        drop_table_if_present('route_verdict')
        return
    rows = op.get_bind().execute(
        sa.text(
            "SELECT server_id, route, verdict, signals_json, probed_at, authenticated "
            "FROM route_verdict ORDER BY server_id, route"
        )
    ).fetchall()
    by_server: dict[int, list[tuple[Any, ...]]] = {}
    for row in rows:
        by_server.setdefault(int(row[0]), []).append(row)
    for server_id, server_rows in by_server.items():
        op.execute(
            sa.text("UPDATE server SET route_matrix_json = :doc WHERE id = :id").bindparams(
                doc=_document(server_rows), id=server_id
            )
        )
    drop_index_if_present('ix_route_verdict_route_server', 'route_verdict')
    drop_table_if_present('route_verdict')
