"""The retired environment prefix (#579): inert since #584.

The rename moved the prefix every setting variable starts with. For the one deploy that landed it, a
bridge in `Settings.settings_customise_sources` still read the old spelling — pydantic-settings ignores
a variable whose field no longer exists, so without the bridge an instance upgrading across the rename
would have booted on defaults and lost everything its operator ever tuned.

#581 proved the swap on the live deployments (zero `env_name_retired` lines), and #584 deleted the
bridge. This is the flipped half of that pair, written before the deletion as promised: the same
variables the bridge used to read are now asserted **inert** — `LLM_ROUTER_PORT` in the environment or
in a `.env` file must have no effect on the running configuration. The guards below — no interface
surface, catalog, or Python file outside this file names the retired spelling — are what keep #585's
audit at zero.
"""
from __future__ import annotations

from pathlib import Path

from buncha_ai import config as config_module
from buncha_ai import main as main_module
from buncha_ai.config import ENV_PREFIX, Settings

REPO = Path(__file__).resolve().parents[1]
LIVE = "BUNCHA_AI_"
RETIRED = "LLM_ROUTER_"

# The catalog pipeline's output, and the three root documents that are records rather than instructions
# — #586 ruled that a transcript of commands actually typed keeps its spelling. `docs/**`,
# `.env.example`, the deploy files, and every Python source are held to the rule; these are named here
# so the exception is on the record rather than discovered by a reader of the audit.
HISTORY_FILES = {
    REPO / "throughput test.md",
}


def _env_var(field: str, prefix: str = RETIRED) -> str:
    """The variable name a given field would have been read from under a given prefix."""
    return f"{prefix}{field.upper()}"


# --------------------------------------------------------------------------- the two prefixes ---------

def test_the_settings_prefix_is_the_live_one():
    """Everything the app reads goes through `ENV_PREFIX`; there is no second prefix any more."""
    assert ENV_PREFIX == LIVE
    assert Settings.model_config["env_prefix"] == ENV_PREFIX


def test_the_shim_is_gone():
    """#584's deletions, asserted from outside: no symbol of the bridge survives.

    The bridge was two extra sources, a report function, and a startup line. Anything here that still
    exists means the deletion was half-done, and a half-deleted compatibility path is worse than none —
    it reads like support.
    """
    for name in ("LEGACY_ENV_PREFIX", "retired_env_names", "RetiredEnvName"):
        assert not hasattr(config_module, name), name
    assert "settings_customise_sources" not in Settings.__dict__, \
        "Settings must fall back to the library default source order, not a custom one"
    for name in ("log_env_prefix_retired",):
        assert not hasattr(main_module, name), name


def test_the_retired_prefix_is_named_in_this_test_alone():
    """A leftover call site is the failure mode this guards, and it is invisible when it happens.

    Every name this product reads is built from `ENV_PREFIX` or written in a file an operator edits, so
    a Python file that spells the retired prefix out loud is code still asking for the old name — the
    shape #584 deleted. `throughput test.md` is prose about a past run and is listed as a known
    exception above; this guard is about code.
    """
    offenders: list[Path] = []
    for root in ("packages", "scripts", "tests"):
        for path in (REPO / root).rglob("*.py"):
            if "__pycache__" in path.parts or ".venv" in path.parts:
                continue
            if RETIRED in path.read_text(encoding="utf-8"):
                offenders.append(path)
    allowed = {
        Path(__file__).resolve(),  # this file, which has to name the old spelling to prove it inert
    }
    assert set(offenders) == allowed, offenders


def test_no_interface_surface_names_the_retired_prefix():
    """The old spelling was never a documented interface, and still is not.

    A name that appears in a template, a catalog description, `.env.example`, a deploy file, or a guide
    is a name an operator will go on using against a build that ignores it. This is the mechanical form
    of the rule #579 was scoped with: docs never present the retired names as supported, and after
    #584 nothing supports them at all.
    """
    surfaces = [
        *(REPO / "packages/router/src/buncha_ai/templates").rglob("*.html"),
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


# --------------------------------------------------------------------------- inertness ----------------

def test_a_retired_name_is_inert_in_the_environment(tmp_path, monkeypatch):
    """The flip: an instance that still sets the old name boots on the default, not the old value.

    Silent to the *value* and loud to the *reader* — pydantic-settings ignores a name no field reads,
    which is exactly why the inertness is asserted here rather than trusted.
    """
    monkeypatch.chdir(tmp_path)  # no `.env` in play
    monkeypatch.setenv(_env_var("queue_per_key_depth"), "19")
    assert Settings().queue_per_key_depth == Settings.model_fields["queue_per_key_depth"].default


def test_a_retired_name_in_the_env_file_is_inert_too(tmp_path, monkeypatch):
    """The other half of the deleted bridge: a legacy line in `.env` no longer reaches any field.

    `conftest` blanks `env_file` to keep the suite hermetic, so this test puts it back and proves the
    dotenv side of the old bridge is gone with it.
    """
    monkeypatch.chdir(tmp_path)
    monkeypatch.setitem(Settings.model_config, "env_file", ".env")
    (tmp_path / ".env").write_text(f"{_env_var('notify_gotify_priority')}=2\n", encoding="utf-8")
    assert Settings().notify_gotify_priority == Settings.model_fields["notify_gotify_priority"].default


def test_the_live_name_is_the_only_one_that_moves_a_field(tmp_path, monkeypatch):
    """Both spellings set, from both sources: the live name is obeyed because it is the only reader.

    The old bridge ranked the live name above the retired one; now there is no ranking because there is
    no second reader. The assertion still matters as documentation of what an operator with a leftover
    label gets: their value is gone, and only the new spelling can bring it back.
    """
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(_env_var("queue_per_key_depth"), "19")
    monkeypatch.setenv(_env_var("queue_per_key_depth", LIVE), "41")
    (tmp_path / ".env").write_text(f"{_env_var('queue_per_key_depth')}=7\n", encoding="utf-8")
    assert Settings().queue_per_key_depth == 41


# --------------------------------------------------------------------------- the catalogs -----------

def test_no_live_catalog_line_names_the_retired_prefix():
    """A message id that quotes a variable name moves with the variable, or the UI teaches the old one.

    The snippet copy and the Secrets card both print variable names, so the rename moved their msgids.
    `#` lines are comments and obsolete `#~` entries — the record of a retired id, never a render — so
    this reads the live lines only, which is exactly what a page puts in front of an operator.
    """
    for locale in ("en", "pir", "zh-Hans"):
        catalog = REPO / "packages/router/src/buncha_ai/locale" / locale / "messages.po"
        for line_number, line in enumerate(catalog.read_text(encoding="utf-8").splitlines(), start=1):
            if line.startswith("#"):
                continue
            assert RETIRED not in line, f"{locale}:{line_number}: {line.strip()}"
