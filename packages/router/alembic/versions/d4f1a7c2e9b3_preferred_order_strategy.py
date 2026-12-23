"""rename the virtual-model strategy `best` to `preferred_order`

#988 (ruled 2026-12-23): `best` read as the router's best pick, but the strategy actually uses the
owner's pool order. The enum member and stored value become `preferred_order`; existing profile rows
are rewritten here, and the write path accepts `best` as a temporary alias until the follow-up
removal after the first deployment migrates (#1033).

Revision ID: d4f1a7c2e9b3
Revises: c4f2a8b6d1e3
Create Date: 2026-12-23 15:00:00.000000
"""
from __future__ import annotations

from buncha_ai.schema_migrations import execute_data_update

revision = 'd4f1a7c2e9b3'
down_revision = 'c4f2a8b6d1e3'
branch_labels = None
depends_on = None


def upgrade() -> None:
    execute_data_update(
        "virtual_profile.strategy='preferred_order'",
        "UPDATE virtual_profile SET strategy = 'preferred_order' WHERE strategy = 'best'",
    )


def downgrade() -> None:
    execute_data_update(
        "virtual_profile.strategy='best'",
        "UPDATE virtual_profile SET strategy = 'best' WHERE strategy = 'preferred_order'",
    )
