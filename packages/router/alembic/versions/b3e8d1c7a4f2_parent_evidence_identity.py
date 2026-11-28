"""a supplied parent as identity evidence (#514)

Revision ID: b3e8d1c7a4f2
Revises: a7d4e6c9b2f8
Create Date: 2026-11-29 10:10:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa

from llm_router.schema_migrations import (
    add_columns_if_missing,
    drop_columns_if_present,
)

revision = 'b3e8d1c7a4f2'
down_revision = 'a7d4e6c9b2f8'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # #476's ruling answered a second question the same review raised: "Should `previous_response_id`
    # feed conversation identity? Yes: a supplied parent counts as evidence." Today the id is read only
    # as a hard route, so a `/v1/responses` turn has no conversation identity at all — #165's
    # fingerprint reads `messages`, and a Responses body carries `input`. Two sides, one column each
    # side of the link:
    #
    # `requestlog.conv_parent_verdict` — what the named parent contributed to *this* row's identity
    # (`confirmed` / `resolved` / `diverged` / `unseen`, see `routing/conversation.resolve_identity`).
    # NULL means no parent was named, which is not the same answer as "the parent agreed" (#66), and
    # the rows already in the ledger get no backfill: a router that was never asked this question did
    # not make that judgement at the dispatch boundary.
    #
    # `response_state.conversation_id` / `conv_turn_no` — the router's own record of which conversation
    # the turn that produced this response id belonged to, which is what makes the parent evidence
    # readable on the next turn instead of re-inferred from a body that may not carry the history.
    # Both NULL on a chain written before this revision, and on a turn whose identity was never
    # computed: "not recorded", never a guessed identity. No new index — the only read of these two is
    # by primary key, on a row the request path already fetched for the route half.
    #
    # Nothing here is a claim on a machine. Pins, leases, residency holds and the route matrix keep
    # reading their own records, and `proxy/router.py` hands the residency planner the fingerprint's id
    # rather than the resolved one so a parent the router was merely told about cannot become a hold.
    add_columns_if_missing('requestlog', [
        sa.Column('conv_parent_verdict', sa.String(), nullable=True),
    ])
    add_columns_if_missing('response_state', [
        sa.Column('conversation_id', sa.String(), nullable=True),
        sa.Column('conv_turn_no', sa.Integer(), nullable=True),
    ])


def downgrade() -> None:
    # Dropping the evidence loses the distinction between a confirmed identity and a guessed one, and
    # leaves a chain with no recorded conversation to continue. No behaviour changes: the hard route,
    # the identity columns beside them and every dispatch decision are untouched by this revision, so
    # a downgrade returns the router to #514's input state, not to a different routing rule.
    drop_columns_if_present('requestlog', ['conv_parent_verdict'])
    drop_columns_if_present('response_state', ['conversation_id', 'conv_turn_no'])
