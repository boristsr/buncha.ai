"""the sentence a guard produced when it took a server out of rotation (#289)

`disabled_by_guard` says *which* policy turned a row off. #289's card and API answer needs more than
that: the address the verdict was made about, because the thing an owner has to change is the engine
URL, and "a guard did it" does not say what to re-point at. So the verdict's own sentence is stored
beside the marker — `resolves to a blocked address (169.254.169.254)` — recorded at the moment the row
moved rather than looked up again when a page renders.

Nullable with no default (#66): a row no guard has ever moved carries no reason, which is the same
absence as having no marker, and #277's rows predating this column keep their marker alone. The column
is not a query key and needs no index: routing reads `enabled` and treats both of these as causes to
show a person, never to select on.

`downgrade` drops it and leaves `enabled` and the marker alone — losing the sentence is losing an
explanation, not a routing decision, and inventing one on the way down would be a claim about an
address nobody looked up.
"""
from __future__ import annotations

import sqlalchemy as sa

from llm_router.schema_migrations import (
    add_columns_if_missing,
    drop_columns_if_present,
)

revision = 'd4a8f2c6b9e1'
down_revision = 'c7e2b9d5a8f3'
branch_labels = None
depends_on = None


def upgrade() -> None:
    add_columns_if_missing('server', [
        sa.Column('guard_reason', sa.String(), nullable=True),
    ])


def downgrade() -> None:
    drop_columns_if_present('server', ['guard_reason'])
