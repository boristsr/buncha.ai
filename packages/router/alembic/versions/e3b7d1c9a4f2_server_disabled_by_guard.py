"""which policy took a server out of rotation (#277)

Revision ID: e3b7d1c9a4f2
Revises: d1f4a9c7b2e8
Create Date: 2026-11-01 21:30:00.000000

`allow_private_engine_urls` was read only where an engine URL is saved, so turning it off left every
already-stored private engine dialable. #277 makes the switch a revocation: the rows that no longer
pass the guard are taken out of rotation. That needs a cause as well as a state, because lifting the
switch must put back exactly the machines the switch stopped and not the ones their owners had
already turned off — #194 keeps re-enabling a machine its owner's decision.

Nullable with no default (#66): a row written before this column carries no guard verdict, which is
what "no policy turned this off" means, and any default would claim a cause every old row never had.
"""
from __future__ import annotations

import sqlalchemy as sa

from llm_router.schema_migrations import (
    add_columns_if_missing,
    drop_columns_if_present,
)

revision = 'e3b7d1c9a4f2'
down_revision = 'd1f4a9c7b2e8'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Index-free and idempotent, like the revision before it: a cause column is never a query key —
    # routing reads `enabled` — and `server` carries its own indexes, which the batched
    # copy-recreate reflects and rebuilds.
    add_columns_if_missing('server', [
        sa.Column('disabled_by_guard', sa.String(), nullable=True),
    ])


def downgrade() -> None:
    # Dropping the cause loses the ability to un-apply a revocation selectively; the servers the
    # policy disabled stay disabled, which is the state routing actually reads. No derived state is
    # invented on the way down.
    drop_columns_if_present('server', ['disabled_by_guard'])
