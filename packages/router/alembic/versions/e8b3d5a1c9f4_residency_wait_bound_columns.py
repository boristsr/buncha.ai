"""what bounded a residency hold, and who was waiting for the pair (#446)

Revision ID: e8b3d5a1c9f4
Revises: d7a4c9f2e8b3
Create Date: 2026-11-29 23:10:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa

from llm_router.schema_migrations import (
    add_columns_if_missing,
    drop_columns_if_present,
)

revision = 'e8b3d5a1c9f4'
down_revision = 'd7a4c9f2e8b3'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # SPEC-H1's acting half (#446, ruled 2026-11-29): contention ends a residency hold. While another
    # conversation waits on the same (machine, model) pair, the owner's claim ends at the reply floor or
    # its grace, whichever comes first; with nobody else asking, the full slice still applies. The rule
    # cannot be read off, or checked, with the columns that exist today.
    #
    # `requestlog.residency_wait_bound` — which rule produced this row's wait: `turn`, `window`, `grace`,
    # or `hold-cap`. #441 removed the arithmetic that made every long hold the same length (a turn cost
    # estimated as a full re-prefill of the resident's chain), and #473 item 2 put the *ending* on the
    # row, but a reader still could not answer the question in between: a wait of 300 s says the caller
    # paid its ceiling and nothing about whether anything shorter was ever in front of it. `hold-cap` on
    # such a row is a pair the router cannot price — no measured turn, no live slice, nothing but the
    # starvation floor; `grace` on it means an operator set a grace past the ceiling. The invented figure
    # #446 removes was exactly what made those two indistinguishable, and this column is what makes its
    # absence auditable rather than assumed.
    #
    # `requestlog.residency_pair_waiters` — how many requests were standing for this same machine and
    # model that were neither this caller nor the pair's own owner. This is the count that turns a
    # cap-length hold from an alarm into a diagnosis, and it is the reason the ruling asked for the
    # mechanism at all: "22 of 101 holds reached the cap" reads the same either way, and only one of the
    # two readings means traffic was starved by a warm prefix. Both exclusions are what let the number
    # mean it: the owner's next turn is not contention with the owner, and counting the asker makes every
    # held row at least 1 and the instrument blind.
    #
    # NULL is not 0 (#66). NULL means residency never evaluated this arrival — the global switch off, a
    # server not flagged `residency_enabled`, a body with no conversation identity, or an answer that
    # never reached the contention question (nothing resident, a continuation, the resident below the
    # floor, over capacity). 0 is a real answer: this caller was alone behind the owner, so the full
    # slice applied. `residency_wait_bound` is NULL exactly where `residency_wait_ms` imposed no wait, so
    # the two can never contradict each other; `residency_pair_waiters` can be non-NULL on a row that
    # waited nothing, which is the shape of a door decline with a line behind it.
    #
    # No backfill and no index: a router that never applied the rule never made these evaluations, and
    # the reads that want them — Analytics' window scan and `scripts/queue_guard.py` SPEC-H1 — already
    # walk the ledger.
    add_columns_if_missing('requestlog', [
        sa.Column('residency_wait_bound', sa.String(), nullable=True),
        sa.Column('residency_pair_waiters', sa.Integer(), nullable=True),
    ])


def downgrade() -> None:
    # The rule stays behind `conv_residency_enabled`; a downgrade that left it holding callers while
    # removing what the holds were bounded by would reproduce the state #446 was written against — long
    # waits a reader could only guess at — so the columns go with the rule.
    drop_columns_if_present('requestlog', ['residency_wait_bound', 'residency_pair_waiters'])
