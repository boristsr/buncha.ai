"""a refusal can say which depth bound spoke (#642)

Revision ID: e6a2b4c8d173
Revises: d8f3a1c6b2e9
Create Date: 2026-12-13 09:20:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa

from buncha_ai.schema_migrations import (
    add_columns_if_missing,
    drop_columns_if_present,
)

revision = 'e6a2b4c8d173'
down_revision = 'd8f3a1c6b2e9'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Two rules refuse `503 queue_full`, and the ledger could not tell them apart. `queue_global_depth`
    # refuses the whole fleet's line; #342's `queue_per_key_depth` refuses one credential's share of it.
    # #393 comment 13464 ruled the refusal **class** down to the one a client already knows, which is
    # right for the caller and leaves the operator with a single figure for two conditions — so on
    # #338's storm a fleet refusing 140,275 times on one throwaway key read, in Analytics and in
    # `routing_digest`, exactly like a fleet at 256 with every caller in it. The remedies are nothing
    # alike: one is a capacity decision, the other is that key's `waiting_bound` exception.
    #
    # A column rather than a second error class, for that reason: the class is the caller's contract and
    # was ruled, and widening it would split the refusal histogram the ruling exists to keep honest. The
    # raise site already knows which `if` fired (`routing/scheduler.py`'s two depth checks), so the fact
    # travels on the exception (`proxy/errors.QueueDepthRefusal`) and is written from that reading rather
    # than inferred from a message wording that no code may depend on.
    #
    # Only refusal rows carry it: #314's hop writes no refusal row when a later candidate takes the
    # request, so a served row has no bound to name, and which queue was deeper at a moment nobody
    # sampled is not something the router can assert (#66). No backfill either — a row written before
    # this release recorded nothing, which `routing_digest` reports as `unrecorded` rather than folding
    # into `fleet`. No index: the only reader groups a bounded set of refusal rows inside a window the
    # query is already filtered on.
    add_columns_if_missing('requestlog', [
        sa.Column('queue_bound', sa.String(length=16), nullable=True),
    ])


def downgrade() -> None:
    # Dropping the column removes the split, not the refusals: both bounds keep answering the one
    # `queue_full` class, and the digest's `queue_bounds` goes back to reading as an instrument the
    # router does not have. The bound each old refusal spoke is not recoverable, which is the honest
    # cost of a downgrade and why this is drop-column rather than null-out.
    drop_columns_if_present('requestlog', ['queue_bound'])
