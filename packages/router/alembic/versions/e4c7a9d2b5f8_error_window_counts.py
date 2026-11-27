"""the 1 h error window's counts (#491)

Two nullable integer columns on ``servermetrics``, sitting beside the ``error_rate_1h`` ratio they
were computed from.

The ratio has always been the row's answer to "how healthy is this machine", and for the dashboard it
still is. What it cannot do is rebuild the window it measured, which is the read #490's restart
reload needs: a lone float carries no denominator, so it cannot say whether it saw three failures of
ten requests or three hundred of a thousand, and it cannot say how much traffic has to arrive before
it is superseded. #490 therefore reloaded the three EWMAs and left this term cold, because
synthesising the outcomes behind a ratio would have been publishing a measurement nobody took — after
a deploy, a machine failing 30 % of its requests ranked as though nobody had ever watched it, and the
window took up to an hour of traffic to re-earn.

A count pair is the shape that survives honestly. It is the measurement itself — how many completions
were judged, how many failed — so the ratio is re-derivable, and after a restart the restored window
ages out at the rate it would have aged out at rather than persisting a full extra hour, which is
what `ServerRuntime.restore_error_window` does with the row's own timestamp.

Two columns rather than a JSON blob or a serialized window, because the window's stamps are
``time.monotonic()`` — process-relative by construction — so there is nothing timestamp-shaped worth
persisting, and a blob of dead stamps is the trap this revision is written to avoid. Only the counts
cross the restart boundary.

``NULL`` is "nothing was measured", never zero: an empty window and a clean hour are different answers
(#66). A non-null ``bad_1h`` of 0 *is* a measurement — this many completions were judged and none
failed — and that is exactly the case a restart should not throw away. No backfill: rows written
before this column cannot describe a window nobody counted, and the read treats their absence as the
cold start it was.

Revision ID: e4c7a9d2b5f8
Revises: d8e4b2a9c1f7
Create Date: 2026-11-28 09:30:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa

from llm_router.schema_migrations import (
    add_columns_if_missing,
    drop_columns_if_present,
)

revision = 'e4c7a9d2b5f8'
down_revision = 'd8e4b2a9c1f7'
branch_labels = None
depends_on = None


def upgrade() -> None:
    add_columns_if_missing('servermetrics', [
        sa.Column('ok_1h', sa.Integer(), nullable=True),
        sa.Column('bad_1h', sa.Integer(), nullable=True),
    ])


def downgrade() -> None:
    # Dropping these returns the error term to being cold after a restart, which is what it was
    # before this revision. Nothing measured is lost that the dashboard still reads: `error_rate_1h`
    # is untouched and keeps answering the ratio question for every row, new and old.
    drop_columns_if_present('servermetrics', ['ok_1h', 'bad_1h'])
