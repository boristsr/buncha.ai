"""the account's own UI language (#353)

Revision ID: e1c7a9f4b2d8
Revises: d8f3b2e7a1c6
Create Date: 2026-11-06 14:10:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa

from llm_router.schema_migrations import (
    add_columns_if_missing,
    drop_columns_if_present,
)

revision = 'e1c7a9f4b2d8'
down_revision = 'd8f3b2e7a1c6'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # #353: the locale chain is `?lang=` → this column → the `ui_locale` app default → English, and
    # the middle link needs a place to live that is the account's rather than the browser's. A cookie
    # would have been the cheaper choice and the wrong one: an account that signs in from two machines
    # would read two different languages, and the Profile page's control would be a setting the router
    # cannot see when the cookie is cleared.
    #
    # Nullable with no default and no backfill (#66): "no choice yet" is a real state — it means
    # follow the operator's default — and writing `'en'` into every row would freeze the default at the
    # value it had on migration day, so an operator who later switched the deployment to another
    # language would find existing accounts still on English. No index: the value is read with the
    # user row that authentication already loads, never queried on.
    add_columns_if_missing('user', [
        sa.Column('locale', sa.String(), nullable=True),
    ])


def downgrade() -> None:
    # The column is the account's preference and nothing else: no routing decision, no ledger row and
    # no generated document reads it, so dropping it costs each account its choice and nothing more.
    drop_columns_if_present('user', ['locale'])
