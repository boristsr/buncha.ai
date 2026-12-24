"""#303: `docs/settings.md` is the exhaustive settings record, and it cannot go stale.

#108's answer was that every settings field must be documented somewhere, and only operator-facing
documentation may leave a hidden one out — so the reference is the "somewhere" for the 24 boot-only
fields and for the 20 runtime keys no guide names. Its shape is comment 8096's: structure generated
from the registry, meaning authored once in `settings_catalog`. These tests check both halves — the
file against what the generator produces right now, and the row content against what the code
actually is — so a field added without a catalogue entry, a tier changed, or a hand-edit of a
generated row fails here instead of leaving a guide that lies about a default.

The broader documentation-currency census — every boot-only field appearing in `docs/deployment.md`'s
environment table, and every name in `.env.example` resolving to a real field — is #291's guard, and
deliberately not asserted here: #291 is still waiting on its release gate, and it needs this file to
exist before it can be written at all. What #303 does assert is the two gaps it was filed to close:
`BUNCHA_AI_BACKOFF_MAX_S` is named by the environment table, and the seven boot settings the starter
file was missing are in `.env.example`.
"""
from __future__ import annotations

import os
from pathlib import Path

from buncha_ai import settings_catalog
from buncha_ai.config import Settings
from buncha_ai.settings_runtime import RETIRED_SETTING_NAMES, RUNTIME_SETTINGS, env_var_name

REPO = Path(__file__).resolve().parents[1]
REFERENCE = REPO / "docs" / "settings.md"
DEPLOYMENT = REPO / "docs" / "deployment.md"
ENV_EXAMPLE = REPO / ".env.example"


def _generated_block(text: str) -> str:
    """Exactly what the generator produced, sliced out of the document.

    The prose above and below the tables is authored markdown and is meant to be edited by hand; the
    block between the markers is not. Comparing the block rather than the file keeps that distinction
    enforceable — an operator can rewrite the introduction without tripping this, and cannot retype a
    row.
    """
    start = text.index(settings_catalog.REFERENCE_MARKER)
    end = text.index(settings_catalog.REFERENCE_END) + len(settings_catalog.REFERENCE_END)
    return text[start:end]


def test_the_documented_tables_are_what_the_generator_produces():
    """The reference is generated, so the file has to equal the output — including the row order."""
    text = REFERENCE.read_text(encoding="utf-8")
    assert _generated_block(text) == settings_catalog.render_reference(), (
        "docs/settings.md was edited by hand, or the catalogue changed without regenerating it. "
        "Fix the catalogue (or config.Settings), then re-render the tables."
    )


def test_the_reference_names_every_settings_field_once():
    """Completeness, checked on the rendered rows rather than on the generator."""
    text = REFERENCE.read_text(encoding="utf-8")
    rows = [line for line in _generated_block(text).split("\n")
            if line.startswith("| `") and not line.startswith("| Setting")]
    assert len(rows) == len(Settings.model_fields) == 151, len(rows)

    for key in Settings.model_fields:
        assert f"| `{key}` |" in text, f"{key} has no row"
        assert env_var_name(key) in text, f"{key} has no environment spelling"

    # One row each: a duplicated key would make the table count more settings than exist.
    for key in Settings.model_fields:
        assert sum(1 for line in rows if line.startswith(f"| `{key}` |")) == 1, key


def test_the_reference_says_which_tier_each_field_is():
    """The tier column is the answer #108 was really asking for: where a key is changed.

    Runtime keys name the card (naming the card's Advanced section when #251 demoted them and #1124
    moved the tier into the cards), boot-only keys say
    restart, and the two derived flags say nothing is settable. A row that claims a control for a
    boot-only field, or an env-only row for a runtime key, is the mistake an operator acts on.
    """
    rows = {row["key"]: row for row in settings_catalog.reference_rows()}
    for key in RUNTIME_SETTINGS:
        assert rows[key]["where"].startswith("Settings page — "), key
    for key in set(Settings.model_fields) - set(RUNTIME_SETTINGS):
        assert rows[key]["where"] == "Boot environment only" or key in settings_catalog.DERIVED_FLAGS, key
    for key in settings_catalog.DERIVED_FLAGS:
        assert rows[key]["where"] == "Derived at startup — nothing to set", key
        assert rows[key]["note"] == "startup state", key

    text = REFERENCE.read_text(encoding="utf-8")
    assert f"## Runtime-editable settings ({len(RUNTIME_SETTINGS)})" in text
    boot = len(Settings.model_fields) - len(RUNTIME_SETTINGS)
    assert f"## Boot-only settings ({boot})" in text
    # #106's signposts, restated in the operator-facing guide. Derived here rather than retyped: a
    # literal count is the drift this test exists to catch, and #352's two fields moved it again.
    assert f"**{len(RUNTIME_SETTINGS)} are runtime-editable**" in text
    assert f"**{boot} are boot-only**" in text
    assert DEPLOYMENT.read_text(encoding="utf-8").count(
        f"Of the {len(Settings.model_fields)} settings fields") == 1


def test_the_tuning_keys_are_marked_and_not_invited():
    """#303's wording rule: the 21 internals are named as deliberate defaults, never as tuning tips.

    They are settable, so hiding them would make the registry unreadable; naming them as things to
    adjust is the other failure, because several of these constants degrade routing when moved. The
    marker is the middle answer, and the test pins both that it is on exactly those rows and that no
    row tells the reader to change one.
    """
    rows = {row["key"]: row for row in settings_catalog.reference_rows()}
    assert len(settings_catalog.TUNING_DEFAULTS) == 21
    for key in settings_catalog.TUNING_DEFAULTS:
        assert rows[key]["note"] == "deliberate default", key
        assert key in RUNTIME_SETTINGS, key
    for key, row in rows.items():
        if key not in settings_catalog.TUNING_DEFAULTS and key not in settings_catalog.DERIVED_FLAGS:
            assert row["note"] == "", key
    text = REFERENCE.read_text(encoding="utf-8")
    assert "deliberate default" in text
    for phrasing in ("tune this", "raise this", "increase this", "adjust these"):
        assert phrasing not in text.lower(), phrasing


def test_no_meaning_line_breaks_a_table_row():
    """One meaning per row, and it must survive being printed inside a markdown table.

    A `|` in a meaning would silently split a row into extra columns and shift every later cell —
    the failure a reader sees as a garbled table and a reviewer sees in a diff too late. Tooltips are
    not affected by it, which is why this is checked here rather than in the catalogue's own tests.
    """
    for key, meaning in settings_catalog.SETTING_MEANINGS.items():
        assert "|" not in meaning, key
        assert "\n" not in meaning, key


def test_the_environment_table_names_the_gap_it_used_to_have():
    """`BUNCHA_AI_BACKOFF_MAX_S` was the only boot-only setting no guide named (#303's census).

    It was covered by a row that abbreviated the name to `_MAX_S`, which reads fine to a person and
    fails a text search — so the row now spells both variables. Asserting the literal name is the
    point: the abbreviation is exactly how a setting ends up undocumented.
    """
    deployment = DEPLOYMENT.read_text(encoding="utf-8")
    assert "BUNCHA_AI_BACKOFF_MAX_S" in deployment
    assert "BUNCHA_AI_BACKOFF_BASE_S" in deployment
    assert "`BUNCHA_AI_BACKOFF_BASE_S` / `_MAX_S`" not in deployment


def test_the_guide_states_which_surface_owns_which_key():
    """The ownership rule, in prose, where the field-count sentence is made.

    deployment.md says "Of the 116 settings fields, 93 are runtime-editable", which reads like a
    promise that its own environment table covers the other 23. It does not, and never should: the
    table is the operator-facing half. The paragraph now says so and points at the reference, so a
    reader who cannot find a key here knows where to look.
    """
    deployment = DEPLOYMENT.read_text(encoding="utf-8")
    assert "settings.md" in deployment, "deployment.md does not point at the exhaustive reference"
    assert "A key absent from this table is documented in the reference" in deployment


def test_the_starter_file_gained_the_boot_settings_it_was_missing():
    """The seven boot settings `.env.example` did not name (#303's measured gap).

    Secrets stay out of the starter file on purpose, and the runtime keys that nobody sets by hand
    stay out too; these seven are boot-only, non-secret, and things a deployment does choose. The
    names are asserted literally for the same reason as above — a commented line that abbreviates a
    variable is a variable nobody can copy.
    """
    env = ENV_EXAMPLE.read_text(encoding="utf-8")
    missing = [
        "BUNCHA_AI_APP_NAME", "BUNCHA_AI_NOTIFY_QUEUE_MAX", "BUNCHA_AI_BACKOFF_BASE_S",
        "BUNCHA_AI_EMAIL_CHECK_DELIVERABILITY", "BUNCHA_AI_LAST_USED_MODEL_TTL_S",
        "BUNCHA_AI_ENGINE_KEY_MIGRATE_INTERVAL_S", "BUNCHA_AI_BACKOFF_MAX_S",
    ]
    for name in missing:
        assert name in env, name
        assert f"# {name}=" in env, f"{name} is named but not shown as a commented default"
    # The seven are real fields, and boot-only: a starter file must not offer to set what the page
    # already owns, and must not invent a variable the code never reads.
    for name in missing:
        key = name[len("BUNCHA_AI_"):].lower()
        assert key in Settings.model_fields, name
        assert key not in RUNTIME_SETTINGS, f"{name} is runtime-editable; the page owns it"


def test_the_reference_is_linked_from_the_development_guide():
    """A document nobody is pointed at is a document nobody reads.

    `docs/development.md`'s repository map lists the guides; the reference belongs in that list the
    same way `deployment.md` does, since it is the file to open when a settings key is in question.
    """
    development = (REPO / "docs" / "development.md").read_text(encoding="utf-8")
    assert "settings.md" in development
    assert os.path.exists(REFERENCE)


RETIRED_HEADING = "## Names that used to be settings"


def test_a_withdrawn_setting_name_is_answered_in_the_reference():
    """#720: someone who remembers a control lands on what replaced it, not on an empty search.

    The maintainer asked what the **Fleet-wide queue order** switch did. The honest answer is that it
    no longer exists — #494 retired it with the two award orders it chose between — and the code says
    so properly: no field, no control, `PUT /admin/api/v1/settings` answers `Unknown setting`, and a
    stored row on the old name is read at boot and logged rather than dropped in silence. What the
    question could not find was a *document*. This reference is the file whose stated job is to be
    exhaustive about settings, and a name it never mentions reads as one that never existed, so a
    retired name has to be recorded here with what answers for it now.

    Two kinds, and the guard separates them, because a test that only grepped the file would pass on
    the rename row alone:

    * A name with **no field behind it** appears nowhere in the generated tables — its only record is
      the retired section below them, so a future retirement that skips that table is what this fails.
    * A **renamed** name keeps its generated row, because its field still exists and still folds a
      stored value. Listing it in the retired table as well would make the file say twice, in two
      shapes, about one key.

    Each row must also name its successor and the boot event, not merely say "removed": the question
    asked what the thing *did*, and a table that stops at its absence answers nothing. The event names
    are read out of `settings_runtime` rather than retyped, so a log rename moves this test instead of
    leaving a guide describing a line the router no longer writes.
    """
    text = REFERENCE.read_text(encoding="utf-8")
    assert RETIRED_HEADING in text
    section = text[text.index(RETIRED_HEADING):]

    not_fields = sorted(n for n in RETIRED_SETTING_NAMES if n not in Settings.model_fields)
    assert not_fields, "no withdrawn setting name to record — check RETIRED_SETTING_NAMES"
    for name in not_fields:
        assert f"| `{name}` |" in section, f"{name} is retired and the reference does not say so"

    renamed = [n for n in RETIRED_SETTING_NAMES if n in Settings.model_fields]
    assert renamed, "the renamed quiet period is expected to still be a field"
    for name in renamed:
        assert f"| `{name}` |" in _generated_block(text), f"{name} lost its generated row"
        assert f"| `{name}` |" not in section, f"{name} is a field and belongs in the tables above"

    for successor in ("queue_per_key_depth", "conv_residency_min_replies", "one-rung ladder"):
        assert successor in section, f"the retired section does not say what answers with {successor}"

    runtime = (REPO / "packages" / "router" / "src" / "buncha_ai" / "settings_runtime.py").read_text(
        encoding="utf-8")
    for event in ("setting_retired", "setting_name_retired"):
        assert f'"{event}"' in runtime, f"{event} is no longer an event this router logs"
        assert f"`{event}`" in section, f"the retired section does not name the boot line {event}"
