"""why nothing could serve a refused request, in the ledger (#341)

Revision ID: c9e5a1b7d3f2
Revises: d4a8f2c6b9e1
Create Date: 2026-11-05 10:20:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa

from llm_router.schema_migrations import (
    add_columns_if_missing,
    drop_columns_if_present,
)

revision = 'c9e5a1b7d3f2'
down_revision = 'd4a8f2c6b9e1'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # #341: an out-of-queue refusal row (#133) carried `error_class` and nothing else — the reasons
    # eligibility computed upstream were thrown away, which is why #338's 146,787 null-server rows
    # could say someone hammered a model but not why nothing answered it. The pairs go in as
    # `server_id:reason` text, bounded by the writer (`proxy/admission.MAX_NOTE_CHARS`), because the
    # note is a sentence for the Requests page rather than a query key: an operator reads it beside
    # `error_class`, and Analytics groups on the whole string, which collapses a storm of identical
    # admissions into one aggregate row.
    #
    # Nullable with no default, and no backfill (#66): the rows already in the ledger were refused by
    # a router that never recorded why, and writing a reason now would be a claim nobody made at the
    # time. #339 has already deleted the storm's rows, so what keeps a NULL here is ordinary history.
    # No index: the column is read per row and grouped within a window already bounded by the other
    # predicates, never selected on by routing.
    add_columns_if_missing('requestlog', [
        sa.Column('admission_note', sa.String(), nullable=True),
    ])


def downgrade() -> None:
    # Losing the note loses an explanation, not a decision: `error_class`, the null `server_id` and
    # every routing field are untouched, so the ledger keeps counting refusals exactly as it did.
    drop_columns_if_present('requestlog', ['admission_note'])
