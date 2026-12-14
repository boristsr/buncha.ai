"""the residency reply minimum keeps its value under its new name (#668)

`conv_residency_slice_floor_replies` is now `conv_residency_min_replies`. #664 retired the slice's
other half (`conv_residency_slice_replies`), so "slice floor" named one of a pair that no longer
exists and the Settings page asked a reader what the floor was the floor *of*. The maintainer's ruling
of 2026-12-14 (comment 24593 on #668) chose the new name and ruled, differently from a withdrawal,
that **the stored value carries across**: read the old key, write the new key, log that it moved.
#390's retire-and-log-and-drop is correct only where a value has stopped meaning something — true of
`conv_residency_slice_replies` in #664, false here, where the number still bounds a run — so dropping
it would silently discard an override somebody chose.

So the row is renamed in place and its JSON is never rewritten: an operator who raised the minimum to
6 replies boots on 6, not on 3. Where both rows exist the new name wins and the retired row is
dropped, the same precedence `settings_runtime.load_runtime_settings` applies when it folds a row that
survived — an override saved under the current name has already answered the question, and the retired
row must not answer it again underneath the operator who wrote it.

Environment variables are not touched here, because a migration cannot see a process's environment:
`BUNCHA_AI_CONV_RESIDENCY_SLICE_FLOOR_REPLIES` is folded into the live field by `config.get_settings`,
and the boot line `settings_runtime` writes names the rename. That fold is also what catches a database
restored from a backup taken before this revision ran.

Downgrade renames the row back and drops the new-name row when an old-name row is waiting for it,
which is the state a rollback to a build that still reads the retired name needs.

Revision ID: a6c1e4f8b2d7
Revises: f7a2c5d8e3b1
Create Date: 2026-12-14 11:30:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from buncha_ai.schema_migrations import SKIP_PREFIX, table_exists

revision = 'a6c1e4f8b2d7'
down_revision = 'f7a2c5d8e3b1'
branch_labels = None
depends_on = None

OLD_KEY = "conv_residency_slice_floor_replies"
NEW_KEY = "conv_residency_min_replies"


def _keys(bind) -> set[str]:
    return {str(row[0]) for row in bind.execute(sa.text("SELECT key FROM setting")).fetchall()}


def _rename(bind, from_key: str, to_key: str) -> None:
    """Move one settings row, newest spelling winning when both exist.

    The value is copied by the database rather than by Python, so the JSON an operator saved — the
    exact text the write path stored — is what lands under the new name.

    No DDL is here, so there is nothing for #257's create/add helpers to guard. What applies is
    the same discipline one step down: the step checks the object it writes to exists, and says on
    the helpers' own skip line when it does not, rather than dying on SQL against a file whose
    schema `create_all` had only half brought forward.
    """
    if not table_exists("setting"):
        print(f"{SKIP_PREFIX} settings row {from_key} -> {to_key}: table `setting` is absent")
        return
    keys = _keys(bind)
    if from_key not in keys:
        return
    if to_key in keys:
        # Both spellings carry an override. The live one is the new name: it was written by a build
        # that knows the current key, and the retired row is what its boot line already promised to
        # stop honouring. Keeping both would leave one question with two answers on one page.
        bind.execute(sa.text("DELETE FROM setting WHERE key = :k"), {"k": from_key})
        print(f"[#668] dropped the retired settings row {from_key}: {to_key} already held an override")
        return
    bind.execute(sa.text("UPDATE setting SET key = :to WHERE key = :from_key"),
                 {"to": to_key, "from_key": from_key})
    print(f"[#668] settings row {from_key} -> {to_key}; the stored value carries over unchanged")


def upgrade() -> None:
    _rename(op.get_bind(), OLD_KEY, NEW_KEY)


def downgrade() -> None:
    _rename(op.get_bind(), NEW_KEY, OLD_KEY)
