"""Watch the dependency ceilings that are holding a package back (#456).

`packages/router/pyproject.toml` carries a deliberate version ceiling: `sqlalchemy<2.1.5`, because 2.1.5's
pool reordering turns an aborted SQLite session teardown into a hang through a bug in aiosqlite
(`omnilib/aiosqlite#403`, fix in PR #404). The ceiling is #455's ruling and #453 measured it. What #456
noticed is the second half: **nothing notices when the reason for the ceiling goes away.** A ceiling with no
watcher survives every later refresh by inertia, and #453 already showed what the pinned half of a lock
costs — four advisories sat in the shipped lock until someone asked.

A scheduled CI job is not available for this repository: the Gitea primary runs no Actions runner (that is
#599's open half), and GitHub's `schedule:` trigger only fires from a repository's default branch, which on
the mirror carries no workflow at all. So the watcher's clock is the test suite — see
`tests/test_upstream_watch.py`, which goes red when a ceiling has not been checked within its window. That
makes the check something a contributor is made to do rather than something someone remembers to do.

    python -m scripts.upstream_watch                 # every ceiling, live, text
    python -m scripts.upstream_watch --json          # machine-readable
    python -m scripts.upstream_watch --ceiling aiosqlite

Live reads only: PyPI's JSON API and the GitHub issue endpoint. Nothing here writes a lock, edits
`pyproject.toml`, or changes a dependency — a ceiling is lifted by a commit, by a person, following the
steps on #456. The verdict names those steps rather than inventing a shorter path.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
PYPROJECT = REPO / "packages" / "router" / "pyproject.toml"

# How long a ceiling may go un-checked before the suite says so. Not a tuning knob: it is the interval at
# which #456's "someone will notice" is true. Sixty days is two dependency-refresh cycles.
CHECK_WINDOW_DAYS = 60

# Verdicts, in the order a reader acts on them.
HOLD = "hold"  # the upstream fix has not shipped: the ceiling stays exactly where it is
CHECK = "check"  # a new upstream release exists, but it is not confirmed to carry the fix
LIFT = "lift"  # upstream says it is fixed: #456's steps 2-5 apply
UNREACHABLE = "unreachable"  # upstream could not be read: no verdict, and the run says so


@dataclass(frozen=True)
class Ceiling:
    """One pinned-below-latest dependency, and the upstream fact that would release it."""

    #: The package the ceiling is *on* (what `pyproject.toml` caps).
    capped: str
    #: The ceiling as it is spelled in `pyproject.toml`, e.g. `<2.1.5`.
    ceiling: str
    #: The package whose release is the thing to watch — often not the capped one.
    watch_package: str
    #: Newest upstream release known to still contain the bug. "Newer than this" is the whole signal.
    last_known_bad: str
    #: Upstream issue that records the bug, `owner/repo#number`.
    upstream_issue: str
    #: Upstream pull request that carries the fix.
    upstream_pr: str
    #: The ticket that owns lifting the ceiling.
    ticket: int
    #: Why the ceiling exists, in one line: what breaks if it is lifted early.
    reason: str
    #: Last date the live check was actually run, and what it found. Bumping this *is* the maintenance.
    checked_on: date
    checked_said: str = field(default="")

    @property
    def days_since_check(self) -> int:
        return (date.today() - self.checked_on).days

    @property
    def overdue(self) -> bool:
        return self.days_since_check > CHECK_WINDOW_DAYS

    @property
    def issue_url(self) -> str:
        return f"https://github.com/{self.upstream_issue}"

    @property
    def pr_url(self) -> str:
        return f"https://github.com/{self.upstream_pr}"


CEILINGS: tuple[Ceiling, ...] = (
    Ceiling(
        capped="sqlalchemy",
        ceiling="<2.1.5",
        watch_package="aiosqlite",
        last_known_bad="0.22.1",
        upstream_issue="omnilib/aiosqlite#403",
        upstream_pr="omnilib/aiosqlite#404",
        ticket=456,
        reason=(
            "sqlalchemy 2.1.5 reorders the pool teardown so an aborted SQLite session closes through "
            "aiosqlite's stop-while-close path and never returns (#453 traced it; the router's own "
            "session_scope guard is what bounds it today)"
        ),
        checked_on=date(2026, 12, 9),
        checked_said=(
            "aiosqlite 0.22.1 is still the newest release and contains the bug; #403 open, PR #404 open "
            "and unmerged; sqlalchemy latest 2.1.10, i.e. the ceiling is holding back six releases"
        ),
    ),
)


# --------------------------------------------------------------------------- live reads


def fetch_json(url: str, timeout: float = 15.0) -> dict[str, Any]:
    """GET a JSON object. Both endpoints the watcher reads answer with an object, not an array."""
    import httpx

    resp = httpx.get(url, timeout=timeout, headers={"Accept": "application/vnd.github+json"})
    resp.raise_for_status()
    payload = resp.json()
    if not isinstance(payload, dict):
        raise ValueError(f"{url} returned {type(payload).__name__}, not a JSON object")
    return payload


def pypi_latest(package: str) -> str:
    """Newest version PyPI lists for `package`, from the same endpoint #456's log names."""
    data = fetch_json(f"https://pypi.org/pypi/{package}/json")
    return str(data["info"]["version"])


def github_state(owner_repo_number: str) -> tuple[str, bool | None]:
    """Upstream state as `(state, merged)`: `merged` is None for a plain issue, True/False for a PR.

    The issues endpoint answers for both, and a PR carries `pull_request.merged_at` (null until merged),
    which is the difference between "a fix exists as a branch" and "the fix is in the releases".
    """
    owner_repo, _, number = owner_repo_number.partition("#")
    data = fetch_json(f"https://api.github.com/repos/{owner_repo}/issues/{number}")
    state = str(data.get("state", "unknown"))
    pull = data.get("pull_request")
    merged = None if pull is None else bool(pull.get("merged_at"))
    return state, merged


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(int(p) for p in re.findall(r"\d+", version)) or (0,)


def newer(candidate: str, reference: str) -> bool:
    return _version_key(candidate) > _version_key(reference)


def verdict(
    ceiling: Ceiling,
    *,
    latest: str,
    issue_state: str,
    pr_merged: bool | None,
) -> tuple[str, str]:
    """Decide from the upstream facts alone, so the decision is testable without a network call.

    Two facts, and the difference between them is the whole ticket: a newer upstream *release* is not an
    upstream *fix*, and a closed issue is not a merged fix. An issue closed while its PR is still open was
    closed as wontfix, stale, or a duplicate - none of which ship anything - so that reads CHECK, not LIFT.
    """
    shipped = newer(latest, ceiling.last_known_bad)
    if not shipped:
        return HOLD, (
            f"{ceiling.watch_package} {latest} is not newer than {ceiling.last_known_bad}: the release that "
            f"fixes {ceiling.upstream_issue} has not happened. Ceiling {ceiling.ceiling} stays."
        )
    if pr_merged is True:
        return LIFT, (
            f"{ceiling.watch_package} {latest} is newer than {ceiling.last_known_bad} and "
            f"{ceiling.upstream_pr} is merged. Confirm the diff, then follow #{ceiling.ticket} steps 2-5: "
            f"drop the {ceiling.ceiling} ceiling, re-lock, run tests/test_session_cancel_teardown.py "
            "standalone, then the long set, then the quick set, then re-scan the lock against OSV."
        )
    if pr_merged is None and issue_state == "closed":
        return LIFT, (
            f"{ceiling.watch_package} {latest} is newer than {ceiling.last_known_bad} and "
            f"{ceiling.upstream_issue} is closed. No fix PR is tracked, so confirm what closed it, then "
            f"follow #{ceiling.ticket} steps 2-5."
        )
    return CHECK, (
        f"{ceiling.watch_package} {latest} is newer than {ceiling.last_known_bad}, but "
        f"{ceiling.upstream_pr} is not merged and {ceiling.upstream_issue} is {issue_state}: a release "
        "exists that may carry the fix. Read its diff (#456 step 1) before believing it."
    )


def inspect(
    ceiling: Ceiling,
    *,
    latest: Callable[[str], str] = pypi_latest,
    upstream: Callable[[str], tuple[str, bool | None]] = github_state,
) -> dict[str, object]:
    """One ceiling's live state. A failed upstream read is a *verdict*, never a silence (#456).

    `HOLD` and `LIFT` are both claims about the world. An unreachable upstream is neither: a watcher that
    shrugs when it cannot read would keep a stale ceiling in place for exactly the reason #456 was filed.
    """
    try:
        latest_version = latest(ceiling.watch_package)
        issue_state, _ = upstream(ceiling.upstream_issue)
        pr_state, pr_merged = upstream(ceiling.upstream_pr)
    except Exception as exc:  # reported, not raised: a run must finish for every ceiling
        return {
            "capped": ceiling.capped,
            "ceiling": ceiling.ceiling,
            "watch": ceiling.watch_package,
            "watch_last_known_bad": ceiling.last_known_bad,
            "issue": ceiling.upstream_issue,
            "pr": ceiling.upstream_pr,
            "verdict": UNREACHABLE,
            "why": f"upstream read failed ({type(exc).__name__}: {exc}) — no verdict; re-run before deciding.",
            "ticket": ceiling.ticket,
            "checked_on": ceiling.checked_on.isoformat(),
            "days_since_check": ceiling.days_since_check,
            "overdue": ceiling.overdue,
        }
    state, why = verdict(ceiling, latest=latest_version, issue_state=issue_state, pr_merged=pr_merged)
    return {
        "capped": ceiling.capped,
        "ceiling": ceiling.ceiling,
        "watch": ceiling.watch_package,
        "watch_latest": latest_version,
        "watch_last_known_bad": ceiling.last_known_bad,
        "issue": ceiling.upstream_issue,
        "issue_state": issue_state,
        "pr": ceiling.upstream_pr,
        "pr_state": pr_state,
        "pr_merged": pr_merged,
        "verdict": state,
        "why": why,
        "ticket": ceiling.ticket,
        "checked_on": ceiling.checked_on.isoformat(),
        "days_since_check": ceiling.days_since_check,
        "overdue": ceiling.overdue,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Check the dependency ceilings against upstream (#456).")
    parser.add_argument("--json", action="store_true", help="print JSON instead of text")
    parser.add_argument("--ceiling", help="watch only this package (the capped one or the watched one)")
    parser.add_argument("--offline", action="store_true", help="print the declared state without any fetch")
    args = parser.parse_args()

    wanted = CEILINGS if not args.ceiling else tuple(c for c in CEILINGS if args.ceiling in (c.capped, c.watch_package))
    if not wanted:
        named = ", ".join(f"{c.capped}/{c.watch_package}" for c in CEILINGS)
        parser.error(f"no ceiling named {args.ceiling!r}. Known: {named}")

    results: list[dict[str, object]] = []
    for ceiling in wanted:
        if args.offline:
            results.append(
                {
                    "capped": ceiling.capped,
                    "ceiling": ceiling.ceiling,
                    "watch": ceiling.watch_package,
                    "verdict": "declared",
                    "why": ceiling.checked_said,
                    "ticket": ceiling.ticket,
                    "checked_on": ceiling.checked_on.isoformat(),
                    "days_since_check": ceiling.days_since_check,
                    "overdue": ceiling.overdue,
                }
            )
            continue
        results.append(inspect(ceiling))

    if args.json:
        print(json.dumps({"window_days": CHECK_WINDOW_DAYS, "ceilings": results}, indent=2))
    else:
        print(f"Dependency ceilings ({len(results)} watched, check window {CHECK_WINDOW_DAYS} days)\n")
        for r in results:
            head = f"  {r['capped']} {r.get('ceiling', '')}  ← watching {r['watch']}  (#{r['ticket']})"
            print(head)
            print(f"    verdict: {r['verdict']}")
            print(f"    {r['why']}")
            if r.get("checked_on"):
                late = " OVERDUE" if r.get("overdue") else ""
                print(f"    last checked {r['checked_on']} ({r['days_since_check']} d ago){late}")
            print()
    actionable = {LIFT, CHECK, UNREACHABLE}
    return 1 if any(r.get("overdue") or r.get("verdict") in actionable for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
