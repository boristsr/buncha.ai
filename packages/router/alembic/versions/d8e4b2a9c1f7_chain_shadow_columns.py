"""SPEC-C1's chain shadow columns (#355 comment 13434)

Four nullable columns on ``requestlog``, all describing **the shape of a body the router held in
memory for one request**, and none of them holding a byte of it.

That distinction is the ruling, not an implementation detail. #355 was decided as option 2: the
``previous_response_id`` chain may yield to another machine, but only when the conversation can be
reconstructed — and reconstructability is read from the request in hand, never from anything the
router kept. The request log has always held bodies-free rows, and the deletion vault exists so that
stays true under audit. So these columns record *how self-contained a chained turn was* (a four-valued
shape, an integer character count, and two counts of other machines), which is enough to decide the
question again on a future fleet without ever having stored the conversation that produced the answer.

Four columns rather than five, because one of the facts the ruling asked for — how long the turn
waited on its pinned machine — needs no column of its own: a chained turn has exactly one candidate,
so on a sticky row ``queue_wait_ms`` already **is** the pinned-machine wait. Adding a fifth column to
repeat it would put two numbers on one row and invite them to disagree.

All four are ``nullable`` with no default and no backfill, following the #66 discipline every shadow
column here follows. ``NULL`` is "not evaluated" — the switch off, or a turn whose chain's own machine
could take it immediately so no counterfactual was needed — and never a fabricated "no" that would
make a fleet read as reconstructed-when-it-could-not-be.

The strings in ``chain_reconstructable`` and ``chain_alt_startable`` come from
``routing/chain_shadow`` and ``routing/startability`` respectively and are a wire format, which is
why neither is constrained by an enum at the database layer: adding a state is a code change, not a
migration (the same reasoning as ``backlog_alt_startable``, c7a4f1d8e2b9).

Revision ID: d8e4b2a9c1f7
Revises: b7d3f0a6c2e4
Create Date: 2026-11-27 14:20:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa

from llm_router.schema_migrations import (
    add_columns_if_missing,
    drop_columns_if_present,
)

revision = 'd8e4b2a9c1f7'
down_revision = 'b7d3f0a6c2e4'
branch_labels = None
depends_on = None


def upgrade() -> None:
    add_columns_if_missing('requestlog', [
        # What the body carried: turn-only | messages | messages+items | referenced. Deliberately not
        # a boolean — the ruling's caveat is that a message history may omit the engine's reasoning and
        # tool items, so a replay elsewhere looks fine and silently loses the chain's reasoning trace.
        sa.Column('chain_reconstructable', sa.String(), nullable=True),
        # What rebuilding the carried history on a stranger machine would cost, at #165's prefill
        # rate — the rate the residency and displacement shadows already quote. NULL is "nothing in the
        # body to price", which is the case the ruling says must wait, not a free replay.
        sa.Column('chain_replay_cost_ms', sa.Integer(), nullable=True),
        # #397's projection, asked of the *other* authorized machines offering the chain's model: the
        # best startability among them. This is the question #352's `chain` verdict declared unknowable
        # and #397 made knowable.
        sa.Column('chain_alt_startable', sa.String(), nullable=True),
        sa.Column('chain_alt_count', sa.Integer(), nullable=True),
    ])


def downgrade() -> None:
    # Dropping the four loses the measurement and changes no behaviour: nothing on the acting path
    # reads them, and SPEC-C1's moving half is unbuilt, so the chain still hard-routes as it did.
    drop_columns_if_present(
        'requestlog',
        ['chain_reconstructable', 'chain_replay_cost_ms', 'chain_alt_startable', 'chain_alt_count'],
    )
