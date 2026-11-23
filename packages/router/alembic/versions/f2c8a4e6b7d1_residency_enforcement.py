"""conversation residency enforcement (#439)

Two things the acting half of #165's residency rule needs and the shadow did not have.

``server.residency_enabled`` makes the rule a per-machine decision. It could not be one global
switch: #438's controlled interleaving run measured the avoidable cost of interleaving at ~10 ms
per 1,000 canonical characters on one box (that engine retains no prefix, so a hold defends
nothing and only adds waiting) against a 1.97× interruption penalty on another that retains a
prefix and loses it under contention. ``server_default`` backfills every existing server to False —
the historical fair interleaving — so enabling it is always a deliberate operator choice, exactly as
#98 did for ``single_model_mode``.

Three nullable columns on ``requestlog`` record what enforcement actually spent, as distinct from
what the shadow above it predicted: how long this caller was held **before** taking a slot, the
re-prefill the hold was buying, and the rule that refused a hold that was considered
(`below-floor` / `over-capacity` / `window-elapsed` / `price`). NULL means residency was never
consulted for that request — a deployment with the switch off, or a non-chat body — which is what
keeps "not evaluated" separate from "evaluated and admitted", as #66 requires of every instrument
column in this ledger.

No backfill and no indexes: rows already written were dispatched by a router that could not hold, so
a wait added afterwards would be a claim nobody made at the dispatch boundary. They are read per row
and grouped inside a window already bounded by ``ts``.

Revision ID: f2c8a4e6b7d1
Revises: e7b3c4a8d1f5
Create Date: 2026-11-23 08:20:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa

from llm_router.schema_migrations import (
    add_column_if_missing,
    add_columns_if_missing,
    drop_column_if_present,
    drop_columns_if_present,
)

revision = 'f2c8a4e6b7d1'
down_revision = 'e7b3c4a8d1f5'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # server_default backfills every existing server to False; the ORM supplies the default for new
    # rows, so the column stays NOT NULL with no ambiguity for either path (#98's precedent).
    add_column_if_missing(
        'server',
        sa.Column('residency_enabled', sa.Boolean(), nullable=False, server_default=sa.text('0')),
    )
    add_columns_if_missing('requestlog', [
        sa.Column('residency_wait_ms', sa.Integer(), nullable=True),
        sa.Column('residency_saved_ms', sa.Integer(), nullable=True),
        sa.Column('residency_declined_by', sa.String(), nullable=True),
    ])


def downgrade() -> None:
    # Enforcement was never on by default, so dropping this loses the columns and nothing that was
    # measured. The planner keeps its shadow columns (#165 Phase 2b) and answers `decide` as before:
    # the acting path was an addition at the dispatch boundary, not a change to the verdict.
    drop_columns_if_present(
        'requestlog',
        ['residency_wait_ms', 'residency_saved_ms', 'residency_declined_by'],
    )
    drop_column_if_present('server', 'residency_enabled')
