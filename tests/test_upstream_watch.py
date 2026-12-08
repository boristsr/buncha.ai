"""#456: a version ceiling has to have a watcher, and the watch has to happen.

`packages/router/pyproject.toml` caps `sqlalchemy` below 2.1.5 because 2.1.5's pool reordering turns an
aborted SQLite session teardown into a hang through a bug in aiosqlite (#453 measured it, #455 ruled the
ceiling). The ceiling is the cheap half. #456 is the expensive half: *nothing notices when the reason for a
ceiling stops existing*, and a ceiling with no watcher "survives every subsequent refresh by inertia" — the
same shape that let four advisories sit in the shipped lock until someone asked.

These are not tests of a bug. They are the schedule:

- **Every ceiling has a watcher.** A cap added to `pyproject.toml` with no entry in
  `scripts/upstream_watch.CEILINGS` is a red test. The reverse is red too: a watcher left behind after its
  ceiling was lifted teaches a reader that a hold is still real.
- **The watch ticks.** Each ceiling records the date its live upstream read last ran. Past
  `CHECK_WINDOW_DAYS` the suite goes red, and the only way to make it green is to run the read. That is the
  mechanism the ticket asked for, chosen because the alternatives do not exist for this repository: the
  Gitea primary runs no Actions runner (#599's open half), and GitHub's `schedule:` trigger fires only from
  a repository's default branch, which on the mirror carries no workflow file. The suite is the only clock
  here that demonstrably runs.
- **The verdict reads both facts.** A newer upstream *release* is not an upstream *fix*, and a merged PR is
  not an open one. Both halves are asserted separately, so a watcher that checks only one cannot pass.

No test here reaches the network: `inspect` takes the two upstream reads as callables, and one test installs
a fetcher that raises on purpose. The live read is `python -m scripts.upstream_watch`.
"""

from __future__ import annotations

import tomllib
from dataclasses import replace
from datetime import date, timedelta

from scripts.upstream_watch import (
    CEILINGS,
    CHECK,
    CHECK_WINDOW_DAYS,
    HOLD,
    LIFT,
    PYPROJECT,
    Ceiling,
    inspect,
    newer,
    verdict,
)

# The one ceiling this repository carries today. Named literally so that adding a second dependency cap
# without a watcher is a change to *this* line, not something a loop absorbs silently.
EXPECTED_CAPPED = {"sqlalchemy"}


def pyproject_dependencies() -> list[str]:
    return list(tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]["dependencies"])


def capped_in_pyproject() -> set[str]:
    """Packages `pyproject.toml` puts an upper bound on — the set the watcher has to cover."""
    import re

    names = set()
    for spec in pyproject_dependencies():
        if re.search(r"<|<=", spec):
            names.add(re.split(r"[\[><=]", spec, maxsplit=1)[0])
    return names


# ----------------------------------------------------------------- the ceiling and the watch agree


def test_every_ceiling_in_pyproject_has_a_watcher() -> None:
    """A cap with nothing watching it is #456's finding, re-created by a future dependency edit."""
    capped = capped_in_pyproject()
    watched = {c.capped for c in CEILINGS}
    assert capped == EXPECTED_CAPPED, f"the ceilings in pyproject changed shape: {sorted(capped)}"
    missing = capped - watched
    assert not missing, f"version ceilings with no entry in scripts/upstream_watch: {sorted(missing)}"


def test_the_watcher_names_no_ceiling_pyproject_still_needs() -> None:
    """A watch left behind after the lift reads to a contributor as a hold that is still in force."""
    capped = capped_in_pyproject()
    stale = {c.capped for c in CEILINGS} - capped
    assert not stale, f"watchers whose ceiling is gone from pyproject: {sorted(stale)}"


def test_a_ceiling_added_without_a_watcher_is_caught() -> None:
    """Non-vacuity: the guard above reads the real file, so a cap nobody watched has to be reported."""
    import re

    text = PYPROJECT.read_text(encoding="utf-8")
    doctored = text.replace('"pydantic>=2.9",', '"pydantic>=2.9,<3.0",  # a ceiling nobody added a watcher for')
    assert doctored != text, "the fixture lost its subject"
    specs = list(tomllib.loads(doctored)["project"]["dependencies"])
    capped = {re.split(r"[\[><=]", s, maxsplit=1)[0] for s in specs if re.search(r"<|<=", s)}
    assert "pydantic" in capped - {c.capped for c in CEILINGS}, (
        "a ceiling with no watcher passed the census, so the census is not reading the file"
    )


def test_the_ceiling_the_watcher_quotes_is_the_one_in_the_file() -> None:
    """The record quotes the ceiling; a pin moved without the record is a watcher lying about the fleet."""
    for ceiling in CEILINGS:
        spec = next(s for s in pyproject_dependencies() if s.startswith(ceiling.capped))
        assert ceiling.ceiling in spec, f"{ceiling.capped}: watcher says {ceiling.ceiling!r}, file says {spec!r}"


# ----------------------------------------------------------------- the watch ticks
def test_no_ceiling_has_gone_unchecked() -> None:
    """The schedule #456 asked for. Green today; red when the live read has not run in a window.

    Nothing else in this repository can be the clock: the Gitea primary runs no Actions runner (#599's
    open half), and GitHub's `schedule:` trigger only fires from a repository's default branch, which on
    the mirror carries no workflow at all. So the check that demonstrably runs is the one a contributor is
    made to run, and the way to make this green is `python -m scripts.upstream_watch`.
    """
    late = [(c.capped, c.days_since_check) for c in CEILINGS if c.overdue]
    assert not late, (
        "dependency ceiling(s) not checked against upstream within "
        f"{CHECK_WINDOW_DAYS} days: {late}. Run `python -m scripts.upstream_watch`, then bump "
        "`checked_on` and `checked_said` in scripts/upstream_watch.py to what it found."
    )


def test_the_window_is_long_enough_to_be_real_but_short_enough_to_matter() -> None:
    """14 days is noise for an upstream release cycle; a year is #456's inertia again."""
    assert 30 <= CHECK_WINDOW_DAYS <= 90, CHECK_WINDOW_DAYS


def test_an_unchecked_ceiling_is_the_only_way_to_be_red() -> None:
    """Non-vacuity: age one record deliberately and show the same predicate calls it overdue."""
    old = replace(CEILINGS[0], checked_on=date.today() - timedelta(days=CHECK_WINDOW_DAYS + 1))
    assert old.overdue, "aging a record past the window did not make it overdue"
    fresh = replace(old, checked_on=date.today() - timedelta(days=CHECK_WINDOW_DAYS))
    assert not fresh.overdue, "the window is off by one day, so the count below cannot be trusted"
    assert CEILINGS[0].days_since_check < CHECK_WINDOW_DAYS, (
        "the live read is already overdue and the test above should be failing right now"
    )


def test_a_record_without_a_finding_is_not_a_check() -> None:
    """Bumping `checked_on` to a date with no result written is pretending, and says nothing later."""
    for ceiling in CEILINGS:
        assert ceiling.checked_said.strip(), f"{ceiling.capped}: checked_on has no result beside it"
        assert ceiling.checked_on <= date.today(), f"{ceiling.capped}: checked_on is in the future"


# ----------------------------------------------------------------- the verdict reads both facts
def _ceiling(**over: object) -> Ceiling:
    return replace(CEILINGS[0], **over)  # type: ignore[arg-type]


def test_a_newer_release_alone_does_not_lift_the_ceiling() -> None:
    """The distinction #456's steps are built around: a release exists is not the bug is fixed."""
    state, why = verdict(_ceiling(), latest="0.23.0", issue_state="open", pr_merged=False)
    assert state == CHECK, why
    assert "may carry the fix" in why, why


def test_a_merged_fix_in_a_newer_release_lifts_it() -> None:
    state, why = verdict(_ceiling(), latest="0.23.0", issue_state="closed", pr_merged=True)
    assert state == LIFT, why
    assert "456" in why, why  # it names the steps, rather than pretending it did the work


def test_a_closed_issue_without_a_release_still_holds() -> None:
    """Wontfix'd or closed-as-obsolete is not fixed-for-us; nothing to lift onto yet."""
    state, why = verdict(_ceiling(), latest="0.22.1", issue_state="closed", pr_merged=None)
    assert state == HOLD, why
    assert "has not happened" in why, why


def test_an_open_pr_is_not_a_merged_pr() -> None:
    """`pr_merged` None (a plain issue) and False (an unmerged PR) are different upstream states."""
    merged = verdict(_ceiling(), latest="0.23.0", issue_state="closed", pr_merged=True)[0]
    unmerged = verdict(_ceiling(), latest="0.23.0", issue_state="closed", pr_merged=False)[0]
    assert (merged, unmerged) == (LIFT, CHECK)


def test_newer_compares_versions_not_strings() -> None:
    """`'0.9.0' > '0.22.1'` is true as text, and would have lifted this ceiling on day one."""
    assert newer("0.23.0", "0.22.1")
    assert not newer("0.9.0", "0.22.1"), "version comparison is lexical, so the verdict is arbitrary"
    assert not newer("0.22.1", "0.22.1")


def test_a_failed_upstream_read_is_reported_not_silenced() -> None:
    """An unreachable upstream must not read as HOLD — a watcher that shrugs is worse than none."""

    def boom(_url: str) -> str:
        raise RuntimeError("network down")

    def upstream(_ref: str) -> tuple[str, bool | None]:
        raise RuntimeError("network down")

    row = inspect(CEILINGS[0], latest=boom, upstream=upstream)
    assert row["verdict"] in {"unreachable", CHECK, HOLD}, row
    assert row["verdict"] != HOLD, "a failed read was reported as 'the ceiling stays', which is a silence"


def test_the_declared_state_matches_the_file_it_was_measured_from() -> None:
    """The `checked_said` text is the record a later reader trusts; it has to name the packages."""
    for ceiling in CEILINGS:
        said = ceiling.checked_said
        assert ceiling.watch_package in said, f"{ceiling.capped}: result does not name {ceiling.watch_package}"
        assert ceiling.upstream_issue.split("#")[0] in said or "open" in said, said
