"""a #314 hop names the machine it hopped past (#609)

Revision ID: fb3c8d2a6e41
Revises: c9d5e7b1a3f6
Create Date: 2026-12-09 09:20:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa

from buncha_ai.schema_migrations import (
    add_columns_if_missing,
    drop_columns_if_present,
)

revision = 'fb3c8d2a6e41'
down_revision = 'c9d5e7b1a3f6'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # #314 made a full queue a hop rather than an answer, and #341 gave the *refusal* its note. The
    # request that hopped and was then served left nothing behind: `proxy/router.py` accumulates the
    # skipped names in `queue_full_skipped` and reads them only on the terminal path, to build the
    # `503` that says every candidate was full. So the row of a request the hop **saved** is
    # indistinguishable from the row of one that never tried the full machine — no column, no
    # structured line, `admission_note` NULL because a served row has no refusal to explain.
    #
    # That is why #587's hop witness (`tests/test_queue_full_hop.py`) had to prove the hop from the
    # refusing engine's own `asked_on` log plus a control ask that could not hop, and why
    # `scripts/queue_guard.py` cannot report a hop rate against a live fleet at all: the hop is the
    # only routing decision of its size this ledger cannot count.
    #
    # `requestlog.queue_full_skipped_ids` is that missing fact on the row the hop produced: the
    # `server_id`s this request's candidate walk was refused at with `queue_full` and then walked past,
    # in the order #341's note renders them, so the same admission writes the same string. Its presence
    # answers "how often does the hop save a request"; its contents answer "which machines are callers
    # being refused at". #341's own discipline is kept: ids, never names, because a machine another
    # account may not see is not this row's to name (#206 masks it on a foreign row for exactly that
    # reason).
    #
    # A hop costs the caller something this column cannot say, and the ticket says so rather than
    # implying otherwise: `queue_wait_ms` on the row is the wait at the machine that **took** the
    # request, so the failed admission at the other machine has no price here. #609 records that limit
    # instead of inventing a number for it.
    #
    # No backfill and no index: a router that never hopped made no record, and the read that wants
    # these is the window scan over the ledger `scripts/queue_guard.py` already makes.
    add_columns_if_missing('requestlog', [
        sa.Column('queue_full_skipped_ids', sa.String(length=64), nullable=True),
    ])


def downgrade() -> None:
    # Dropping this removes the measurement, not the mechanism: #314's hop stays exactly as shipped,
    # and a request that hopped becomes unidentifiable in the ledger again. The rows survive both ways.
    drop_columns_if_present('requestlog', ['queue_full_skipped_ids'])
