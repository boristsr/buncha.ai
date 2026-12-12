"""a residency hold records whether the caller owned the box it was asked about (#765)

Revision ID: c4e7a1b9d5f2
Revises: b7d4e2a9c158
Create Date: 2026-12-13 14:20:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa

from buncha_ai.schema_migrations import (
    add_columns_if_missing,
    drop_columns_if_present,
)

revision = 'c4e7a1b9d5f2'
down_revision = 'b7d4e2a9c158'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # #632 built the cap #570 ruled: at most `conv_residency_borrower_cap_s` (20 s) of total waiting may
    # be spent keeping a machine's **own owner** out of it while a *different* account's warm conversation
    # holds the pair. #569 then added the two holder relations so the population could be counted. It
    # cannot be, and this revision is the reason written down rather than discovered again.
    #
    # The cap's predicate reads three facts (`_borrower_left_ms`): the caller owns the machine the
    # residency question was asked about, the holder is not the caller's account, and the holder is not
    # that machine's owner. The ledger had the last two and neither of the first. Reading it as though
    # `residency_holder_owns_asked is False` were the population — which this project's own reference and
    # the #569 revision comment both said — is wrong in one direction only: it is also False when a
    # stranger waits behind *another stranger* on somebody else's box, a pair the ruling leaves explicitly
    # unchanged. So the column over-counts, and the over-count is invisible.
    #
    # The near-substitute people reach for is `caller_is_owner` (#471). It is derived from the row's
    # account against the **serving** machine's owner, and since #531/#532 a request can pay a residency
    # hold against one machine and be granted a slot on another — `residency_asked_server_id` exists
    # precisely because those differ, and `docs/routing.md` measures 63 of 136 held rows on a 24 h live
    # read where neither residency id equalled `server_id`. So the substitute answers nothing for the
    # rows that matter most: the ones where the seconds were spent on a box that never served.
    #
    # `requestlog.residency_caller_owns_asked` is that first fact, recorded at the evaluation like the
    # other two. A relation, not an account id, inheriting #471's ruling rather than relitigating it:
    # #206 keeps a server's `owner_id` from every viewer who is not its owner, the ledger listing is read
    # by grantees, and a column naming the caller's account would make every residency read a disclosure
    # for no extra reading power. It is computed from the caller and the box rather than from the holder,
    # so a row residency declined for want of a resident can still say whose machine it was asked about.
    #
    # NULL is "not known" and is not collapsed into False (#66): a keyless request under #208 has no
    # account, and a machine with no readable owner — one deleted after the row, which is why these are
    # bare ids — cannot be classified either way. With this column present the capped population becomes
    # three relations read together, so a window can report how often the cap was *in play* as well as
    # how often it ended a wait: the 7-day live read this ticket was opened from had 11,333 holds, 1,357
    # where the holder was not the box's owner, 103 of those also behind a different account, 42 waits the
    # cap ended, and nothing that could be classified either way.
    #
    # No backfill: a row written before this revision was not evaluated with the caller's ownership
    # recorded, and deriving it after the fact would reconstruct the exact figure this column exists to
    # stop people reconstructing. No index either — the only reader is the window scan
    # `scripts/queue_guard.py` already makes, and a boolean is not selective enough to earn a table.
    add_columns_if_missing('requestlog', [
        sa.Column('residency_caller_owns_asked', sa.Boolean(), nullable=True),
    ])


def downgrade() -> None:
    # Removing it returns #632's population to being unmeasurable — the cap keeps working exactly as
    # ruled, and only the ability to say how often it applied is lost. Nothing is null-filled first: a
    # column that can only be read forward has no honest blank.
    drop_columns_if_present('requestlog', ['residency_caller_owns_asked'])
