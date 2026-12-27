"""instance identity and the peer registry (#1177 stage 1)

Adds ``instanceidentity`` — one row holding this router's instance UUID and the ed25519 keypair that
proves it — and ``peer``, one row per remote router this one federates with. #129 §2.1 refuses a bare
UUID claim about who a peer is, so the row stores the public key a signed challenge was verified
against, and a partial unique index makes "one physical box is one peer" a database rule rather than a
convention. Handles are unique among live peers in both the byte-exact and the case-folded form
(#677, #1015's pair), because the handle is the namespace root of every federated model id.

No data is written by this revision: the identity row is minted at boot and the peer rows are created
through the admin surface, so an upgraded database has both tables empty and routes nothing.

Revision ID: e4b7d2f9a1c6
Revises: c8e3a5f1d7b2
Create Date: 2026-12-28 11:00:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa
import sqlmodel

from buncha_ai.schema_migrations import (
    create_expression_index_if_missing,
    create_index_if_missing,
    create_table_if_missing,
    drop_index_if_present,
    drop_table_if_present,
)

revision = 'e4b7d2f9a1c6'
down_revision = 'c8e3a5f1d7b2'
branch_labels = None
depends_on = None


def upgrade() -> None:
    create_table_if_missing(
        'instanceidentity',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('instance_id', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column('public_key', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column('private_key_enc', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column('created_at', sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.Column('rotated_at', sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('instance_id'),
    )
    create_table_if_missing(
        'peer',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('owner_id', sa.Integer(), nullable=False),
        sa.Column('handle', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column('display_name', sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column('base_url', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column('state', sqlmodel.sql.sqltypes.AutoString(length=8), nullable=False),
        sa.Column('peering_code_hash', sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column('peering_code_expires_at', sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True),
        sa.Column('remote_instance_id', sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column('remote_public_key', sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column('verified_at', sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True),
        sa.Column('created_at', sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.Column('updated_at', sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True),
        sa.Column('deleted_at', sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True),
        sa.ForeignKeyConstraint(['owner_id'], ['user.id'], ),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('peering_code_hash'),
    )
    # The two reads this table exists to answer: the operator's peer list, and the name-guard check
    # that asks which live peers hold which handle before a new one is invited.
    create_index_if_missing('ix_peer_owner_id', 'peer', ['owner_id'])
    create_index_if_missing('ix_peer_deleted_at', 'peer', ['deleted_at'])
    # Active-scoped handle uniqueness (#677): byte-exact backstop, then the folded expression index
    # #1015 added for account names, which is the half a concurrent create actually needs.
    create_index_if_missing('ix_peer_handle_active', 'peer', ['handle'],
                            unique=True, partial_where='deleted_at IS NULL')
    create_expression_index_if_missing('ix_peer_handle_fold_active', 'peer', 'lower(handle)',
                                       unique=True, partial_where='deleted_at IS NULL')
    # One verified remote instance per live peer (#129 §2.1). NULL is distinct to a unique index, so
    # open invites coexist while no two verified peers may be the same box.
    create_index_if_missing('ix_peer_instance_active', 'peer', ['remote_instance_id'],
                            unique=True,
                            partial_where='deleted_at IS NULL AND remote_instance_id IS NOT NULL')


def downgrade() -> None:
    drop_index_if_present('ix_peer_instance_active', 'peer')
    drop_index_if_present('ix_peer_handle_fold_active', 'peer')
    drop_index_if_present('ix_peer_handle_active', 'peer')
    drop_index_if_present('ix_peer_deleted_at', 'peer')
    drop_index_if_present('ix_peer_owner_id', 'peer')
    drop_table_if_present('peer')
    drop_table_if_present('instanceidentity')
