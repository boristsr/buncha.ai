"""Read-only restore preflight: what a backup file is, and whether this instance can take it (#287).

A full database restore is one file operation — replace `$BUNCHA_AI_DATA_DIR/buncha_ai.db` — and
`docs/deployment.md` §8 documents the steps around that copy: stop the router, swap the file, delete the
stale `-wal`/`-shm` pair, align the engine secret, bring the schema forward before booting, then raise the
session epoch. Three of those are *checkable*, and an operator can only check them after the swap if
nothing checks them first: whether the file's schema is behind this build (#257's startup gate refuses to
boot such a database, so a restore would read as a broken image), whether this environment's accepted
engine secrets can read the keys the file holds (#247: those servers answer `server_misconfigured` until
their keys are re-entered), and whether the sidecar deletion is still pending.

So this is that check, run before anything is overwritten. It is **read-only by construction**: the file is
opened through a SQLite URI with `mode=ro`, the live database is never opened at all — only the existence of
its sidecar files is looked at — and no database content is written, so running it cannot damage a backup or
a running deployment. The one thing a WAL reader does touch is the `-shm` coordination file, because
registering a read marker is SQLite's own read path; it holds no database content and step 5 of §8 deletes
the pair regardless. It prints no decrypted key material: key *ids* (#247's non-secret fingerprints), row
counts and timestamps only.

It exits non-zero when the file cannot be read, its schema is behind this build, or a stored engine key
cannot be decrypted here, so a runbook step can be *checked* rather than eyeballed. What it reports
deliberately reuses the shape the gate and the rotation procedure already use — the same revision sentence
`schema_gate` refuses with and the same remedy `engine_keys.REMEDY` gives — so a preflight and the router's
own refusal cannot say two different things about one problem.
"""
from __future__ import annotations

import sqlite3
import sys
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any

from sqlalchemy import create_engine, inspect, text

from .config import DB_NAME, get_settings
from .engine_keys import REMEDY, accepted_keys
from .schema_gate import (
    MIGRATION_COMMAND,
    MISSING_TABLE,
    SchemaSkewError,
    behind_message,
    current_revision,
    gap_message,
    head_revision,
    revision_names,
    schema_gaps,
)
from .security import InvalidToken, decrypt_secret, key_id, unwrap_key

# The file a restore replaces comes from `config.DB_NAME`, so the runbook, the dispatcher's usage line,
# this report and the file the app actually opens are one name and not two. The sidecars are what a
# *backup* is checked against, so `-journal` is not in the list: a snapshot taken off a quiet database
# carries none. #584 deleted the one-shot filename move (#580) that used to carry the full sidecar list,
# so this list is the backup rule itself, not a narrower variant of one elsewhere.
SIDECAR_SUFFIXES = ("-wal", "-shm")

# The variable a key id this box cannot read has to be added to (#247). Spelled out in the report because
# it is the one action that makes a restored fleet readable without re-entering every engine key by hand.
SECRET_VARIABLE = "BUNCHA_AI_ENGINE_SECRET_PREVIOUS"

# What an operator needs to recognise *this* file: the row groups a restore takes back with it, and the
# timestamp that says how far back it goes. Each entry is (reader's label, table, clause that means "still
# in use", word for the retired half) read as one `COUNT(*)` plus a conditional sum, so "12 servers" and
# "12 live + 3 tombstoned" cannot disagree about the same file. `:now` is bound for the token-expiry
# comparison: an admin token that expired after the backup was taken becomes valid again only until it is
# checked, which is what #288 makes visible, so an operator has to be shown how many there are. A `None`
# clause means the group has no live/retired split and is counted as one number.
_COUNTS: tuple[tuple[str, str, str | None, str | None], ...] = (
    ("servers", "server", "deleted_at IS NULL", "tombstoned"),
    ("users", "user", "deleted_at IS NULL", "deleted"),
    ("client keys", "clientkey", "revoked_at IS NULL", "revoked"),
    ("admin tokens", "admin_api_token", "expires_at IS NULL OR expires_at > :now", "expired"),
    ("model rows", "servermodel", "deleted_at IS NULL", "tombstoned"),
    ("virtual profiles", "virtual_profile", "deleted_at IS NULL", "deleted"),
    ("request log rows", "requestlog", None, None),
    ("server edit rows", "serveredit", None, None),
)

# Timestamps to take the newest of, and what each one means to a reader. SQLite stores these as naive UTC
# strings (§2.3), so a lexicographic maximum across tables is the real maximum. The cache tables are left
# out on purpose: `server_metrics`, the pins and the pair table are rewound too, and naming the
# history-bearing rows is what answers the question the report is for — "how far back am I about to go?".
_NEWEST: tuple[tuple[str, str, str], ...] = (
    ("requestlog", "ts", "the last recorded request"),
    ("serveredit", "at", "the last write in a server's edit trail (#243 D)"),
    ("accountedit", "at", "the last credential revocation (#288)"),
    ("user", "created_at", "the newest account"),
    ("server", "created_at", "the newest server"),
    ("clientkey", "created_at", "the newest client key"),
    ("servermodel", "updated_at", "the newest discovered-model change"),
)


@dataclass(frozen=True)
class KeyUsage:
    """One engine-key id present in the backup's server rows, and whether this box can read it (#247)."""

    key_id: str
    rows: int
    accepted: bool
    # True when the id is a secret this environment holds but the stored value still fails to decrypt: a
    # damaged row rather than a rotated secret, which needs re-entering the key, not restoring a secret.
    corrupt: bool = False

    def describe(self) -> str:
        """One line an operator can act on, naming the variable to set or the action to take."""
        if self.accepted and not self.corrupt:
            return f"{self.key_id} ({self.rows} row(s)) - readable here"
        if self.corrupt:
            return (f"{self.key_id} ({self.rows} row(s)) - NOT readable: this box holds that secret but "
                    "the stored value does not decrypt, so the row is damaged rather than mis-keyed")
        return (f"{self.key_id} ({self.rows} row(s)) - NOT readable here: add the secret those rows were "
                f"written under to {SECRET_VARIABLE} and restart, or re-enter each server's engine key "
                "after the restore")


@dataclass(frozen=True)
class RowCount:
    """One row group, split into the half that routes or signs in and the half that has been retired.

    The retired half is named in the group's own words (`tombstoned`, `revoked`, `expired`) because the
    three mean different things to a restore: a tombstoned model row is #229's refusal, a revoked key is
    #288's, and an expired token is only expired until a restore hands it back to a live session.
    """

    label: str
    live: int
    total: int
    retired_word: str | None = None

    def describe(self) -> str:
        if self.total == self.live or not self.retired_word:
            return f"{self.label}: {self.total}"
        return f"{self.label}: {self.live} live + {self.total - self.live} {self.retired_word}"


@dataclass(frozen=True)
class PreflightReport:
    """Everything one read of a backup file says about it, gathered before anything is overwritten."""

    path: Path
    readable: bool
    size_bytes: int = 0
    revision: str | None = None
    head: str | None = None
    gaps: dict[str, list[str]] = field(default_factory=dict)
    keys: tuple[KeyUsage, ...] = ()
    counts: tuple[RowCount, ...] = ()
    newest: tuple[str, str] | None = None      # (timestamp, what it was)
    sidecars: tuple[str, ...] = ()             # present beside the *live* database
    live_path: Path | None = None
    problems: tuple[str, ...] = ()
    notices: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        """True when nothing blocks the restore. A notice is said, not blocking: an unstamped-but-complete
        file is the state #257's gate *serves* (it stamps at boot), so refusing it would be inventing a
        failure the router does not have.
        """
        return not self.problems


def _read_only_engine(path: Path) -> Any:
    """A SQLAlchemy engine over the file opened read-only, creating nothing when it is absent.

    Built from a `sqlite3` URI rather than a SQLAlchemy URL so the mode is unmistakable, and with the path
    percent-encoded because a SQLite URI parses its own path: a directory with a space or a `?` would
    otherwise open a different database than the one the operator named. The engine is sync and never
    touches the app's engine or session factory (#287: the live file must stay unopened).
    """
    target = urllib.parse.quote(Path(path).resolve().as_posix(), safe="/")
    return create_engine("sqlite://",
                         creator=lambda: sqlite3.connect(f"file:{target}?mode=ro", uri=True))


def _counts(conn: Any, tables: set[str], params: dict[str, Any]) -> list[RowCount]:
    """The row groups this file holds, skipping any table a backup predates.

    A missing table is not an error here: it is the gap the schema check reports and `upgrade head` adds
    (#257's tolerant revisions), so counting what exists still tells the operator what they are restoring.
    """
    out: list[RowCount] = []
    for label, table, live_clause, retired_word in _COUNTS:
        if table not in tables:
            continue
        if live_clause is None:
            total = int(conn.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar() or 0)
            out.append(RowCount(label=label, live=total, total=total))
            continue
        row = conn.execute(text(
            f"SELECT COUNT(*), SUM(CASE WHEN {live_clause} THEN 1 ELSE 0 END) FROM {table}"
        ), params).one()
        out.append(RowCount(label=label, live=int(row[1] or 0), total=int(row[0] or 0),
                            retired_word=retired_word))
    return out


def _legacy_id() -> str:
    """The key id a pre-#247 row is read under: the session secret's derivation (#247's compatibility rule)."""
    return key_id(get_settings().session_secret)


def _key_usage(conn: Any, tables: set[str], accepted: dict[str, str]) -> tuple[list[KeyUsage],
                                                                               list[str]]:
    """Which engine-key ids the backup names, and whether this environment can read them (#247).

    The test is a real decrypt of one sample row per id, not a set-membership check: an id can match a
    secret this box holds while the ciphertext is still garbage, and that is a damaged row with a
    different fix. Only one row per id is decrypted — the answer is per key, decrypting every row buys
    nothing, and a failure is caught rather than printed with a plaintext in its traceback.
    """
    if "server" not in tables:
        return [], []
    stored_rows = conn.execute(text(
        "SELECT engine_api_key_enc FROM server WHERE engine_api_key_enc IS NOT NULL"
    )).scalars().all()
    per_id: dict[str, int] = {}
    sample: dict[str, str] = {}
    for stored in stored_rows:
        key, _ = unwrap_key(str(stored))
        found = key or _legacy_id()
        per_id[found] = per_id.get(found, 0) + 1
        sample.setdefault(found, str(stored))

    usage: list[KeyUsage] = []
    problems: list[str] = []
    for found in sorted(per_id):
        corrupt = False
        if found in accepted:
            try:
                decrypt_secret(accepted[found], sample[found])
            except (InvalidToken, ValueError):
                corrupt = True
        usage.append(KeyUsage(key_id=found, rows=per_id[found], accepted=found in accepted,
                              corrupt=corrupt))
        if found not in accepted or corrupt:
            problems.append(f"{per_id[found]} server row(s) name engine key {found}, which this "
                            f"environment cannot read. {REMEDY}")
    return usage, problems


def _newest_row(conn: Any, tables: set[str]) -> tuple[str, str] | None:
    """The newest timestamp in the file and what it was, so the report can say how far back it goes."""
    best: tuple[str, str] | None = None
    for table, column, meaning in _NEWEST:
        if table not in tables:
            continue
        columns = {c["name"].lower() for c in inspect(conn).get_columns(table)}
        if column not in columns:
            continue
        value = conn.execute(text(f"SELECT MAX({column}) FROM {table}")).scalar()
        if value is None:
            continue
        stamp = str(value)
        if best is None or stamp > best[0]:
            best = (stamp, f"{table}.{column} - {meaning}")
    return best


def inspect_backup(path: Path) -> PreflightReport:
    """Read one backup file and report what restoring it would do on this instance.

    Never raises for a bad file: an unreadable target is a report with `readable=False` and one problem, so
    the exit code and the printed lines cannot disagree about what happened. A backup from an older build
    may lack tables this build has; those are reported as schema gaps for `upgrade head` to add rather than
    crashing the read.
    """
    target = Path(path)
    live = get_settings().data_dir / DB_NAME
    sidecars = tuple(suffix for suffix in SIDECAR_SUFFIXES if Path(f"{live}{suffix}").exists())
    if not target.is_file():
        return PreflightReport(
            path=target, readable=False, sidecars=sidecars, live_path=live,
            problems=(f"{target} is not a readable file - the preflight opens nothing and writes "
                      "nothing, so it restored nothing either",),
        )
    size = target.stat().st_size
    engine = _read_only_engine(target)
    try:
        with engine.connect() as conn:
            revision = current_revision(conn)
            head = head_revision()
            known = revision_names()
            gaps, _extra = schema_gaps(conn)
            tables = {name.lower() for name in inspect(conn).get_table_names()}
            counts = _counts(conn, tables, {"now": _now_text()})
            usage, key_problems = _key_usage(conn, tables, accepted_keys())
            newest = _newest_row(conn, tables)
    except SchemaSkewError as exc:
        # The gate raises for a forked revision chain or a multi-row `alembic_version`. Both mean the file
        # cannot be read as one database, which is the same refusal in a different shape, so it is
        # reported as the problem it is instead of being half-read.
        return PreflightReport(path=target, readable=True, size_bytes=size, sidecars=sidecars,
                               live_path=live, problems=(str(exc),))
    finally:
        engine.dispose()

    problems: list[str] = []
    notices: list[str] = []
    if gaps:
        problems.append(gap_message(revision, head, gaps))
    elif revision is None:
        # Not a failure on its own: #257's gate stamps a complete-but-unstamped database at boot rather
        # than refusing it, so blocking here would invent a failure the router does not have. It is still
        # said, because the runbook migrates before starting and an operator who finds no revision row
        # would otherwise conclude the backup came from a build that never stamped one.
        stamped_at = head or "the head of this build's chain"
        notices.append(
            f"{target.name} carries no `alembic_version` row while every table and column this build "
            f"needs is present. Startup would stamp it at {stamped_at} rather than replay the baseline "
            "(§6's bootstrap trap); run the migration anyway, because that is the order §8's runbook "
            "uses and it is the one that checks the columns."
        )
    elif head is not None and revision != head:
        if known is not None and revision not in known:
            problems.append(
                f"{target.name} is stamped at revision {revision}, which this build's revision chain does "
                "not contain: the backup comes from a *newer* build, so the answer is to upgrade the build. "
                f"Running `{MIGRATION_COMMAND}` would migrate the restored file the wrong way."
            )
        else:
            # The gate's own sentence, unchanged: after the swap the restored file *is* the live one, so
            # the URL it names is the file the command has to run against. Paraphrasing it here would put
            # two instructions for one problem in front of an operator mid-restore (#257).
            problems.append(f"restoring {target.name} would leave the live database behind this build. "
                            + behind_message(revision, head))

    problems.extend(key_problems)
    return PreflightReport(
        path=target, readable=True, size_bytes=size, revision=revision, head=head, gaps=dict(gaps),
        keys=tuple(usage), counts=tuple(counts), newest=newest, sidecars=sidecars, live_path=live,
        problems=tuple(problems), notices=tuple(notices),
    )


def _now_text() -> str:
    """`utcnow` in the shape SQLite stores, so a bound parameter compares against the stored strings."""
    from .models import utcnow  # local: this module is imported by the CLI, not only by the app

    return utcnow().strftime("%Y-%m-%d %H:%M:%S.%f")


def _gap_text(gaps: dict[str, list[str]]) -> str:
    if not gaps:
        return "none"
    return "; ".join(
        f"{table}: {', '.join(columns) if columns != [MISSING_TABLE] else 'the table itself'}"
        for table, columns in gaps.items()
    )


def lines(report: PreflightReport) -> list[str]:
    """The report as an operator reads it: one fact per line, and the blocking ones last."""
    out = [f"restore preflight: {report.path}"]
    if not report.readable:
        out.append("  file: not readable")
        return out + [f"  ! {problem}" for problem in report.problems]

    out.append(f"  file: readable, {report.size_bytes / 1024:.0f} KiB")
    needed = f" (this build needs {report.head})" if report.head else ""
    out.append(f"  schema revision: {report.revision or 'none stamped'}{needed}")
    out.append(f"  schema gaps: {_gap_text(report.gaps)}")
    if report.keys:
        out.append("  engine keys in the backup's server rows:")
        out.extend(f"    {usage.describe()}" for usage in report.keys)
    else:
        out.append("  engine keys in the backup's server rows: none stored")
    if report.counts:
        out.append("  contents: " + "; ".join(count.describe() for count in report.counts))
    if report.newest:
        out.append(f"  newest row: {report.newest[0]} ({report.newest[1]}) - a restore rewinds history to "
                   "this point, and everything created after it disappears")
    if report.live_path is not None:
        out.append(f"  live database: {report.live_path}")
        if report.sidecars:
            named = ", ".join(f"{report.live_path}{suffix}" for suffix in report.sidecars)
            out.append(f"    sidecars present: {named} - stop the router, replace the file, then delete "
                       "these: a WAL pair from the replaced database reconciles against a main file it was "
                       "never written against (§8)")
        else:
            out.append("    no -wal/-shm beside the live database - nothing to delete after the swap")
    if report.notices:
        out.append("  note:")
        out.extend(f"    - {notice}" for notice in report.notices)
    if report.problems:
        out.append("  blocking:")
        out.extend(f"    ! {problem}" for problem in report.problems)
    else:
        out.append(f"  verdict: restorable as it stands - stop the router, replace {DB_NAME}, delete any "
                   "-wal/-shm beside it, align BUNCHA_AI_ENGINE_SECRET if the ids above name another key, "
                   "then start the router and raise the session epoch (§8)")
    out.append("  what a file restore rolls back: accounts, passwords, client keys, admin tokens, tunnel "
               "tokens, request history, pins, route-gap memory, and every row of a server's edit trail - "
               "so an administrator's write made after the backup is gone from its owner's history and the "
               "owner cannot tell the history itself was replaced (#243 D). §8 lists the consequences.")
    return out


def preflight(argv: list[str], out: IO[str] | None = None) -> int:
    """`buncha-ai restore-preflight <backup.db>`: print the report, exit non-zero when it blocks.

    Returns rather than raising so the dispatcher owns the process exit, and takes `out` so a test can read
    the lines without capturing stdio.
    """
    stream = out or sys.stdout
    if len(argv) != 1:
        stream.write("restore preflight needs exactly one argument: the backup file to inspect\n")
        return 2
    report = inspect_backup(Path(argv[0]))
    for line in lines(report):
        stream.write(line + "\n")
    return 0 if report.ok else 1
