"""a model row can say which thinking levels it takes, and who said so (#502)

Revision ID: b7e2c4a9d135
Revises: fb3c8d2a6e41
Create Date: 2026-12-10 15:40:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa

from buncha_ai.schema_migrations import (
    add_columns_if_missing,
    drop_columns_if_present,
)

revision = 'b7e2c4a9d135'
down_revision = 'fb3c8d2a6e41'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The fact this adds is a list, and the repo had nowhere to put a list about a model. #501 made
    # `chat_template_caps` readable off an engine — llama.cpp has served the levels a template renders
    # distinctly since #31271, in order, plus the candidates it raises on — and its commit deliberately
    # stopped at discovery with a comment at the stop point, because the two existing homes were both
    # wrong: `capabilities_json` is a boolean map that `parse_flags` / `validate_flags` / `merge_views`
    # all assume (`capabilities.py` drops non-bools on read and refuses them on write), and `meta_json`
    # is the engine's own entry stored verbatim and rewritten every cycle, so a derived fact in it would
    # not survive the next health check and would stop being the router's statement.
    #
    # So the answer arrives with its provenance in the same blob, `source` being `engine-read` or
    # `declared`, because precedence is the other half of the fact. The engine endpoint exists on two
    # families; `apoc`, oMLX and most hosted engines advertise nothing at all, so an operator's
    # declaration is the path that works today, and #64's rule says that declaration outranks the read.
    # One column with `source` inside it keeps the two from having to be reconciled by a reader, which is
    # what a picker showing an engine menu an operator overrode would otherwise have to do.
    #
    # `default` is stored even though `params_json` already carries a `reasoning_effort` default, and the
    # two are different facts: that one is the value to inject into a request that left the field unset
    # (#150), this one is the level the template itself reports as its default. They may legitimately
    # differ, and discovery never touches `params_json`, so nothing here can overwrite the injected value.
    #
    # Levels are per model row, not per server, because a Strata box swaps its resident model and rewrites
    # its effort table with the family — Qwen takes `xhigh/medium/low`, Hy4-Flash clamps everything,
    # Inkling-2-Mini has no thinking. `single_model_mode` hosts make that the common case rather than the
    # exotic one.
    #
    # No backfill: an empty blob means *unknown*, which is what every one of these rows actually meant
    # before this column existed, and #502's own rule is that absent is never *none*. No index: the reads
    # that want this are a model card and a picker resolving one row, both already keyed by server and
    # model id, and "which of my models take `xhigh`?` was judged not to be a question worth a table for
    # (the RouteVerdict precedent), so it is a scan if it is ever asked.
    add_columns_if_missing('servermodel', [
        sa.Column('reasoning_levels_json', sa.Text(), nullable=False, server_default='{}'),
    ])


def downgrade() -> None:
    # Dropping this removes the menu, not the mechanism: the engine read (#501) keeps running and keeps
    # stopping at discovery, and a picker goes back to offering whatever `params_json` names. Declared
    # levels are lost with the column, which is the honest cost of a downgrade and the reason this is
    # drop-column rather than null-out.
    drop_columns_if_present('servermodel', ['reasoning_levels_json'])
