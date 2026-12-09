"""Take a verified database backup on any deployment route (#604).

The router's durable state is one file — `$BUNCHA_AI_DATA_DIR/buncha_ai.db` — and `docs/deployment.md`
§8 has always told an operator to make it with a one-line `python -c` around SQLite's online backup API.
That line writes a file and says nothing about whether the file would *restore*: it never checks the copy,
never counts anything, never asks whether this build can read the schema or the engine keys the copy holds,
and never says what happened in a form a schedule's log can be searched. #604's decision 5 ruled that the
answer is the docs **plus** "a small scripted backup": dump → integrity check → off-host copy → the restore
preflight, so the rule is one command with one exit code instead of four steps an operator must remember
in order.

Why a `scripts/` tool, when #287 deliberately made `restore-preflight` a *packaged* subcommand because
`Dockerfile.router` ships no repo checkout: the two tools answer different questions at different moments.
The preflight belongs inside the image because its sharpest check — can *this* environment read the engine
keys this file names (#247) — needs the container's own secret resolution, and it runs mid-restore, on a
file somebody is about to swap. This tool runs on a schedule, from wherever an operator can reach the data
directory, and its job is the chain *into* that check. It calls the packaged preflight in-process rather
than reimplementing it: one implementation, one wording, so a scheduled run and an operator standing in
front of the container are never told two different things about one problem. On a route with no repo
checkout — a Coolify container — the same run is made by the two container commands in §8's "Taking the
backup".

Order, against the ticket's wording. #604 lists dump → check → off-host copy → preflight. This runs the
preflight **before** the copy, so a dump this build cannot restore is never spread to a second location:
the copy stage is what makes a backup survive host loss, and it is the last thing to happen to a file that
just failed a check.

What the tool never does: it never opens the live database for writing, never truncates, replaces, or renames
it, and never overwrites a file it was pointed at. The only deletions are files named `buncha_ai-backup-*.db`,
in the directories this tool was told to write to, and only beyond the `--keep` count.

    python -m scripts.backup_sqlite                          # data dir → data/backups/, keep 7
    python -m scripts.backup_sqlite --dest /mnt/nas/router   # off-host copy of the same dump
    python -m scripts.backup_sqlite --data-dir /data --keep 14 --json
    python -m scripts.backup_sqlite --skip-dump FILE         # audit a backup you already hold

Exit codes: 0 all stages passed; 1 a stage failed (the report names which, and the file is left in place
for inspection); 2 bad arguments.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

from buncha_ai.config import DB_NAME, get_settings
from buncha_ai.restore_preflight import inspect_backup, lines

#: What `--dest` and `--prune` are allowed to touch, and nothing else.
BACKUP_GLOB = "buncha_ai-backup-*.db"

#: decision 4 makes the off-host copy optional; retention is not optional, because a schedule that never
#: prunes fills the volume that holds the database it is protecting.
DEFAULT_KEEP = 7


@dataclass(frozen=True)
class Stage:
    """One stage of the run, with the evidence a schedule's log needs to be searchable."""

    name: str
    ok: bool
    detail: str
    note: str | None = None


@dataclass
class BackupReport:
    started_at: str
    source: str
    stages: list[Stage] = field(default_factory=list)
    backup_path: str | None = None
    size_bytes: int = 0
    sha256: str = ""
    schema_revision: str | None = None
    newest_row: str | None = None
    contents: dict[str, int] = field(default_factory=dict)
    off_host_path: str | None = None
    pruned: list[str] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)
    preflight: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(stage.ok for stage in self.stages)

    def add(self, name: str, ok: bool, detail: str, note: str | None = None) -> None:
        self.stages.append(Stage(name, ok, detail, note))


def _utc_stamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")


def _sha256(path: Path) -> str:
    """Hash the file as bytes. Reading a file cannot damage a database; writing to one can (#287)."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _ro_uri(path: Path) -> str:
    """A SQLite URI that cannot create, write, or checkpoint `path`."""
    return f"file://{quote(str(path), safe='/:~')}?mode=ro"


def _ro_connection(path: Path) -> sqlite3.Connection:
    """A read-only SQLite connection to `path`, the same construction `restore-preflight` uses.

    `mode=ro` is what makes the verify and preflight stages safe to run against a file that is already the
    only copy of something: SQLite will not create the file, will not roll a WAL forward, and will not
    checkpoint it into a main file it was handed read-only. Without it, pointing this tool at a name that
    does not exist would *create* an empty database and then report it as a clean one — measured during
    #604's own testing, which is why the mode is not optional here.
    """
    return sqlite3.connect(_ro_uri(path), uri=True)


#: The tables whose absence means the file is not this application's database at all.
CHECKED_TABLES = ("server", "user", "clientkey", "admin_api_token", "requestlog")


def _table_counts(conn: sqlite3.Connection) -> tuple[dict[str, int], list[str]]:
    """Rows in the tables a restore is judged by, and which of them are missing from the file."""
    present = {row[0] for row in conn.execute("select name from sqlite_master where type = 'table'")}
    counts = {
        table: conn.execute(f"select count(*) from {table}").fetchone()[0] if table in present else 0
        for table in CHECKED_TABLES
    }
    return counts, [table for table in CHECKED_TABLES if table not in present]


def check_integrity(path: Path) -> tuple[bool, str, list[str]]:
    """`PRAGMA quick_check`, the tables that have to exist, and the counts worth putting in a log.

    `quick_check` is SQLite's own integrity walk, and it does not read the whole database the way
    `integrity_check` does, so it is what a scheduled run can afford. It answers a *corrupt file*; it says
    nothing about a *wrong file* — a copy of some other application's database, or of a directory nobody
    configured, passes it perfectly. Two things close that gap, and they are not the same failure:

    - this application's tables are **absent** → the file is not this application's database, and the stage
      fails, because a backup that cannot be restored is not a backup;
    - the tables are there but hold **no server row and no user row** → a fresh install, or a second data
      directory nobody configured. That is *said*, not failed: a nightly run on a new install must not report
      corruption, and §8's preflight reports the same file as restorable.

    Returns `(ok, detail, notices)`.
    """
    conn: sqlite3.Connection | None = None
    try:
        conn = _ro_connection(path)
        rows = conn.execute("PRAGMA quick_check").fetchall()
        ok = len(rows) == 1 and rows[0][0] == "ok"
        detail = "quick_check: ok" if ok else "quick_check: " + "; ".join(str(row[0]) for row in rows)
        counts, missing = _table_counts(conn)
        if missing:
            return False, detail + f"; not this application's database - no {', '.join(missing)} table", []
        notices: list[str] = []
        if counts["server"] == 0 and counts["user"] == 0:
            notices.append(
                "no server row and no user row - a fresh install, or a data directory nobody configured: "
                "the file is a valid database of nothing"
            )
        return ok, detail + f"; {sum(counts.values())} rows across {len(CHECKED_TABLES)} checked tables", notices
    except sqlite3.DatabaseError as exc:
        return False, f"unreadable as SQLite: {exc}", []
    finally:
        if conn is not None:
            conn.close()


def dump_backup(source: Path, dest: Path) -> tuple[Path | None, str]:
    """SQLite's online backup API: the only dump that is safe while the router keeps answering.

    Copying `buncha_ai.db` with `cp` while a writer holds it produces a file that is neither the old state
    nor the new one, and a WAL pair left beside it is worse (§8 step 5). The backup API reads page-by-page
    through SQLite's own lock, so the dump is a consistent snapshot and the live file is never touched.

    The source is opened **read-only** (`mode=ro`), which is the whole safety argument for running this on a
    schedule against a live deployment: this tool cannot checkpoint, truncate, or roll forward the file it is
    backing up. The destination is a new stamped path, never an existing one, so no run overwrites a backup.
    `busy_timeout` is set because a hot WAL write during the copy is the ordinary case, not an error.
    """
    if dest.exists():
        return None, f"{dest} already exists - a run never overwrites a backup it did not just write"
    dest.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(_ro_uri(source), uri=True)
    src.execute("PRAGMA busy_timeout=5000")
    dst = sqlite3.connect(str(dest))
    try:
        src.backup(dst)
        return dest, f"wrote {dest.name}"
    except sqlite3.DatabaseError as exc:
        dest.unlink(missing_ok=True)
        return None, f"online backup failed: {exc}"
    finally:
        dst.close()
        src.close()


def copy_off_host(backup: Path, dest_dir: Path) -> tuple[Path | None, str]:
    """Copy the verified dump to a second location, and hash both sides.

    decision 4 of #604 makes this optional and requires the risk to be stated: a backup that lives on the
    same volume as the database it came from survives a bad `UPDATE` and does not survive the volume. The
    hash is what turns "a file appeared over there" into "the same bytes arrived over there".
    """
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / backup.name
    if dest.exists():
        return None, f"{dest} already exists - refusing to replace a copy it did not just write"
    shutil.copy2(backup, dest)
    here, there = _sha256(backup), _sha256(dest)
    if here != there:
        dest.unlink(missing_ok=True)
        return None, f"copy does not match the source (sha256 {here[:12]}… here, {there[:12]}… there)"
    return dest, f"{dest} sha256 {there[:12]}… matches the dump"


def prune(dest_dir: Path, keep: int) -> list[str]:
    """Delete this tool's own old dumps, newest-first, keeping `keep`.

    The name prefix is the whole safety boundary: nothing else in that directory is ever removed, and a
    `--dest` that also holds other files is safe to point at. A schedule that never prunes fills the volume
    that holds the database — which is how a backup policy damages the thing it protects.
    """
    if keep <= 0:
        return []
    dumps = sorted(dest_dir.glob(BACKUP_GLOB), key=lambda path: path.name, reverse=True)
    removed: list[str] = []
    for stale in dumps[keep:]:
        stale.unlink(missing_ok=True)
        removed.append(stale.name)
    return removed


def run(
    data_dir: Path,
    backup_dir: Path,
    *,
    dest: Path | None = None,
    keep: int = DEFAULT_KEEP,
    skip_dump: Path | None = None,
    dry_run: bool = False,
) -> BackupReport:
    """Dump → check the copy → preflight the copy → copy it off-host → prune the old dumps."""
    stamp = _utc_stamp()
    source = data_dir / DB_NAME
    report = BackupReport(
        started_at=datetime.now(UTC).isoformat(timespec="seconds"),
        source=str(source),
    )

    if skip_dump is not None:
        backup = skip_dump
        report.source = str(backup)
        if not backup.exists():
            report.add("dump", False, f"skipped, but {backup} does not exist - there is nothing to audit")
            return report
        report.backup_path = str(backup)
        report.size_bytes = backup.stat().st_size
        report.sha256 = _sha256(backup)
        report.add("dump", True, f"skipped (--skip-dump): auditing the existing file {backup.name}")
    else:
        if not source.exists():
            report.add("dump", False, f"{source} does not exist - nothing to back up")
            return report
        backup, detail = dump_backup(source, backup_dir / f"{Path(DB_NAME).stem}-backup-{stamp}.db")
        report.backup_path = str(backup) if backup else None
        report.add("dump", backup is not None, detail)
        if backup is None:
            return report
        report.size_bytes = backup.stat().st_size
        report.sha256 = _sha256(backup)
    report.add("size", report.size_bytes > 0, f"{report.size_bytes} bytes, sha256 {report.sha256[:12]}…")

    ok, detail, notices = check_integrity(backup)
    report.notices.extend(notices)
    report.add("verify", ok, detail)
    if not ok:
        return report

    preflight_report = inspect_backup(backup)
    report.preflight = lines(preflight_report)
    report.schema_revision = preflight_report.revision
    report.contents = {count.label: count.total for count in preflight_report.counts}
    report.newest_row = preflight_report.newest[0] if preflight_report.newest else None
    report.add(
        "preflight",
        preflight_report.ok,
        f"{preflight_report.revision or 'no revision stamped'}; "
        f"{len(preflight_report.problems)} blocking",
        None if preflight_report.ok else "the copy is kept for inspection; fix what it names, §8",
    )
    if not preflight_report.ok:
        return report

    copied: Path | None = None
    if dest is not None:
        if dest.resolve() == backup.parent.resolve():
            report.add(
                "off-host copy",
                False,
                f"--dest names the directory the dump was just written to ({dest}) - an off-host copy has "
                "to be somewhere else, or left out",
                "reporting this as success would be the lie the whole tool exists to prevent: a copy that "
                "copied nothing, logged as protection",
            )
        else:
            copied, detail = copy_off_host(backup, dest)
            report.off_host_path = str(copied) if copied else None
            report.add("off-host copy", copied is not None, detail)
            if copied is None:
                return report
    else:
        report.add(
            "off-host copy",
            True,
            "skipped: the backup lives on the same volume as the database (decision 4: optional)",
            "a volume loss takes both; pass --dest to a second location to close that",
        )

    if dry_run:
        report.add("retention", True, f"dry run: nothing pruned (would keep the newest {keep} of each)")
    else:
        # Retention runs on both locations. A schedule that prunes only the volume it lives on fills the
        # share it was told to copy to, and a full share is a failed backup.
        locations = list(dict.fromkeys([backup.parent] + ([copied.parent] if copied else [])))
        for directory in locations:
            report.pruned.extend(prune(directory, keep))
        report.add(
            "retention",
            True,
            f"kept the newest {keep} in {', '.join(str(d) for d in locations)}, removed {len(report.pruned)}",
        )
    return report


def render_text(report: BackupReport) -> str:
    """The run as a schedule's log line can be searched for: one stage per line, the blocking one last."""
    out = [f"sqlite backup: {report.source}"]
    for stage in report.stages:
        out.append(f"  {'ok  ' if stage.ok else 'FAIL'} {stage.name}: {stage.detail}")
        if stage.note:
            out.append(f"       - {stage.note}")
    for notice in report.notices:
        out.append(f"  note: {notice}")
    if report.schema_revision:
        out.append(f"  schema revision in the copy: {report.schema_revision}")
    if report.newest_row:
        out.append(f"  copy goes back to: {report.newest_row}")
    if report.contents:
        out.append("  copy holds: " + "; ".join(f"{label} {count}" for label, count in report.contents.items()))
    if report.preflight:
        out.append("  what restore-preflight says about the copy:")
        out.extend(f"    {line}" for line in report.preflight)
    out.append(
        "  verdict: "
        + (
            f"{report.backup_path} is verified and restorable - a restore is the file swap in "
            "docs/deployment.md §8, not this command"
            if report.ok
            else "this run did NOT produce a backup you can trust - the FAIL line above names the stage, "
            "and the file is left in place to inspect"
        )
    )
    return "\n".join(out)


def as_dict(report: BackupReport) -> dict[str, object]:
    return {
        "ok": report.ok,
        "started_at": report.started_at,
        "source": report.source,
        "backup_path": report.backup_path,
        "size_bytes": report.size_bytes,
        "sha256": report.sha256,
        "schema_revision": report.schema_revision,
        "newest_row": report.newest_row,
        "contents": report.contents,
        "off_host_path": report.off_host_path,
        "pruned": report.pruned,
        "notices": report.notices,
        "stages": [
            {"name": stage.name, "ok": stage.ok, "detail": stage.detail, "note": stage.note}
            for stage in report.stages
        ],
        "preflight": report.preflight,
    }


@contextmanager
def pointed_at(data_dir: str | None) -> Iterator[Path]:
    """Honour `--data-dir` the way the other ledger tools do, and put the environment back afterwards.

    `buncha_ai.db` resolves from `BUNCHA_AI_DATA_DIR` through the cached `Settings`, so the variable has to
    be set before anything opens a database — which also means it has to be restored, or a run against a
    scratch directory leaves this process pointing somewhere else (#287's isolation rule).
    """
    previous = os.environ.get("BUNCHA_AI_DATA_DIR")
    if data_dir:
        os.environ["BUNCHA_AI_DATA_DIR"] = str(Path(data_dir).expanduser().resolve())
    get_settings.cache_clear()
    try:
        yield get_settings().data_dir
    finally:
        if previous is None:
            os.environ.pop("BUNCHA_AI_DATA_DIR", None)
        else:
            os.environ["BUNCHA_AI_DATA_DIR"] = previous
        get_settings.cache_clear()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.backup_sqlite",
        description="Take a verified SQLite backup of the router's database (#604).",
    )
    parser.add_argument("--data-dir", default=None,
                       help="where buncha_ai.db lives (default: $BUNCHA_AI_DATA_DIR, which is ./data)")
    parser.add_argument("--backup-dir", default=None,
                       help="where dumps go (default: <data-dir>/backups)")
    parser.add_argument("--dest", default=None,
                       help="optional second location for the verified dump. decision 4 of #604 makes this "
                            "optional, and names what its absence costs: host loss, disk loss, and a "
                            "mistaken delete take the database and its backup together")
    parser.add_argument("--keep", type=int, default=DEFAULT_KEEP,
                       help=f"how many newest dumps to keep in --backup-dir; 0 prunes nothing "
                            f"(default {DEFAULT_KEEP})")
    parser.add_argument("--skip-dump", metavar="FILE", default=None,
                       help="verify and preflight an existing backup file instead of making one")
    parser.add_argument("--dry-run", action="store_true",
                       help="dump, check and copy, but prune nothing")
    parser.add_argument("--json", action="store_true", help="emit the report as JSON")
    args = parser.parse_args(argv)

    with pointed_at(args.data_dir) as data_dir:
        backup_dir = Path(args.backup_dir).expanduser().resolve() if args.backup_dir else data_dir / "backups"
        report = run(
            data_dir,
            backup_dir,
            dest=Path(args.dest).expanduser().resolve() if args.dest else None,
            keep=args.keep,
            skip_dump=Path(args.skip_dump).expanduser().resolve() if args.skip_dump else None,
            dry_run=args.dry_run,
        )

    print(json.dumps(as_dict(report), indent=2) if args.json else render_text(report))
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
