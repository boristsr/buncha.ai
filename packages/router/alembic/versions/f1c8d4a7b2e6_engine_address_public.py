"""remember whether a direct row's health-cycle resolution was public-tier (#1037)

Adds ``server.engine_address_public``. A direct row whose save/health-cycle answer was public-tier
is re-resolved and range-checked at connect time (per connection, not per request) so a DNS
rebind into the private/loopback/metadata tiers is refused before the dial. Private/LAN rows keep
False, preserving #289's rule that the dispatch path pays no lookup for them.

Revision ID: f1c8d4a7b2e6
Revises: d9b3e7a1c5f2
Create Date: 2026-12-23 13:00:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa

from buncha_ai.schema_migrations import (
    add_column_if_missing,
    drop_column_if_present,
)

revision = 'f1c8d4a7b2e6'
down_revision = 'd9b3e7a1c5f2'
branch_labels = None
depends_on = None


def upgrade() -> None:
    add_column_if_missing('server', sa.Column(
        'engine_address_public', sa.Boolean(), nullable=False, server_default=sa.false(),
    ))


def downgrade() -> None:
    drop_column_if_present('server', 'engine_address_public')
