"""peer tenant account (#1199)

Adds the nullable ``peer.tenant_user_id`` foreign key: the synthetic tenant account
(``peer_<handle>``, owning no servers) under which the federation key a peer presents at our
``/v1`` is minted. #1177's scope item 5 puts this in stage 1, and the maintainer's ruling of
2026-12-29 (#1199 comment 39489) settles the three open questions: stage 1 ships it, the key is
minted on demand out of band (never automatically at the handshake), at queue priority ``medium``
with the ``anonymous`` rung ruled out for peers.

NULL means no key has been minted for this peer yet, which is the state every peer is in until an
operator runs ``POST /admin/api/v1/peers/{id}/federation-key``.

Revision ID: d3f8a1c6e9b2
Revises: b8d2f4a6c9e1
Create Date: 2026-12-31 04:10:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from buncha_ai.schema_migrations import (
    add_column_if_missing,
    create_foreign_key_if_missing,
    create_index_if_missing,
    drop_column_if_present,
    drop_constraint_if_present,
    drop_index_if_present,
)

revision = 'd3f8a1c6e9b2'
down_revision = 'b8d2f4a6c9e1'
branch_labels = None
depends_on = None


def _tenant_fk_already_there() -> bool:
    """Whether the stored DDL already constrains ``tenant_user_id``, named or not.

    A database built by `create_all` — the test path, and any fresh deploy — carries the foreign key
    SQLModel declares on the model, but SQLModel does not name table constraints, so the clause is
    anonymous. The name-based helper cannot see an anonymous clause and would add a second one: two
    FKs on one column are both enforced, and the duplicate is what the downgrade's batch reflection
    came to warn about. The clause itself is therefore checked here, in the one migration that needs
    it, rather than widening the shared helper's contract for every future revision.
    """
    bind = op.get_bind()
    if bind.dialect.name != "sqlite":
        return False
    rows = bind.execute(sa.text(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'peer'"))
    ddl = " ".join(str(row[0] or "") for row in rows).lower()
    return "tenant_user_id) references user" in ddl


def upgrade() -> None:
    # The guarded helpers (#255): a fresh `create_all` already carries the column and its index, and
    # a re-run reports a skip instead of failing. The index name matches what the model's
    # `index=True` builds, so both paths agree on `ix_peer_tenant_user_id`.
    add_column_if_missing('peer', sa.Column('tenant_user_id', sa.Integer(), nullable=True))
    if not _tenant_fk_already_there():
        create_foreign_key_if_missing(
            'fk_peer_tenant_user_id_user', 'peer', ['tenant_user_id'], 'user', ['id'])
    create_index_if_missing('ix_peer_tenant_user_id', 'peer', ['tenant_user_id'])


def downgrade() -> None:
    # The tenant rows themselves are left in place: a rolled-back column does not orphan an
    # account any more than it orphans any other, and inventing a deletion here would be the one
    # act a migration must not take on its own.
    drop_index_if_present('ix_peer_tenant_user_id', 'peer')
    # The named constraint exists only on a database the chain migrated; a `create_all` database's
    # clause is anonymous and the helper reports it known-absent, so the column drop below takes it
    # out with the column it names.
    drop_constraint_if_present('fk_peer_tenant_user_id_user', 'peer', type_='foreignkey')
    drop_column_if_present('peer', 'tenant_user_id')
