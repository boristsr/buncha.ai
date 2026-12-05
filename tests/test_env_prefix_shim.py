"""The retired environment prefix (#579): readable for exactly one deploy, and nowhere else.

The rename moved the prefix every setting variable starts with. pydantic-settings ignores a variable
whose name no field reads, so a prefix rename with no bridge would boot a live instance on defaults and
lose everything its operator ever tuned — the same silent loss #478 and #247 guard against for a single
renamed field, at full scale. The bridge is two sources in `Settings.settings_customise_sources`, ranked
below every live source, plus a startup line per name still set.

This file is the half of the pair #584 flips. Here it asserts the retired names **are** read; when the
swap (#581) is done and #584 lands, the same tests assert they are **inert**, so a shim left behind is a
red test rather than a forgotten one. The guards at the end — no interface surface, catalog, or Python
file outside the shim names the retired spelling — are what keep #585's audit at zero afterwards.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from structlog.testing import capture_logs

from llm_router.config import (
    ENV_PREFIX,
    LEGACY_ENV_PREFIX,
    RetiredEnvName,
    Settings,
    retired_env_names,
)
from llm_router.main import log_env_prefix_retired

REPO = Path(__file__).resolve().parents[1]
LIVE = "BUNCHA_AI_"
RETIRED = "LLM_ROUTER_"

# The catalog pipeline's output, and the three root documents that are records rather than instructions
# — #586 is deciding whether a transcript of commands actually typed keeps its spelling. `docs/**`,
# `.env.example`, the deploy files, and every Python source are held to the rule; these are named here
# so the exception is on the record rather than discovered by a reader of the audit.
HISTORY_FILES = {
    REPO / "throughput test.md",
}


def _env_var(field: str, prefix: str = RETIRED) -> str:
    """The variable name a given field is read from under a given prefix."""
    return f"{prefix}{field.upper()}"


# --------------------------------------------------------------------------- the two prefixes ---------

def test_the_settings_prefix_is_the_renamed_one():
    """Everything the app reads goes through `ENV_PREFIX`; the retired spelling is a separate constant."""
    assert ENV_PREFIX == LIVE
    assert LEGACY_ENV_PREFIX == RETIRED
    assert Settings.model_config["env_prefix"] == ENV_PREFIX


def test_the_retired_prefix_is_hard_coded_in_the_shim_alone():
    """A leftover call site is the failure mode this guards, and it is invisible when it happens.

    Every name this product reads is built from `ENV_PREFIX` or written in a file an operator edits, so
    a Python file outside the shim that spells the retired prefix out loud is code still asking for the
    old name — the shape #584 is meant to delete. `throughput test.md` is prose about a past run and is
    listed as a known exception above; this guard is about code.
    """
    offenders: list[Path] = []
    for root in ("packages", "scripts", "tests"):
        for path in (REPO / root).rglob("*.py"):
            if "__pycache__" in path.parts or ".venv" in path.parts:
                continue
            if RETIRED in path.read_text(encoding="utf-8"):
                offenders.append(path)
    allowed = {
        REPO / "packages/router/src/llm_router/config.py",  # LEGACY_ENV_PREFIX, the two sources, the report
        Path(__file__).resolve(),  # this file, which has to name the old spelling to test it
    }
    assert set(offenders) == allowed, offenders


def test_no_interface_surface_names_the_retired_prefix():
    """The old spelling is a bridge, not a documented interface.

    A name that appears in a template, a catalog description, `.env.example`, a deploy file, or a guide
    is a name an operator will go on using, and the one-deploy window then means nothing. This is the
    mechanical form of the rule #579 was scoped with: docs never present the retired names as supported.
    """
    surfaces = [
        *(REPO / "packages/router/src/llm_router/templates").rglob("*.html"),
        *sorted((REPO / "docs").rglob("*.md")),
        REPO / "README.md",
        REPO / "AGENTS.md",
        REPO / ".env.example",
        REPO / "docker-compose.yml",
        REPO / "docker-entrypoint.sh",
        *sorted(REPO.glob("Dockerfile*")),
        *sorted((REPO / "deploy").rglob("*")),
        *sorted((REPO / ".github/workflows").rglob("*.yml")),
        *sorted((REPO / ".opencode/skills").rglob("*.md")),
        *sorted((REPO / "scripts").rglob("*.md")),
        REPO / "Makefile",
    ]
    for path in surfaces:
        if not path.is_file() or path in HISTORY_FILES:
            continue
        for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            assert RETIRED not in line, f"{path.relative_to(REPO)}:{line_number}: {line.strip()}"


# --------------------------------------------------------------------------- the fold itself ----------

def test_a_retired_name_still_reaches_its_field(tmp_path, monkeypatch):
    """The point of the shim: an upgrade that still sets the old name boots on the tuned value."""
    monkeypatch.chdir(tmp_path)  # no `.env` in play
    monkeypatch.setenv(_env_var("queue_per_key_depth"), "19")
    assert Settings().queue_per_key_depth == 19


def test_a_retired_name_in_the_env_file_is_read_too(tmp_path, monkeypatch):
    """The container path is not the only one: a Coolify host or a dev box configures a `.env` file.

    `Settings` reads `.env` through its own dotenv source with the live prefix, so a legacy line there
    is invisible to it — which is why the shim adds a dotenv source as well as an environment source.
    `conftest` blanks `env_file` to keep the suite hermetic, so this test puts it back.
    """
    monkeypatch.chdir(tmp_path)
    monkeypatch.setitem(Settings.model_config, "env_file", ".env")
    (tmp_path / ".env").write_text(f"{_env_var('notify_gotify_priority')}=2\n", encoding="utf-8")
    assert Settings().notify_gotify_priority == 2


def test_the_live_name_beats_the_retired_one_from_the_environment(tmp_path, monkeypatch):
    """Migrating one variable at a time is safe: the moved value wins, never the leftover label."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(_env_var("queue_per_key_depth"), "19")
    monkeypatch.setenv(_env_var("queue_per_key_depth", LIVE), "41")
    assert Settings().queue_per_key_depth == 41


def test_the_live_name_beats_the_retired_one_across_sources(tmp_path, monkeypatch):
    """A live name in `.env` outranks a retired name in the environment, and that is deliberate.

    pydantic-settings normally ranks the environment above the dotenv file, so a retired environment
    variable would otherwise outrank a live `.env` line. Ranking the two retired sources last (#579)
    removes that: once a value has been written under the new name, nothing under the old one can move
    it back, whatever file each one happens to sit in.
    """
    monkeypatch.chdir(tmp_path)
    monkeypatch.setitem(Settings.model_config, "env_file", ".env")
    monkeypatch.setenv(_env_var("queue_per_key_depth"), "19")
    (tmp_path / ".env").write_text(f"{_env_var('queue_per_key_depth', LIVE)}=41\n", encoding="utf-8")
    assert Settings().queue_per_key_depth == 41


def test_a_retired_name_parses_the_way_the_live_name_parses(tmp_path, monkeypatch):
    """The added sources are the library's own reader with `env_prefix` swapped, so parsing cannot differ.

    A list field is the sharpest check: pydantic-settings parses a compound value from JSON, and a
    bridge that read the same text as a plain string would quietly hand the app a one-element list.
    """
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(_env_var("cors_allow_origins"), '["https://a.example", "https://b.example"]')
    assert Settings().cors_allow_origins == ["https://a.example", "https://b.example"]


# --------------------------------------------------------------------------- the report ---------------

def test_the_report_names_every_retired_name_and_where_it_sits(tmp_path, monkeypatch):
    """`retired_env_names` is what #581's swap is proven against, so it has to be complete and locatable.

    It reports the names *present*, not the values the fold used: a retired line still sitting in a
    `.env` is a swap half-finished even when the new spelling shadows it, and `source` is what tells an
    operator whether to edit a file, Coolify's Environment Variables, or both.
    """
    monkeypatch.chdir(tmp_path)
    monkeypatch.setitem(Settings.model_config, "env_file", ".env")
    monkeypatch.setenv(_env_var("queue_per_key_depth"), "19")
    monkeypatch.setenv(_env_var("request_log_retention_days"), "14")
    (tmp_path / ".env").write_text(f"{_env_var('notify_gotify_priority')}=2\n", encoding="utf-8")

    report = retired_env_names()
    by_name = {one.name: one for one in report}
    assert set(by_name) == {_env_var("queue_per_key_depth"),
                            _env_var("request_log_retention_days"),
                            _env_var("notify_gotify_priority")}
    assert by_name[_env_var("queue_per_key_depth")].renamed_to == _env_var("queue_per_key_depth", LIVE)
    assert by_name[_env_var("queue_per_key_depth")].source == "environment"
    assert by_name[_env_var("notify_gotify_priority")].source == "env file"
    assert report == tuple(sorted(report, key=lambda one: one.name)), "the report is name-sorted"


def test_the_report_includes_a_name_set_in_both_places(tmp_path, monkeypatch):
    """"both" is the answer an operator needs, because the two places are fixed by different hands."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setitem(Settings.model_config, "env_file", ".env")
    monkeypatch.setenv(_env_var("queue_per_key_depth"), "19")
    (tmp_path / ".env").write_text(f"{_env_var('queue_per_key_depth')}=7\n", encoding="utf-8")
    report = retired_env_names()
    assert [one.source for one in report] == ["both"]


def test_the_report_counts_a_name_this_build_does_not_read(tmp_path, monkeypatch):
    """`BUNCHA_AI_BASE_URL` belongs to the MCP and load-test tools, not to `Settings` — and still moves.

    The swap is finished when no retired name is set anywhere, not when no *field* is being fed one, so
    a name this process ignores must still be on the list.
    """
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LLM_ROUTER_BASE_URL", "http://127.0.0.1:8000")
    report = retired_env_names()
    assert report == (RetiredEnvName("LLM_ROUTER_BASE_URL", "BUNCHA_AI_BASE_URL", "environment"),)


def test_the_report_is_empty_when_the_swap_is_done(tmp_path, monkeypatch):
    """The proof #581 leaves behind: a booted instance with zero of these lines.

    The `.env` here is written in the new spelling and read, so this is not the trivially-empty case of
    a file nobody opened.
    """
    monkeypatch.chdir(tmp_path)
    monkeypatch.setitem(Settings.model_config, "env_file", ".env")
    (tmp_path / ".env").write_text(f"{_env_var('session_secret', LIVE)}=x\n", encoding="utf-8")
    assert retired_env_names() == ()


# --------------------------------------------------------------------------- the startup line ---------

def test_the_startup_notice_names_the_replacement_and_the_file(tmp_path, monkeypatch):
    """One line per retired name still set, and each one says what to rename and where to do it."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(_env_var("queue_per_key_depth"), "19")
    with capture_logs() as logs:
        log_env_prefix_retired(_logger())
    lines = [entry for entry in logs if entry["event"] == "env_name_retired"]
    assert len(lines) == 1, logs
    line = lines[0]
    assert line["name"] == _env_var("queue_per_key_depth")
    assert line["renamed_to"] == _env_var("queue_per_key_depth", LIVE)
    assert line["source"] == "environment"
    assert "#579" in line["note"]


def test_a_clean_boot_logs_no_retired_name_line(tmp_path, monkeypatch):
    """The absence of the line is the measurement, so it must not fire when nothing is retired."""
    monkeypatch.chdir(tmp_path)
    with capture_logs() as logs:
        log_env_prefix_retired(_logger())
    assert [entry for entry in logs if entry["event"] == "env_name_retired"] == []


def _logger():
    import structlog

    return structlog.get_logger()


# --------------------------------------------------------------------------- the catalogs -----------

def test_no_live_catalog_line_names_the_retired_prefix():
    """A message id that quotes a variable name moves with the variable, or the UI teaches the old one.

    The snippet copy and the Secrets card both print variable names, so the rename moved their msgids.
    `#` lines are comments and obsolete `#~` entries — the record of a retired id, never a render — so
    this reads the live lines only, which is exactly what a page puts in front of an operator.
    """
    for locale in ("en", "pir", "zh-Hans"):
        catalog = REPO / "packages/router/src/llm_router/locale" / locale / "messages.po"
        for line_number, line in enumerate(catalog.read_text(encoding="utf-8").splitlines(), start=1):
            if line.startswith("#"):
                continue
            assert RETIRED not in line, f"{locale}:{line_number}: {line.strip()}"
