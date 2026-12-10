"""the leaderboard asks the account before it prints the account's name

Revision ID: b7d4e2a9c158
Revises: d3a8c6f2b9e4
Create Date: 2026-12-10 08:30:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa

from buncha_ai.schema_migrations import (
    add_columns_if_missing,
    drop_columns_if_present,
)

revision = 'b7d4e2a9c158'
down_revision = 'd3a8c6f2b9e4'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The leaderboard is the first surface in this product that ranks accounts against each other by
    # name. Usage figures have always been scoped — an account reads its own, an admin reads
    # everyone's (#206 masks the rest) — but a leaderboard makes the same figure a *standing
    # publication*: "who used the most tokens this month", on a page anyone signed in can reach,
    # where an account that never wanted a public standing shows up in one anyway.
    #
    # `user.hide_from_leaderboard` is the account's own answer, and it is deliberately a column on
    # `User` and not a reuse of `ClientKey.privacy_mode`: privacy_mode is the routing rule that keeps
    # a key's identity out of a *request* (#141's read side), while this is about a *report*. A key
    # that wants to be private in flight is not the same key whose owner wants their name off a chart,
    # and folding the two would mean flipping the routing privacy of a whole account to move a row on
    # a page.
    #
    # The default is `false` — visible — because a leaderboard nobody is on is a leaderboard with
    # nothing to rank, and an opt-in product would ship an empty board that looks broken. The
    # consequence is stated on the Profile card instead of being hidden in a default: opting out is
    # one click away, and turning it back on returns the account to the board.
    #
    # Opting out is whole-account, not per-board and not per-key: the requirement that came with the
    # feature is that an opted-out account's user row, its servers and its keys are hidden from *all*
    # of them together, so a server owned by an opted-out account does not appear on the server
    # board under its own name while the owner's row is gone. One flag, one meaning, one place to
    # read it.
    #
    # No index: the filter is one `IN` over the opted-out ids inside a query that already scans a
    # time-window of the ledger, and the number of opted-out accounts is small by construction.
    add_columns_if_missing('user', [
        sa.Column('hide_from_leaderboard', sa.Boolean(), nullable=False,
                  server_default=sa.false()),
    ])


def downgrade() -> None:
    # Dropping this removes the choice, not the board: the leaderboard keeps rendering and every
    # account is on it again, because a column that said "keep my name off the chart" is gone and
    # there is nothing left to honour. That is the honest reading of the downgrade and the Profile
    # card says so before anyone clicks it.
    drop_columns_if_present('user', ['hide_from_leaderboard'])
