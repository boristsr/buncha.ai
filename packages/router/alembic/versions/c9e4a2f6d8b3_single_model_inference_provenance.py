"""single-model inference provenance, and trail rows the router authors itself (#255)

Revision ID: c9e4a2f6d8b3
Revises: b7d2f1a8c3e6
Create Date: 2026-11-01 02:10:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from llm_router.schema_migrations import (
    add_columns_if_missing,
    drop_columns_if_present,
    set_column_nullable,
)

revision = 'c9e4a2f6d8b3'
down_revision = 'b7d2f1a8c3e6'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # #255: the two markers behind `server.single_model_mode`. All three are NULL on every
    # pre-existing row, which reads as "inference has never run here and nobody has pinned the
    # flag" — the state an existing server is actually in. The first fingerprint cycle then
    # fills them in, and no backfill is invented, because a verdict for a cycle that never
    # happened would be words nobody wrote (#66's discipline).
    add_columns_if_missing('server', [
        sa.Column('single_model_human_set_at', sa.DateTime(), nullable=True),
        sa.Column('single_model_inferred_at', sa.DateTime(), nullable=True),
        sa.Column('single_model_evidence', sa.String(), nullable=True),
    ])
    # #255's audit row kind: the router turning the flag on from engine evidence has no human
    # behind it, and an `actor_id` pointing at somebody would attribute the change to a person
    # who did not make it. No index is re-asserted afterwards: Alembic's batched copy-recreate
    # reflects the table's own indexes and rebuilds them, and naming them here would report a skip
    # on a clean upgrade over indexes the recreation had just carried across (#257's clean-run
    # output is the proof an upgrade did its work, so it must stay free of noise). The round trip
    # in tests/test_single_model_inference.py is what pins that the indexes survive.
    set_column_nullable('serveredit', 'actor_id', existing_type=sa.Integer(), nullable=True)


def downgrade() -> None:
    # Making `actor_id` NOT NULL again is only safe after the rows this revision made possible
    # are gone: a router-authored inference row has no actor to backfill, and inventing one is
    # the lie the nullable column exists to prevent. They are removed rather than reattributed.
    op.execute("DELETE FROM serveredit WHERE actor_id IS NULL")
    set_column_nullable('serveredit', 'actor_id', existing_type=sa.Integer(), nullable=False)
    drop_columns_if_present('server', [
        'single_model_evidence', 'single_model_inferred_at', 'single_model_human_set_at',
    ])
