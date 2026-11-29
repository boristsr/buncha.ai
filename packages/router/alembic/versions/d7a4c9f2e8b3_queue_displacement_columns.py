"""a full queue says whose place it took (#513)

Revision ID: d7a4c9f2e8b3
Revises: c4f9a2e6b7d1
Create Date: 2026-11-29 21:30:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa

from llm_router.schema_migrations import (
    add_columns_if_missing,
    drop_columns_if_present,
)

revision = 'd7a4c9f2e8b3'
down_revision = 'c4f9a2e6b7d1'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # SPEC-F4's acting half (#513, ruled 2026-11-29): at `queue_global_depth`, an arrival that strictly
    # outranks the weakest waiter in its line takes that waiter's place, and the waiter goes back to the
    # tail of the fleet's queue rather than being refused. The ruling asks for the trade to be counted —
    # "a livelock — a caller displaced repeatedly and never served — is visible instead of inferred" —
    # and neither direction of it can be read off the columns that exist today: `queue_wait_ms` says how
    # long a caller waited, not whether its place was taken away while it waited, and `error_class` says
    # it was refused, not that it was refused after being pushed by traffic that outranked it.
    #
    # `requestlog.queue_displacements` — how many places **this** request's admission took. 1 at most
    # today, since one place is all an admission needs; a count rather than a flag so the day the
    # mechanism can take more than one is already recordable.
    #
    # `requestlog.queue_times_displaced` — how many times this request was itself sent back to the tail.
    # This is the livelock signal the ruling names, and it is the half that only the sufferer's row can
    # carry: the pushing request's row cannot say how many times the same caller was pushed.
    #
    # `requestlog.queue_pushed_by_rank` — the priority rank of the arrival that last pushed it. Without
    # this, a reader can count displacements but cannot say whether they ran down the ladder as ruled
    # (upper tiers taking places from the low tier) or within one rung, which `_ladder_order`'s rung
    # comparison forbids and a counter alone could never show. It is a rank, not an identity, so it
    # carries no second account's routing map and needs no masking (#206).
    #
    # All three stay NULL unless something happened: a request that took a free slot, or queued below the
    # depth bound, was never asked either question, and writing 0 for it would make "not asked" and "asked
    # and nothing happened" the same number (#66). No backfill and no index: a router that never had the
    # behaviour never made the decision, and the read that wants these is the window scan over the ledger
    # Analytics and `scripts/queue_guard.py` already make.
    add_columns_if_missing('requestlog', [
        sa.Column('queue_displacements', sa.Integer(), nullable=True),
        sa.Column('queue_times_displaced', sa.Integer(), nullable=True),
        sa.Column('queue_pushed_by_rank', sa.Integer(), nullable=True),
    ])


def downgrade() -> None:
    # Dropping these loses the ability to see displacement at all — the mechanism stays behind
    # `queue_displacement_enabled`, but a downgrade that left it running while removing its record would
    # be the state this revision is written against, so the columns go with the rule.
    drop_columns_if_present('requestlog', [
        'queue_displacements', 'queue_times_displaced', 'queue_pushed_by_rank',
    ])
