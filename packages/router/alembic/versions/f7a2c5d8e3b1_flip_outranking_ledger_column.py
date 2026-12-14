"""the outranking count a pin-flip verdict weighed lands on the row (#673)

Revision ID: f7a2c5d8e3b1
Revises: e5c9a7b3d6f2
Create Date: 2026-12-14 20:20:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa

from buncha_ai.schema_migrations import (
    add_columns_if_missing,
    drop_columns_if_present,
)

revision = 'f7a2c5d8e3b1'
down_revision = 'e5c9a7b3d6f2'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # #352's rule asks "is this client waiting behind traffic that outranks it?", and until now no
    # fleet-readable instrument answered it. The count is computed on every pinned dispatch
    # (`proxy/router.py`'s call to `outranking_waiters`) and then thrown away for the 99.5 % of verdicts
    # that get one, because `displacement.decide` short-circuits to `no_alt` at `alt_count <= 0` before
    # it reads outranking. The live instance the ticket measured wrote 396 `no_alt` rows in an hour
    # against 2 `load` and 0 `displaced` (#672 read the same shape in the log: 97 % of the shadow's
    # lines carried `outranking: 0`), so on a fleet where each model lives on one authorized machine
    # "almost never" could not be told apart from "never asked" — and on such a fleet `displaced` and
    # `cooldown` are unreachable by construction.
    #
    # The count on the row rather than a second verdict name, which is the maintainer's ruling of
    # 2026-12-14: a new enum value would change a recorded vocabulary that docs and tests name, would
    # leave the rows already written carrying the conflated meaning for as long as they are in any
    # window (#664 handled exactly that by keeping retired names in a legacy vocabulary rather than
    # reinterpreting them), and would still yield no number to read. With the count, `no_alt` and 0 is
    # "late, not outranked" and `no_alt` and 3 is the case the rule exists for.
    #
    # Nullable with no backfill, and NULL means the count was never read: the switch off, no pin, the
    # pin able to start this request now, or the `chain` verdict, which the response-state door returns
    # before any rank question (#66). A row written before this release recorded nothing, which is why
    # 0 is kept for the answer "asked, and nobody outranks this request" rather than used as a default.
    #
    # No index: the only reader groups verdict-bearing rows inside a window every query already filters
    # on, exactly like `backlog_alt_count` beside it. That column is also the privacy precedent this
    # ruling cites — a waiter *count* is fleet-readable where a waiter's identity is not (#471 ships a
    # relation rather than an `owner_id` for that reason), so the number survives row masking and no
    # account is named by it.
    add_columns_if_missing('requestlog', [
        sa.Column('flip_outranking', sa.Integer(), nullable=True),
    ])


def downgrade() -> None:
    # The count goes; the verdicts stay. Reading them afterwards is what the ticket describes as
    # unanswerable today, so a downgrade returns the fleet to that state rather than to a worse one —
    # and rows written by this build simply stop being readable on the question, which is not
    # recoverable afterwards because nothing else recorded the number.
    drop_columns_if_present('requestlog', ['flip_outranking'])
