"""which side made a model row (#523)

Revision ID: e5b7d3a9c4f2
Revises: e8b3d5a1c9f4
Create Date: 2026-11-29 23:40:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa

from llm_router.schema_migrations import (
    add_column_if_missing,
    drop_column_if_present,
)

revision = 'e5b7d3a9c4f2'
down_revision = 'e8b3d5a1c9f4'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # #523's admission path needs this column to be honest. Model rows have had exactly one writer —
    # the body of `GET /v1/models` — so an engine that answers 404 at that route could never be routed,
    # and the maintainer's ruling (2026-11-29) lets a detected engine family name the ids from the
    # endpoint its engine *does* answer. That turns a row from "what the engine said" into "what either
    # the engine said or this router concluded", and the two must not look identical:
    #
    # `servermodel.source` — `advertised` for an id the engine listed, `inferred` for one a family
    # supplied on the engine's native endpoint or as the single entry that family ships.
    #
    # Backfilled to `advertised`, because every row that exists was written by that response and nothing
    # else: a pre-#523 row must not read as an inference this router never made. Non-nullable rather than
    # NULL-means-unknown, because for these rows there is no third answer — a row is either the engine's
    # or the router's. Discovery rewrites it on every cycle, so a row follows what the engine most
    # recently said, and no admin surface can set it: the way to correct a wrong inference is to give the
    # engine a model list, not to edit the row.
    add_column_if_missing('servermodel', sa.Column(
        'source',
        sa.Enum('advertised', 'inferred', name='servermodelsource'),
        nullable=False,
        server_default='advertised',
        ))


def downgrade() -> None:
    # Dropping the column leaves the inferred rows in place with nothing saying they are inferred, which
    # is worse than either alternative — so a downgrade is a decision to stop distinguishing rows, not a
    # way to hide them. No backfill either way: the rows themselves survive in both directions.
    drop_column_if_present('servermodel', 'source')
