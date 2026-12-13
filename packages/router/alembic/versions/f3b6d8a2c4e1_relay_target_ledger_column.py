"""a route-level refusal can name the machine it was about (#752)

Revision ID: f3b6d8a2c4e1
Revises: e6a2b4c8d173
Create Date: 2026-12-13 12:40:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa

from buncha_ai.schema_migrations import (
    add_columns_if_missing,
    drop_columns_if_present,
)

revision = 'f3b6d8a2c4e1'
down_revision = 'e6a2b4c8d173'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # #670 gave the Responses-API state door (`GET`/`DELETE /v1/responses/{id}`, `POST …/cancel`) its
    # first refusal rows, and #133 makes those rows null-server: a refusal was the router's admission
    # decision, not a machine's fault, so it must not move a machine's error rate. Correct, and it left
    # this door's worst failure invisible per-machine — the chain names its machine, the route exists
    # only for that machine, and the failure is that the router could not reach it. The only place the
    # machine appeared was #650's `relay_transport_failure` line in stdout.
    #
    # #752's ruling (option 3, 2026-12-13) adds a per-server column for route-level failures and leaves
    # #133's rate untouched; option 2 — an attempt-shaped row with `server_id` set — was rejected
    # precisely because it would charge a machine a route that never routed. So the fact the column
    # records is not an attempt and cannot become one: it says "this machine was the subject of a route
    # that did not route, and it did not answer".
    #
    # A nullable column on the existing refusal row rather than a new row (the row is already written)
    # or a process counter (which would forget every window the router has not been up for, and could
    # not answer an absolute period). NULL on every other row, including every served row: this door
    # has no candidate walk, so nothing else resolves a machine without routing to it (#66 — absence is
    # not a value, and no old row is backfilled into a claim nobody made).
    #
    # No index. The only reader groups these rows inside a window the query already filters on `ts`,
    # so `ix_requestlog_ts` bounds the scan, and an index on the table written for every request is the
    # write tax #603's ruling declined to pay for a reporting read.
    add_columns_if_missing('requestlog', [
        sa.Column('relay_server_id', sa.Integer(), nullable=True),
    ])


def downgrade() -> None:
    # Dropping the column removes the per-server view of these failures, not the failures: the refusal
    # rows stay (null-server, `upstream_error` / `server_misconfigured` / `sticky_target_unavailable`),
    # the census keeps counting them, and #650's log line still names the machine. Which machine each
    # old refusal was about is not recoverable from anything else, which is the honest cost of a
    # downgrade — the column falls back to reading as the instrument this router does not have.
    drop_columns_if_present('requestlog', ['relay_server_id'])
