"""the capability matrix's route dimension (#197)

Adds ``server.route_matrix_json``: one JSON document holding, per routed surface the registry in
``proxy/route_matrix.py`` knows, a verdict of ``supported`` / ``unsupported`` / ``unmeasured``, beside
the signal names that reached each verdict, whether the battery ran with the server's stored engine key,
and when it ran.

The cadence and the ownership rule are #192's, copied deliberately. Discovery writes the column only on
a fingerprint cycle — registration, "Refresh models", a tunnel agent reconnect, an engine upgrade —
after inference-free probes (an ``OPTIONS`` reply and an empty-body ``POST`` the engine answers before it
resolves a model), so a steady server is probed once and no verdict moves on a health timer. There is no
TTL, and no admin field: the probe is the only writer, exactly as #239 made it the only writer of
``protocols_json``, because a hand-set verdict could only ever be overwritten by the next re-probe.

The dimension is called **routes**, not features, because the capability overlay (#64) already owns
per-model capability flags spelled ``embedding`` / ``image`` / ``audio`` on the same card — #233's
docstring is the distinction in the repo's own words: the overlay describes request shapes, "not which
HTTP routes an engine mounts".

``server_default='{}'`` backfills every existing server to *never probed*, which reads as unknown rather
than as "supports nothing" (#66's rule, #239's reasoning for protocols). No data migration is needed: the
first fingerprint cycle a server gets is what fills it. Routing does not read this column yet — #233's
in-process route-gap memory still decides dispatch — so the column is a durable finding and a card view
tonight, and the routing switch is its own ticket.

Revision ID: ab6d3f7c2e91
Revises: e3b7d1c9a4f2
Create Date: 2026-11-02 00:40:00

"""
from __future__ import annotations

import sqlalchemy as sa

from llm_router.schema_migrations import (
    add_column_if_missing,
    drop_column_if_present,
)

revision = 'ab6d3f7c2e91'
down_revision = 'e3b7d1c9a4f2'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # server_default backfills every existing server to "{}" — never probed — while the ORM supplies
    # the default for new rows, so the column stays NOT NULL with no ambiguity for either path.
    add_column_if_missing(
        'server', sa.Column('route_matrix_json', sa.Text(), nullable=False, server_default='{}')
    )


def downgrade() -> None:
    drop_column_if_present('server', 'route_matrix_json')
