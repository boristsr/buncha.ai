"""#604: the backup rule gets one command, and that command checks the file it wrote.

`docs/deployment.md` §8 told an operator to make a database backup with a one-line `python -c` around
SQLite's online backup API. That line produces a file and says nothing about whether the file would
restore. #604 decided (decision 5) that the answer is the docs *plus* "a small scripted backup", and
decisions 1–4 set the rules the script has to carry: a machine-level backup is the floor, not the
requirement (1); every deployment holding a database is in scope, by data class rather than by which
machine is called production (2); the restore procedure is required as written and has never been
rehearsed (3); an off-host copy is optional with its risk stated (4).

So the tests below are not "the function returns a path". They check the four things that make a backup
worth having: it is a **consistent snapshot taken while the router is answering** (a `cp` of a WAL
database is neither the old state nor the new one), the **copy is checked** rather than trusted, the
**checks happen before the copy is spread to a second location**, and **nothing this tool does can damage
the live file** — including the specific failure found while writing it, where a read-only URI without
`mode=ro` *created* an empty database from a name that did not exist and then reported it as clean.

`scripts/backup_sqlite` is imported as a module, never run as a path (#527).
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from scripts import backup_sqlite as cli
from sqlmodel import Session

from buncha_ai.models import (
    ConnectMode,
    ModelAccessMode,
    NodeType,
    RequestLog,
    Server,
    ShareScope,
    User,
)
from buncha_ai.restore_preflight import DB_NAME
from buncha_ai.schema_gate import head_revision
from buncha_ai.security import hash_password
from db_states import full_schema, isolated_database, stamp, sync_engine

REPO = Path(__file__).resolve().parents[1]

def _digest(directory: Path) -> dict[str, tuple[str, int]]:
    """Content hash and mtime of every file in a directory: the "nothing was written" evidence."""
    return {
        path.name: (hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns)
        for path in sorted(directory.iterdir())
        if path.is_file()
    }


def _app_schema(path: Path, *, rows: bool = True) -> Path:
    """A real database file: this build's schema, stamped at head, optionally holding a server and a log row.

    Built with the app's own schema rather than a one-table file, because the preflight stage has to read
    the copy as restorable — a file with gaps fails for the wrong reason and the test would pass vacuously.
    Timestamps are fixed so "how far back does this go" is assertable instead of `utcnow()`.
    """
    with sync_engine(path) as engine:
        full_schema(engine)
        stamp(engine, head_revision())
        if rows:
            with Session(engine) as session:
                owner = User(username=f"own-{path.stem[:6]}", password_hash=hash_password("pw-1234"),
                             is_admin=True, created_at=datetime(2026, 1, 1, tzinfo=UTC))
                session.add(owner)
                session.commit()
                session.refresh(owner)
                session.add(Server(owner_id=owner.id, name=f"gpu-{path.stem[:6]}",
                                   connect_mode=ConnectMode.direct, engine_url="http://127.0.0.1:9/",
                                   max_concurrent=2, node_type=NodeType.slow, share_scope=ShareScope.owner,
                                   model_access_mode=ModelAccessMode.blocklist,
                                   created_at=datetime(2026, 2, 2, tzinfo=UTC)))
                session.add(RequestLog(model_requested="alpha", status=200, prompt_tokens=1,
                                       completion_tokens=1, latency_ms=1,
                                       ts=datetime(2026, 4, 5, 6, 7, 8, tzinfo=UTC)))
                session.commit()
    return path


@contextmanager
def _held_open(path: Path):
    """The database with a live writer attached, in WAL mode: the deployment shape a backup is taken at."""
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("UPDATE alembic_version SET version_num = version_num")
    conn.commit()
    try:
        yield conn
    finally:
        conn.close()


# --------------------------------------------------------------------------- the dump
def test_the_dump_is_a_consistent_snapshot_and_never_touches_the_live_file(tmp_path: Path) -> None:
    """SQLite's online backup API is the whole reason this stage exists: safe against a live writer.

    Asserted three ways, because "it ran" is not the claim: the copy carries the committed rows, it passes
    SQLite's own integrity walk, and every byte in the live directory is what it was before the run.
    """
    live = _app_schema(tmp_path / DB_NAME)
    with _held_open(live):
        # The digest is taken with the writer already attached, and compared *before* the writer closes:
        # closing the last connection to a WAL database checkpoints it, which is SQLite's own housekeeping
        # and not something the dump did.
        before = _digest(live.parent)[live.name]
        destination = tmp_path / "out" / "buncha_ai-backup-test.db"
        written, detail = cli.dump_backup(live, destination)
        during = _digest(live.parent)[live.name]
    assert written == destination, detail
    ok, check_detail, _ = cli.check_integrity(destination)
    assert ok, check_detail
    copied = sqlite3.connect(f"file:{destination}?mode=ro", uri=True)
    try:
        assert copied.execute("select count(*) from server").fetchone()[0] == 1
        assert copied.execute("select count(*) from requestlog").fetchone()[0] == 1
    finally:
        copied.close()
    assert during == before, "the dump wrote to the database it was only reading"


def test_a_run_never_overwrites_a_backup_it_did_not_just_write(tmp_path: Path) -> None:
    """Two runs in the same second must not silently replace one another's file."""
    live = _app_schema(tmp_path / DB_NAME)
    destination = tmp_path / "out" / "buncha_ai-backup-test.db"
    destination.parent.mkdir(parents=True)
    destination.write_bytes(b"an earlier backup somebody has not restored yet")
    kept = hashlib.sha256(destination.read_bytes()).hexdigest()
    written, detail = cli.dump_backup(live, destination)
    assert written is None
    assert "already exists" in detail
    assert hashlib.sha256(destination.read_bytes()).hexdigest() == kept


def test_the_dump_opens_the_live_database_read_only(tmp_path: Path, monkeypatch) -> None:
    """The source connection is `mode=ro`: a backup tool must not be able to checkpoint or truncate.

    Checked by intercepting `sqlite3.connect` rather than by trusting the URI string, because the failure
    found while writing this tool was exactly a URI that read as read-only and was not.
    """
    live = _app_schema(tmp_path / DB_NAME)
    seen: list[tuple[str, dict]] = []
    real_connect = sqlite3.connect

    def spy(target: str, **kwargs):
        seen.append((target, kwargs))
        return real_connect(target, **kwargs)

    monkeypatch.setattr(cli.sqlite3, "connect", spy)
    cli.dump_backup(live, tmp_path / "out" / "buncha_ai-backup-test.db")
    sources = [(uri, kwargs) for uri, kwargs in seen if str(live) in uri]
    assert sources, "the dump never opened the database it was asked to back up"
    for uri, kwargs in sources:
        assert kwargs.get("uri") is True
        assert "mode=ro" in uri, f"a dump that can write to its source: {uri}"


# --------------------------------------------------------------------------- the check
def test_a_backup_of_some_other_application_is_a_failure_not_a_clean_file(tmp_path: Path) -> None:
    """`quick_check` passes on any well-formed database, which is why the tables are checked as well."""
    foreign = tmp_path / "other.db"
    conn = sqlite3.connect(foreign)
    conn.execute("create table subscriptions (id integer primary key, owner text)")
    conn.execute("insert into subscriptions (owner) values ('not this router')")
    conn.commit()
    conn.close()
    ok, detail, notices = cli.check_integrity(foreign)
    assert not ok
    assert "not this application's database" in detail
    assert "server" in detail and "user" in detail
    assert notices == []


def test_a_file_that_is_not_a_database_fails_with_sqlites_own_words(tmp_path: Path) -> None:
    bogus = tmp_path / "not-a-database.db"
    bogus.write_text("this is a text file somebody named .db")
    ok, detail, _ = cli.check_integrity(bogus)
    assert not ok
    assert "not a database" in detail


def test_a_name_that_does_not_exist_is_reported_and_not_created(tmp_path: Path) -> None:
    """The regression #604 found while the tool was being written: a read-only URI without `mode=ro` creates the file.

    An empty database conjured from a typo then reads as `quick_check: ok`, which is a backup of nothing
    logged as a success.
    """
    missing = tmp_path / "typoed-name.db"
    ok, detail, _ = cli.check_integrity(missing)
    assert not ok
    assert not missing.exists(), f"the check created {missing}"
    assert "unreadable as SQLite" in detail


def test_a_fresh_install_reports_a_notice_rather_than_a_failure(tmp_path: Path) -> None:
    """An empty-but-valid database is a new install, not a corrupt backup: said, not blocked.

    decision 2 puts every deployment holding a database in scope from its first day, so a nightly run on a
    new install must not report failure forever — and must still say plainly that the file holds nothing.
    """
    empty = _app_schema(tmp_path / DB_NAME, rows=False)
    ok, detail, notices = cli.check_integrity(empty)
    assert ok, detail
    assert len(notices) == 1
    assert "no server row and no user row" in notices[0]


# --------------------------------------------------------------------------- the copy and its retention
def test_the_off_host_copy_is_hash_matched_or_it_is_not_called_a_copy(tmp_path: Path, monkeypatch) -> None:
    """decision 4 makes the copy optional; it does not make an unchecked copy acceptable."""
    backup_dir = tmp_path / "out"
    backup_dir.mkdir()
    backup = _app_schema(backup_dir / "buncha_ai-backup-test.db")
    copied, detail = cli.copy_off_host(backup, tmp_path / "nas")
    assert copied is not None, detail
    assert cli._sha256(copied) == cli._sha256(backup)

    # A copy that arrives different must be reported and removed, not left as a second bad copy.
    real_copy = shutil.copy2

    def truncating(src: Path, dst: Path) -> Path:
        real_copy(src, dst)
        Path(dst).write_bytes(Path(dst).read_bytes()[: 1024])
        return Path(dst)

    monkeypatch.setattr(cli.shutil, "copy2", truncating)
    second = tmp_path / "out" / "buncha_ai-backup-later.db"
    second.write_bytes(backup.read_bytes())
    failed, detail = cli.copy_off_host(second, tmp_path / "nas2")
    assert failed is None
    assert "does not match" in detail
    assert not (tmp_path / "nas2" / second.name).exists(), "a bad copy was left where a restore would find it"


def test_retention_deletes_only_the_files_this_tool_named(tmp_path: Path) -> None:
    """Retention is what stops a backup policy filling the volume that holds the database — and it is bounded
    by the name prefix, so a directory holding anything else is safe to point it at."""
    keep_me = tmp_path / "backups"
    keep_me.mkdir()
    names = ["buncha_ai-backup-20261201T000000Z.db", "buncha_ai-backup-20261202T000000Z.db",
             "buncha_ai-backup-20261203T000000Z.db"]
    for name in names:
        (keep_me / name).write_bytes(b"x")
    foreign = ["someone-elses-file.db", "notes.txt", "buncha_ai.db"]
    for name in foreign:
        (keep_me / name).write_bytes(b"y")

    removed = cli.prune(keep_me, 2)
    assert removed == [names[0]]
    remaining = {path.name for path in keep_me.iterdir()}
    assert remaining == set(names[1:]) | set(foreign)

    assert cli.prune(keep_me, 0) == [], "keep=0 must prune nothing rather than clear the directory"


def test_an_off_host_copy_onto_the_same_volume_fails_instead_of_lying(tmp_path: Path) -> None:
    """The whole value of `--dest` is that the copy is somewhere else. A run that quietly copied nothing,
    logged as protection, is the exact failure this tool exists to prevent."""
    with isolated_database(tmp_path) as live:
        _app_schema(live)
        out = tmp_path / "backups"
        report = cli.run(tmp_path, out, dest=out)
    assert not report.ok
    stage = next(stage for stage in report.stages if stage.name == "off-host copy")
    assert not stage.ok
    assert "somewhere else" in stage.detail


# --------------------------------------------------------------------------- the whole run
def test_a_full_run_produces_a_backup_the_restore_preflight_calls_restorable(tmp_path: Path) -> None:
    """One command, four stages, one exit code: the shape decision 5 asked for."""
    with isolated_database(tmp_path) as live:
        _app_schema(live)
        before = _digest(tmp_path)[live.name]
        report = cli.run(tmp_path, tmp_path / "backups", dest=tmp_path / "nas")
        after = _digest(tmp_path)[live.name]
        backup = Path(report.backup_path)
        off_host = Path(report.off_host_path)
        assert backup.exists() and off_host.exists()
        assert cli._sha256(backup) == cli._sha256(off_host)
        assert backup.name.startswith("buncha_ai-backup-")
    assert [stage.name for stage in report.stages] == [
        "dump", "size", "verify", "preflight", "off-host copy", "retention",
    ], [stage.name for stage in report.stages]
    assert all(stage.ok for stage in report.stages), [stage.detail for stage in report.stages]
    assert after == before, "the run modified the database it was asked to copy"
    assert report.schema_revision == head_revision()
    assert report.newest_row == "2026-04-05 06:07:08.000000"
    assert "restorable as it stands" in "\n".join(report.preflight)


def test_the_copy_runs_after_the_checks_so_an_unrestorable_dump_is_not_spread(tmp_path: Path, monkeypatch) -> None:
    """#604 listed the stages as dump → check → copy → preflight. This runs the preflight first, on purpose:
    the copy stage is what protects against host loss, and a dump this build cannot restore must not be
    spread to a second location and kept there as if it were protection."""
    from buncha_ai.restore_preflight import PreflightReport

    with isolated_database(tmp_path) as live:
        _app_schema(live)
        monkeypatch.setattr(
            cli,
            "inspect_backup",
            lambda path: PreflightReport(path=path, readable=True,
                                         problems=("the backup's schema is behind this build",)),
        )
        report = cli.run(tmp_path, tmp_path / "backups", dest=tmp_path / "nas")
    assert not report.ok
    assert [stage.name for stage in report.stages] == ["dump", "size", "verify", "preflight"]
    assert not (tmp_path / "nas").exists() or list((tmp_path / "nas").iterdir()) == []
    assert Path(report.backup_path).exists(), "the bad dump must survive for the operator to read why"


def test_a_run_with_nothing_to_back_up_fails_at_the_first_stage(tmp_path: Path) -> None:
    with isolated_database(tmp_path):
        report = cli.run(tmp_path, tmp_path / "backups")
    assert not report.ok
    assert report.stages[0].name == "dump" and not report.stages[0].ok
    assert "does not exist" in report.stages[0].detail


def test_the_exit_code_is_the_verdict(tmp_path: Path, capsys) -> None:
    """A schedule only carries one number, so the number has to be the whole answer."""
    code = cli.main(["--data-dir", str(tmp_path), "--backup-dir", str(tmp_path / "backups")])
    assert code == 1
    assert "did NOT produce a backup you can trust" in capsys.readouterr().out

    with isolated_database(tmp_path) as live:
        _app_schema(live)
    code = cli.main(["--data-dir", str(tmp_path), "--backup-dir", str(tmp_path / "backups"), "--keep", "3"])
    assert code == 0
    printed = capsys.readouterr().out
    assert "verdict:" in printed and "restorable as it stands" in printed


def test_the_json_report_carries_the_counts_an_operator_acts_on(tmp_path: Path) -> None:
    with isolated_database(tmp_path) as live:
        _app_schema(live)
        report = cli.run(tmp_path, tmp_path / "backups")
    payload = cli.as_dict(report)
    assert payload["ok"] is True
    assert payload["schema_revision"] == head_revision()
    assert payload["contents"]["servers"] == 1 and payload["contents"]["request log rows"] == 1
    assert payload["sha256"] and len(payload["sha256"]) == 64
    assert json.loads(json.dumps(payload))["stages"][0]["name"] == "dump"


# --------------------------------------------------------------------------- the rules the script exists to satisfy
DEPLOYMENT = REPO / "docs" / "deployment.md"
COOLIFY = REPO / "docs" / "deploy-coolify.md"


def _section(path: Path, start: str, end: str) -> str:
    """One section of a guide, sliced on its own headings.

    The slice is strict on purpose: a test that reads a section by its heading is what stops the heading, and
    therefore the section, from being quietly renamed away (#287's restore runbook is guarded the same way).
    Internal whitespace is collapsed, because the guides wrap at 120 columns and a rule that is asserted word
    for word would otherwise fail on a line break the writer had no reason to care about.
    """
    text = path.read_text(encoding="utf-8")
    start_at = text.index(start)
    return " ".join(text[start_at:text.index(end, start_at)].split())


def test_the_backup_rule_is_written_as_a_rule_not_as_advice() -> None:
    """decisions 1–4 of #604, in the document an operator actually reads.

    The uncomfortable half is decision 3: the procedure is required and has never been rehearsed. A guide that
    states the requirement and not the gap reads as if the gap did not exist, which is the reason this ticket
    was opened.
    """
    rules = _section(DEPLOYMENT, "### What counts as a backup (#604)", "### Taking the backup")
    assert "machine-level backup is the floor, not the requirement" in rules
    assert "application-level copy of `buncha_ai.db`" in rules
    assert "Every deployment holding a database is in scope" in rules
    assert "by data class" in rules and "called production" in rules
    assert "no deployment of this router has ever rehearsed it" in rules
    for risk in ("host loss", "disk loss", "delete that took the directory"):
        assert risk in rules, f"decision 4 requires the risk stated, not just the option: {risk}"
    assert "optional" in rules


def test_the_documented_command_is_the_one_that_runs_and_the_container_pair_is_named() -> None:
    """`python -m scripts.backup_sqlite` (#527's module form), and the two-command form where no checkout exists."""
    taking = _section(DEPLOYMENT, "### Taking the backup",
                      "### Before a deployment is called production (#604)")
    assert "python -m scripts.backup_sqlite" in taking
    assert "PRAGMA quick_check" in taking
    assert "buncha-ai restore-preflight" in taking, "the packaged half of the container route (#287)"
    assert "buncha_ai-backup-*.db" in taking, "retention has to name what it is allowed to delete"
    assert "scripts/` is not in the image" in taking


def test_what_has_to_be_copied_is_named_with_paths_including_what_no_copy_can_save() -> None:
    """#604's item 1: named, with paths — and the signing secrets are the thing a file copy misses."""
    intro = _section(DEPLOYMENT, "## 8. Backup and restore", "### What counts as a backup (#604)")
    assert "$BUNCHA_AI_DATA_DIR/buncha_ai.db" in intro
    assert "config.yaml" in intro
    assert "BUNCHA_AI_SESSION_SECRET" in intro and "BUNCHA_AI_ENGINE_SECRET" in intro
    assert "not the volume" in intro, "the secrets have to be marked as outside the thing being copied"
    assert "unreadable" in intro, "what losing them does to the backup, not just that they matter"
    assert "online backup" in intro and "`cp`" in intro, "the dump's own safety rule is stated where the file is named"


def test_every_route_gets_a_recipe_and_the_route_without_one_says_so() -> None:
    """#604's item 2: a recipe per deployment route, not one route assumed."""
    taking = _section(DEPLOYMENT, "### Taking the backup",
                      "### Before a deployment is called production (#604)")
    assert "bare metal" in taking and "docker compose" in taking
    assert "no repo in the image" in taking, "the container-exec route, which has no checkout to run the script from"
    assert "tunnel agent" in taking and "no backup exists on this route" in taking
    assert "retention" in taking, "what the exec-only route cannot do is said, not left to be found"


def test_a_new_deployment_fills_in_one_line_before_it_is_called_production() -> None:
    """#604's item 6: the pre-flight line, with all three clauses and the honest way to answer the last one."""
    preflight = _section(DEPLOYMENT, "### Before a deployment is called production (#604)",
                         "### Which restore is the right tool")
    assert "This deployment has a backup." in preflight
    assert "how often" in preflight
    assert "preflight verdict" in preflight
    assert "last rehearsed" in preflight and '"never"' in preflight
    assert "floor rather than the requirement" in preflight


def test_the_coolify_route_says_what_it_still_lacks() -> None:
    """The live deployment is the case decision 1 was written for, so its own guide says it out loud."""
    section = _section(COOLIFY, "### This route still has to have an application-level backup (#604)",
                       "## 6. Deploy, and what the failure modes mean")
    assert "floor, not the requirement" in section
    assert "python -m scripts.backup_sqlite" in section
    assert "_buncha-ai-data/_data" in section, "the volume path is what makes the script runnable from the host"
    # The uncomfortable half, stated about the instance this document describes rather than in the abstract.
    assert "This instance does not yet meet the rule" in section
    assert "hypervisor snapshot" in section
    assert "scheduled-task list for the service is empty" in section


def test_surviving_a_redeploy_is_not_written_as_having_a_backup() -> None:
    """§8 tells the reader the database survives a redeploy. Left there, that reads as a backup claim."""
    redeploy = _section(COOLIFY, "## 8. Redeploying", "## 9. Rolling back to an older build")
    assert "survives a redeploy" in redeploy
    assert "Surviving a redeploy is not the same as being backed up" in redeploy


def test_the_docs_guard_for_the_backup_rule_is_shown_to_fail() -> None:
    """A guard written against today's docs proves nothing until it is shown to report a stale copy."""
    text = DEPLOYMENT.read_text(encoding="utf-8")
    stale = text.replace("machine-level backup is the floor, not the requirement",
                         "a VM backup is usually enough")
    assert "machine-level backup is the floor, not the requirement" not in stale
    start_at = stale.index("### What counts as a backup (#604)")
    stale_rules = stale[start_at:stale.index("### Taking the backup", start_at)]
    assert "machine-level backup is the floor, not the requirement" not in stale_rules
