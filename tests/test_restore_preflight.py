"""#287: a database restore gets a runbook and a read-only preflight, at the router's own entry point.

The §8 backup text always told an operator how to *make* a backup and never how to put one back. A restore
is replacing `$LLM_ROUTER_DATA_DIR/llm_router.db` — one file — with four steps around the copy that decide
whether it works: stop the router (SQLite here is single-writer), delete the stale `-wal`/`-shm` pair, align
the engine secret (#247), and bring the schema forward before booting (#257's gate refuses a schema behind
the code). Three of those are checkable before anything is overwritten, which is what
`llm-router restore-preflight <backup.db>` does.

The shape is the maintainer's decision on this ticket (comment 7649): a **subcommand of the packaged entry
point**, not a script in `scripts/`, because `Dockerfile.router` ships only the virtualenv, the Alembic
scripts and the entrypoint — an operator inside a container has no repo checkout, and the sharpest check
the tool performs needs the same secret resolution `engine_keys.py` does. So `run` has to stay the default:
`docker-entrypoint.sh`'s `exec "$@"`, the compose `CMD ["llm-router"]` and every documented command line
must start the server exactly as before.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import uvicorn
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlmodel import Session

from db_states import (
    ALEMBIC_DIR,
    LEGACY_LEDGER_COLUMNS,
    OLD_REVISION,
    drop_table,
    forward_fill,
    full_schema,
    isolated_database,
    stamp,
    sync_engine,
)
from llm_router import cli, main
from llm_router.config import get_settings
from llm_router.engine_keys import encrypt_engine_key
from llm_router.main import app
from llm_router.models import (
    EDIT_SOURCE_REST,
    ConnectMode,
    ModelAccessMode,
    NodeType,
    RequestLog,
    Server,
    ServerEdit,
    ShareScope,
    User,
)
from llm_router.restore_preflight import DB_NAME, inspect_backup, lines, preflight
from llm_router.schema_gate import MIGRATION_COMMAND, behind_message, head_revision
from llm_router.security import hash_password
from llm_router.tunnel.protocol import MAX_MESSAGE_BYTES

REPO = Path(__file__).resolve().parents[1]
# The ciphertext's contents and the secret that made it: neither may reach the report, which is ids and
# counts only (#247's fingerprint discipline is what makes printing those safe at all).
PLAINTEXT = "sk-the-actual-engine-key"
BACKUP_SECRET = "secret-the-backup-was-written-under"
OTHER_SECRET = "a-secret-this-environment-does-not-have"


# --------------------------------------------------------------------------- helpers
def _use_engine_secret(monkeypatch, *, secret: str, previous: tuple[str, ...] = ()) -> None:
    """Point the accepted-key set at one secret for the duration of a test.

    Patched on the cached `Settings` instance rather than through `cache_clear()`: that cache also holds the
    suite's database directory, and clearing it would rebuild the world this module's boot test shares.
    """
    settings = get_settings()
    monkeypatch.setattr(settings, "engine_secret", secret)
    monkeypatch.setattr(settings, "engine_secret_previous", list(previous))


def _backup(path: Path, *, revision: str | None = "head") -> Path:
    """A real backup file: this build's schema, stamped, holding a server with a stored engine key.

    Timestamps are fixed so the report's "how far back" line is assertable rather than `utcnow()`. They are
    timezone-aware because SQLModel's `UTCDateTime` refuses a naive value; the stored string is naive UTC
    (§2.3), which is what the report prints and compares.
    """
    with sync_engine(path) as engine:
        full_schema(engine)
        stamp(engine, head_revision() if revision == "head" else revision)
        with Session(engine) as session:
            owner = User(username=f"own-{path.stem[:8]}", password_hash=hash_password("pw-1234"),
                         is_admin=True, created_at=datetime(2026, 1, 1, tzinfo=UTC))
            session.add(owner)
            session.commit()
            session.refresh(owner)
            server = Server(owner_id=owner.id, name=f"gpu-{path.stem[:8]}",
                            connect_mode=ConnectMode.direct, engine_url="http://127.0.0.1:9/",
                            engine_api_key_enc=encrypt_engine_key(PLAINTEXT), max_concurrent=2,
                            node_type=NodeType.slow, share_scope=ShareScope.owner,
                            model_access_mode=ModelAccessMode.blocklist,
                            created_at=datetime(2026, 2, 2, tzinfo=UTC))
            session.add(server)
            session.commit()
            session.refresh(server)
            session.add(ServerEdit(server_id=server.id, actor_id=owner.id, actor_name="owner",
                                   changes_json=json.dumps(["set max concurrent to 2"]),
                                   source=EDIT_SOURCE_REST, at=datetime(2026, 3, 3, tzinfo=UTC)))
            session.add(RequestLog(model_requested="alpha", status=200, prompt_tokens=1,
                                   completion_tokens=1, latency_ms=1,
                                   ts=datetime(2026, 4, 5, 6, 7, 8, tzinfo=UTC)))
            session.commit()
    return path


class _Buffer:
    """A `write`-only sink, so the report can be asserted without capturing stdio."""

    def __init__(self) -> None:
        self.text = ""

    def write(self, text: str) -> int:
        self.text += text
        return len(text)


def _run(backup: Path) -> tuple[int, str]:
    out = _Buffer()
    return preflight([str(backup)], out=out), out.text


def _digest(paths: list[Path]) -> dict[str, tuple[str, int]]:
    """Content hash and mtime of every file that exists — the "nothing was written" evidence."""
    return {p.name: (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
            for p in paths if p.exists()}


@contextmanager
def _live_wal_database(directory: Path):
    """A live database with a genuine WAL pair beside it, held open: what steps 1 and 5 of §8 are about.

    It is the real schema stamped at head, not a one-table file, because step 3 of the runbook runs the
    preflight *against this file* and it has to read as restorable rather than as a database of gaps. The
    sidecars come from SQLite's own journal mode rather than from dummy files — a bogus sidecar is a
    different situation, and the report's claim is about the real one. The connection stays open for the
    test, which is also the deployment shape: the router is running while its backup is being checked.
    """
    db = directory / DB_NAME
    with sync_engine(db) as engine:
        full_schema(engine)
        stamp(engine, head_revision())
    conn = sqlite3.connect(db)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("UPDATE alembic_version SET version_num = version_num")
        conn.commit()
        yield db
    finally:
        conn.close()


def _alembic(action: str, revision: str = "head") -> None:
    """One Alembic command against the database the isolated app would open (#257 suite's idiom)."""
    config = Config()
    config.set_main_option("script_location", str(ALEMBIC_DIR))
    getattr(command, action)(config, revision)


def _capture_uvicorn(monkeypatch) -> dict:
    """Replace the server start so a dispatcher test can see whether anything was booted."""
    started: dict = {}
    monkeypatch.setattr(uvicorn, "run",
                        lambda target, **kwargs: started.update({"target": target, **kwargs}))
    return started


# --------------------------------------------------------------------------- what the report says
def test_a_backup_this_environment_can_take_is_clean_and_exits_zero(tmp_path, monkeypatch):
    """The happy path is reported as such, and the exit code says the same thing the lines do."""
    _use_engine_secret(monkeypatch, secret=BACKUP_SECRET)
    code, text = _run(_backup(tmp_path / "backup.db"))

    assert code == 0, text
    assert "file: readable" in text
    assert f"schema revision: {head_revision()}" in text
    assert "schema gaps: none" in text
    assert "readable here" in text
    assert "verdict: restorable as it stands" in text
    assert "servers: 1" in text and "users: 1" in text
    assert "server edit rows: 1" in text


def test_the_report_says_how_far_back_the_restore_goes(tmp_path, monkeypatch):
    """'How far back am I about to go?' is the question a restore makes, and the file answers it."""
    _use_engine_secret(monkeypatch, secret=BACKUP_SECRET)
    report = inspect_backup(_backup(tmp_path / "backup.db"))

    assert report.newest is not None
    assert report.newest[0].startswith("2026-04-05 06:07:08"), "stored as naive UTC (§2.3)"
    assert "requestlog.ts" in report.newest[1]
    text = "\n".join(lines(report))
    assert "a restore rewinds history to this point" in text


def test_a_key_this_environment_cannot_read_names_the_variable_to_set(tmp_path, monkeypatch):
    """The #247 trap §8 warned about, caught before the swap instead of after the first proxied request."""
    _use_engine_secret(monkeypatch, secret=BACKUP_SECRET)
    backup = _backup(tmp_path / "backup.db")
    _use_engine_secret(monkeypatch, secret=OTHER_SECRET)

    code, text = _run(backup)
    assert code == 1, text
    assert "NOT readable here" in text
    assert "LLM_ROUTER_ENGINE_SECRET_PREVIOUS" in text
    assert "blocking:" in text


def test_a_previous_secret_still_accepted_makes_the_same_backup_restorable(tmp_path, monkeypatch):
    """Rotation is a procedure, not an incident (#247): the old key in the accepted list reads those rows."""
    _use_engine_secret(monkeypatch, secret=BACKUP_SECRET)
    backup = _backup(tmp_path / "backup.db")
    _use_engine_secret(monkeypatch, secret=OTHER_SECRET, previous=(BACKUP_SECRET,))

    code, text = _run(backup)
    assert code == 0, text
    assert "readable here" in text


def test_no_secret_and_no_plaintext_is_printed(tmp_path, monkeypatch):
    """The report is ids and counts: a fingerprint is public, the key and its plaintext are not (#247)."""
    _use_engine_secret(monkeypatch, secret=BACKUP_SECRET)
    backup = _backup(tmp_path / "backup.db")
    code, text = _run(backup)
    assert code == 0, text

    ids = [usage.key_id for usage in inspect_backup(backup).keys]
    assert ids, "the whole point is that an id is printed"
    assert all(len(found) == 8 for found in ids), "the 32-bit fingerprint, not a derived key"
    assert any(found in text for found in ids)
    assert PLAINTEXT not in text
    assert BACKUP_SECRET not in text
    assert "lrk1:" not in text


# --------------------------------------------------------------------------- schema states, in the gate's words
def test_a_backup_behind_this_build_says_the_gates_own_sentence(tmp_path, monkeypatch):
    """The preflight and the startup refusal must not word one fix two ways (#257, #287)."""
    _use_engine_secret(monkeypatch, secret=BACKUP_SECRET)
    code, text = _run(_backup(tmp_path / "backup.db", revision=OLD_REVISION))

    assert code == 1
    assert MIGRATION_COMMAND in text
    assert behind_message(OLD_REVISION, head_revision()) in text, "one wording, not a paraphrase of it"
    assert "this build needs" in text


def test_a_backup_missing_a_table_is_reported_as_the_gap_the_migration_adds(tmp_path, monkeypatch):
    """A backup predates this build's objects: counted as a gap to repair, not as an unreadable file."""
    _use_engine_secret(monkeypatch, secret=BACKUP_SECRET)
    backup = _backup(tmp_path / "backup.db")
    with sync_engine(backup) as engine:
        drop_table(engine, "sessionepoch")

    code, text = _run(backup)
    assert code == 1
    assert "sessionepoch: the table itself" in text
    assert MIGRATION_COMMAND in text


def test_a_forward_filled_backup_names_the_columns_not_just_the_table(tmp_path, monkeypatch):
    """The forward-filled state (#257's live failure) reads here the way it reads at boot."""
    _use_engine_secret(monkeypatch, secret=BACKUP_SECRET)
    backup = _backup(tmp_path / "backup.db")
    with sync_engine(backup) as engine:
        forward_fill(engine, "requestlog", LEGACY_LEDGER_COLUMNS)

    code, text = _run(backup)
    assert code == 1
    assert "requestlog:" in text
    for column in LEGACY_LEDGER_COLUMNS:
        assert column in text


def test_a_revision_this_build_has_never_seen_tells_the_operator_to_upgrade_the_build(
    tmp_path, monkeypatch
):
    """A newer build's backup must not be sent through `upgrade head` — that runs the wrong way."""
    _use_engine_secret(monkeypatch, secret=BACKUP_SECRET)
    code, text = _run(_backup(tmp_path / "backup.db", revision="f00dcafe1234"))

    assert code == 1
    assert "f00dcafe1234" in text
    assert "upgrade the build" in text
    assert "would migrate the restored file the wrong way" in text


def test_an_unstamped_backup_that_is_complete_is_noted_and_not_blocked(tmp_path, monkeypatch):
    """#257 stamps a complete-but-unstamped database at boot, so blocking it here invents a failure."""
    _use_engine_secret(monkeypatch, secret=BACKUP_SECRET)
    code, text = _run(_backup(tmp_path / "backup.db", revision=None))

    assert code == 0, text
    assert "note:" in text
    assert "no `alembic_version` row" in text
    assert "bootstrap trap" in text


# --------------------------------------------------------------------------- read-only by construction
def test_the_sidecar_step_is_reported_as_pending(tmp_path, monkeypatch):
    """The deletion step is the one an operator skips, so the report says whether it is still owed."""
    _use_engine_secret(monkeypatch, secret=BACKUP_SECRET)
    with _live_wal_database(tmp_path) as db:
        monkeypatch.setattr(get_settings(), "data_dir", tmp_path)
        code, text = _run(_backup(tmp_path / "backup.db"))

    assert code == 0, text
    assert "sidecars present" in text
    assert f"{db}-wal" in text and f"{db}-shm" in text
    assert "delete these" in text


def test_the_preflight_writes_nothing_to_the_database_or_its_wal(tmp_path, monkeypatch):
    """Run against a live database: the main file and its `-wal` are byte-identical afterwards.

    The `-shm` is deliberately not part of the claim. A WAL reader registers its read marker in the
    shared-memory file — that is SQLite's own read path, and it happens for any reader of a live WAL
    database, including a read-only one. It is scratch coordination state, not database content, and step 5
    of §8 deletes the pair anyway. Asserting it unchanged would assert something SQLite does not promise.
    """
    _use_engine_secret(monkeypatch, secret=BACKUP_SECRET)
    with _live_wal_database(tmp_path) as db:
        monkeypatch.setattr(get_settings(), "data_dir", tmp_path)
        files = [db, Path(f"{db}-wal")]
        before = _digest(files)
        assert Path(f"{db}-shm").exists(), "the WAL pair must exist for this to prove anything"

        code, text = _run(db)
        assert code == 0, text
        assert _digest(files) == before, \
            "a preflight that wrote to a live database is a corruption source"


def test_the_live_database_is_never_opened(tmp_path, monkeypatch):
    """The live file is only *looked at* for its sidecars, so even an unreadable one cannot stop a check.

    This is the construction claim rather than a behaviour claim: `get_settings().data_dir` is used for two
    `Path.exists()` calls and nothing else. A database the operator cannot read (mode 000, or owned by the
    container's uid) must still leave the preflight able to report the backup, because step 3 runs before
    anything is swapped and a check that fails for the wrong reason gets skipped.
    """
    _use_engine_secret(monkeypatch, secret=BACKUP_SECRET)
    monkeypatch.setattr(get_settings(), "data_dir", tmp_path)
    locked = tmp_path / DB_NAME
    locked.write_bytes(b"not readable by this user")
    locked.chmod(0o000)
    backup = _backup(tmp_path / "backup.db")

    code, text = _run(backup)
    assert code == 0, text
    assert f"live database: {locked}" in text


def test_a_missing_file_is_reported_without_being_created(tmp_path, monkeypatch):
    """`mode=ro` means a typo names an absent file rather than starting an empty database."""
    _use_engine_secret(monkeypatch, secret=BACKUP_SECRET)
    missing = tmp_path / "not-a-backup.db"
    code, text = _run(missing)

    assert code == 1
    assert "not readable" in text
    assert not missing.exists()


# --------------------------------------------------------------------------- the dispatcher keeps `llm-router` meaning "serve"
def test_a_bare_llm_router_still_starts_the_server_with_the_same_settings(monkeypatch):
    """`CMD ["llm-router"]`, the entrypoint's `exec "$@"` and the compose healthcheck all depend on this."""
    started = _capture_uvicorn(monkeypatch)
    settings = get_settings()
    monkeypatch.setattr(sys, "argv", ["llm-router"])

    main.run()

    assert started["target"] == "llm_router.main:app"
    assert started["host"] == settings.host
    assert started["port"] == settings.port
    assert started["log_level"] == settings.log_level.lower()
    assert started["ws_max_size"] == MAX_MESSAGE_BYTES, \
        "the tunnel's frame cap (#268) survives the dispatcher"


def test_an_explicit_run_subcommand_starts_the_server_and_takes_no_arguments(monkeypatch):
    started = _capture_uvicorn(monkeypatch)
    monkeypatch.setattr(sys, "argv", ["llm-router", "run"])
    main.run()
    assert started["target"] == "llm_router.main:app"

    extra = _capture_uvicorn(monkeypatch)
    assert cli.dispatch(["run", "--workers", "4"], out=_Buffer(), err=_Buffer()) == 2
    assert extra == {}, "a refused invocation must not boot anything either"


def test_an_unknown_subcommand_refuses_rather_than_starting_the_router(monkeypatch):
    """A typo in a unit file should boot nothing: silently starting a server is the worse failure."""
    started = _capture_uvicorn(monkeypatch)
    out, err = _Buffer(), _Buffer()

    assert cli.dispatch(["restor-preflight", "backup.db"], out=out, err=err) == 2
    assert started == {}
    assert "unknown subcommand 'restor-preflight'" in err.text
    assert cli.USAGE in err.text
    assert "The router was not started." in err.text


def test_help_lists_the_two_commands_without_starting_anything(monkeypatch):
    started = _capture_uvicorn(monkeypatch)
    out, err = _Buffer(), _Buffer()

    assert cli.dispatch(["--help"], out=out, err=err) == 0
    assert started == {}
    assert "restore-preflight FILE" in out.text
    assert cli.USAGE in out.text


def test_the_preflight_needs_exactly_one_file():
    out = _Buffer()
    assert preflight([], out=out) == 2
    assert preflight(["a.db", "b.db"], out=out) == 2
    assert "exactly one argument" in out.text


# --------------------------------------------------------------------------- the runbook's order, end to end
def test_a_restore_followed_by_upgrade_head_boots(tmp_path, capsys):
    """§8's order proven on a file: refuse, migrate, then boot — the sequence the runbook prescribes."""
    with isolated_database(tmp_path) as db:
        with sync_engine(db) as engine:
            full_schema(engine)
            forward_fill(engine, "requestlog", LEGACY_LEDGER_COLUMNS)
            stamp(engine, OLD_REVISION)

        code, text = _run(db)
        assert code == 1, "a schema behind the code is what step 3 exists to catch"
        assert MIGRATION_COMMAND in text

        _alembic("upgrade", "head")
        capsys.readouterr()
        code, text = _run(db)
        assert code == 0, text

        with TestClient(app) as client:
            assert client.get("/healthz").status_code == 200, "the restored file serves"


# --------------------------------------------------------------------------- the documents an operator reads
def test_the_restore_runbook_is_written_and_names_the_steps():
    """§8 is what an operator reads mid-restore, so the steps and their reasons have to be there (#287)."""
    deployment = (REPO / "docs" / "deployment.md").read_text()
    section = deployment.split("### Restoring a database backup")[1].split("## 9.")[0]

    assert "llm-router restore-preflight" in section, "the check is in the runbook, not only in the code"
    assert "docker compose exec router llm-router restore-preflight" in section, \
        "the invocation that works inside the container, where the restore happens"
    assert "Stop the router" in section, "step 1: SQLite is single-writer (§2.3)"
    assert "`-wal` and `-shm`" in section, "step 5: the deletion nothing used to mention"
    assert MIGRATION_COMMAND in section, "step 7: the migration before the app starts"
    assert "before the app starts" in section
    assert "LLM_ROUTER_ENGINE_SECRET_PREVIOUS" in section, "step 6: the secret the rows were written under"
    assert "POST /admin/api/v1/session-epoch" in section, "step 9: pre-backup browsers must not replay"
    assert "#243's audit rows roll back" in section, "the sharpest consequence, named out loud"
    assert "request_log_retention_days" in section, \
        "a restore re-adds rows the retention job had pruned"


def test_the_config_surface_points_at_the_two_restore_modes():
    """#286's differential restore and #287's file restore must be findable from either door."""
    guide = (REPO / "docs" / "admin-api.md").read_text()
    section = guide.split("## 6. Whole-config import / export")[1].split("## 7.")[0]
    assert "restore-preflight" in section
    assert "`docs/deployment.md` §8" in section, "the config door has to point at the file-restore runbook"

    api = (REPO / "packages" / "router" / "src" / "llm_router" / "admin" / "api.py").read_text()
    export = api.split('"""Export the declarative config surface')[1].split('"""')[0]
    assert "#287" in export, "the route that is 'not a backup' has to say where the backup procedure is"


def test_the_preflight_is_packaged_where_the_restore_happens():
    """The reason for the subcommand shape: the image ships no `scripts/`, and the entry point is the only tool an operator inside the container has."""
    dockerfile = (REPO / "Dockerfile.router").read_text()
    copies = [line for line in dockerfile.splitlines() if line.startswith("COPY")]
    assert not any("scripts" in line for line in copies), \
        "a repo-only script could not run in the deployment this ticket is for"

    pyproject = (REPO / "packages" / "router" / "pyproject.toml").read_text()
    assert 'llm-router = "llm_router.main:run"' in pyproject, "one entry point, not two"
