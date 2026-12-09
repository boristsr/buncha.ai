"""a residency hold records whose warm claim it was defending (#569)

Revision ID: d3a8c6f2b9e4
Revises: b7e2c4a9d135
Create Date: 2026-12-10 21:10:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa

from buncha_ai.schema_migrations import (
    add_columns_if_missing,
    drop_columns_if_present,
)

revision = 'd3a8c6f2b9e4'
down_revision = 'b7e2c4a9d135'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # A residency hold is owner-blind, and that was a decision rather than an oversight: #570's
    # maintainer ruling (comment 16107, 2026-12-05) is that the box's owner waits behind a stranger's
    # warm conversation exactly like anybody else, and what changes is a cap — 20 s total — on a
    # *different* account's claim against the machine's owner. That ruling was written against a
    # measurement that had to be reconstructed, because the ledger cannot answer the question the
    # ruling is about: who is holding the pair?
    #
    # Nothing on a row can be traced back to the holder. `conversation_id` is `sha256` over the key id,
    # the model and the prefix hashes (`routing/conversation.py`), so the hash that named a holder is
    # one-way by construction. `caller_is_owner` (#471) is the relation of the row's own account to the
    # **serving** machine's owner, which is the wrong pair twice over for a hold: it is about the
    # caller rather than the holder, and about the box that answered rather than the box the seconds
    # were spent defending — and since #531 a request can pay a hold against one machine and be served
    # by another. #570's cost basis therefore recovered the holder indirectly: find rows *served by*
    # that machine whose `caller_is_owner` is true, take that as the box's owner, and classify each
    # paid hold against it. It worked, and it is silently wrong for any pair whose holder had no other
    # traffic on that box — which is the population most worth knowing about.
    #
    # `requestlog.residency_holder_same_account` — was the conversation holding the pair this caller's
    # own account. True is the ordinary case the mechanism exists for: one account interrupting itself
    # between its turns.
    #
    # `requestlog.residency_holder_owns_asked` — was it the owner of the machine the question was asked
    # of, the box named beside it in `residency_asked_server_id`. Its False is #570's capped
    # population: one account's warm claim against somebody else's engine. Together the two columns
    # separate "waiting behind yourself" from "waiting behind a stranger" from "a stranger holding your
    # box", which is the distinction the cap and the residency settings on a shared machine are judged
    # by, and which no existing column pair could express.
    #
    # Both are *relations*, not account ids, and that is a ruling inherited rather than invented here.
    # #206 puts `owner_id` among the server fields a grantee never sees, and this ledger listing is read
    # by grantees — someone shared onto a machine must not learn whose conversation was warm on it.
    # #471 solved the identical problem one column up the row by shipping `caller_is_owner`: the answer
    # a reader needs, with nobody's identity in it. An account column here would have made every
    # residency read a disclosure, for no extra reading power.
    #
    # NULL means the relation was not known, and is deliberately not collapsed into False: nothing was
    # resident, the resident was first recorded by a router that did not note accounts, or the caller
    # had no account at all (a keyless request under #208, whose `user_id` is None by design). "A
    # stranger holds it" and "nobody could say" are different facts, and a share computed over these
    # columns reads honestly only because they stay apart (#66).
    #
    # No backfill — which is also why this is the *instrument* half and not the cap. A row written
    # before this revision cannot be classified after the fact for the reason this whole column set
    # exists: the holder is unrecoverable. Rows before it stay NULL, so the population is measured from
    # the first deploy forward and nobody is tempted to read a reconstructed number as a recorded one.
    # No index either: the only reader is the window scan over the ledger `scripts/queue_guard.py`
    # already makes, and neither relation is selective enough to be worth a table.
    add_columns_if_missing('requestlog', [
        sa.Column('residency_holder_same_account', sa.Boolean(), nullable=True),
        sa.Column('residency_holder_owns_asked', sa.Boolean(), nullable=True),
    ])


def downgrade() -> None:
    # Dropping these returns #570's cap population to being unanswerable from the ledger — the cap
    # itself was never built here, and the residency mechanism keeps behaving exactly as #570 ruled.
    # A downgrade removes the measurement, not the mechanism. No null-out: a column that can only be
    # read forward cannot be meaningfully blanked backwards, and keeping an unreadable column would
    # advertise a fact it no longer holds.
    drop_columns_if_present('requestlog', [
        'residency_holder_same_account', 'residency_holder_owns_asked',
    ])
