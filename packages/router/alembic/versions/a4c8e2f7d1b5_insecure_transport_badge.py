"""plain HTTP to a public engine becomes a stored verdict (#284)

Adds ``server.insecure_transport``: a direct-mode row whose ``engine_url`` is not ``https`` and whose
host resolves outside the private/loopback tier carries prompts, answers and, when set, the engine's
API key in the clear on the public internet. That is an acceptable configuration for a deployment that
terminates TLS on its own leg, so the router warns rather than refuses — and the warning has to be
readable without a DNS lookup on every page render, which is why the verdict is stored at save time
instead of recomputed from the URL.

``server_default`` backfills every existing row to False, then the rows that *can* be classified
without DNS are badged here: a direct row whose host is a literal public address. A host written as a
name cannot be classified in a migration — that needs the resolver the save-time guard owns, and a
migration must not reach the network — so those rows keep False and are badged by their next save of
``engine_url``. Tunnel rows are excluded: their ``engine_url`` is what the agent dials locally (#283).

No behaviour rides on the column: routing, health and sharing read nothing from it.

Revision ID: a4c8e2f7d1b5
Revises: fa7b2c9e4d15
Create Date: 2026-10-31 21:00:00.000000

"""
from __future__ import annotations

import ipaddress
from urllib.parse import urlparse

import sqlalchemy as sa
from alembic import op

revision = 'a4c8e2f7d1b5'
down_revision = 'fa7b2c9e4d15'
branch_labels = None
depends_on = None


def _plain_http_to_public_literal(url: str) -> bool:
    """True when the URL is plain HTTP to a host written as a literal public address.

    The same tier test the guard uses (`proxy/ssrf.py`): private and loopback answers are not warned
    about, because dialing your own machine or LAN over HTTP is what this router exists for. A host
    that is not an IP literal returns False rather than guessing — resolving it is the guard's job at
    save time, not a migration's.
    """
    parsed = urlparse(url)
    if parsed.scheme != "http" or not parsed.hostname:
        return False
    try:
        ip = ipaddress.ip_address(parsed.hostname)
    except ValueError:
        return False
    return not (ip.is_private or ip.is_loopback)


def upgrade() -> None:
    # server_default backfills every existing row to False (the #139 / #98 precedent), so the column
    # is NOT NULL with no ambiguity between the migration's rows and the ORM's new ones.
    with op.batch_alter_table('server') as batch_op:
        batch_op.add_column(
            sa.Column('insecure_transport', sa.Boolean(), nullable=False, server_default='0')
        )

    conn = op.get_bind()
    direct = conn.execute(
        sa.text("SELECT id, engine_url FROM server WHERE connect_mode = 'direct' AND deleted_at IS NULL")
    ).fetchall()
    for server_id, engine_url in direct:
        if engine_url and _plain_http_to_public_literal(str(engine_url)):
            conn.execute(
                sa.text("UPDATE server SET insecure_transport = 1 WHERE id = :id"), {"id": server_id}
            )


def downgrade() -> None:
    with op.batch_alter_table('server') as batch_op:
        batch_op.drop_column('insecure_transport')
