"""**The residency floor reports a decision, not a countdown** (#618).

#480's slice floor is a rule about a *run*: a boundary has fired — the clock, the reply count, or
#446's queue — but the conversation holding the pair has not yet been given the replies the ruling
says a run must get before its machine may be taken away. While that is true the floor applies, and
`hold_before_dispatch` answers it. It answers it again on every one of the waiting caller's re-asks,
because #441 is right that a held caller must re-ask rather than sleep one computed number: a wait
computed while the owner is generating has to be able to end the instant the owner finishes.

That design is correct and this file does not touch it. What it costs is that the same answer, with a
smaller `wait_ms` on each line, is written four times a second for as long as the floor holds, and on
the live fleet the log paid for it. Reading the `box-anon` container's log on 2026-12-09 (build
`dev-ecfef24`), over the 500 lines the log API will return — 5½ minutes of a quiet panel:

| lines | message |
|---|---|
| 140 | uvicorn access lines |
| **71** | **`conv_residency_slice_floor`** |
| 66 | `discovery_ok` |
| 4 | `conv_residency_slice_end` |

One routing decision was 14 % of everything the router writes, produced by **two** conversations, and
was 18 : 1 against its own terminal event — the line that says a held pair was actually released. Two
consequences, both measured in that window: the events that say anything new sat below a countdown
nobody reads, and 500 lines was all the tail any reader could reach, so evidence of a boot or a
deploy older than that was already gone. This is how the finding surfaced — reaching for post-deploy
log evidence and finding the boot had scrolled out.

The floor's repeats are also the least informative lines in the file. The countdown is `wait_ms`, and
#446 already writes `residency_wait_ms`, `residency_wait_bound` and `residency_pair_waiters` **once
per request** onto the ledger row, which is where a per-wait total belongs.

So: the first application of a floor decision is INFO; a repeat of the *same* decision is DEBUG; a
decision whose two bounds changed is a new decision and is INFO again. The decision itself — the
`ResidencyHold` the caller acts on — must not change between the first ask and the twelfth, which is
what the third test here pins, because that is the risk this whole change carries.
"""
from __future__ import annotations

import contextlib
import pathlib
import re

from buncha_ai.config import get_settings
from buncha_ai.routing import residency
from buncha_ai.routing.conversation import ConvIdentity
from buncha_ai.routing.residency import (
    HOLD_BOUND_CAP,
    HOLD_BOUND_GRACE,
    SLICE_BOUND_CLOCK,
    residency_planner,
)

_SRC = pathlib.Path(__file__).resolve().parent.parent / "packages" / "router" / "src" / "buncha_ai"
_RESIDENCY = _SRC / "routing" / "residency.py"

# A rig scaled to the shape, not to the shipped numbers (`test_page_payload.py` pins those). What has
# to hold: the window is the first boundary to fire, the reply floor is above the run so the floor —
# not the release — is the branch under test, and the hold cap is far enough away that a
# `hold-cap`-bounded wait here means "nothing measured", not "the ceiling arrived".
_KNOBS = {
    "conv_residency_enabled": True,
    "conv_shadow_enabled": True,
    "conv_residency_floor_chars": 1_000,
    "conv_residency_window_s": 1.0,
    "conv_residency_slice_replies": 8,
    "conv_residency_slice_floor_replies": 3,
    "conv_residency_grace_s": 5.0,
    "conv_residency_hold_cap_s": 10.0,
    "conv_residency_enforce_ratio": 0.0,
}


@contextlib.contextmanager
def _settings(**overrides):
    """Override live settings on the cached instance (restored afterwards)."""
    s = get_settings()
    prev = {k: getattr(s, k) for k in overrides}
    for k, v in overrides.items():
        setattr(s, k, v)
    try:
        yield
    finally:
        for k, v in prev.items():
            setattr(s, k, v)


@contextlib.contextmanager
def _planner(**overrides):
    """Planner state isolated to one test, with the residency knobs pinned to given values."""
    residency_planner.clear()
    with _settings(**{**_KNOBS, **overrides}):
        yield
    residency_planner.clear()


def _conv(conv_id: str, chain_chars: int = 40_000) -> ConvIdentity:
    return ConvIdentity(conversation_id=conv_id, turn_no=1, prefix_blocks=0, chain_chars=chain_chars)


def _floor_lines(logs, level: str) -> list[dict]:
    return [e for e in logs if e.get("event") == "conv_residency_slice_floor"
            and e.get("log_level") == level]


class _Recorder:
    """The residency module's logger, replaced for one test's window, writing to a list.

    This is deliberately not `structlog.testing.capture_logs`. Two separate parts of the real config
    make a capture window lie in a full-suite run, which is the defect #631 was filed for: the file
    passed alone and failed three tests after `tests/test_residency_enforcement.py`, reporting
    `_floor_lines([], "info")` under an assertion that blamed a *repeat* — so a silent capture read as
    the loudest possible failure.

    * **The bound logger does not look at the new processors.** `configure_logging()` sets
      `cache_logger_on_first_use=True`, so `routing/residency.py`'s module-level logger binds its
      processor chain on its first use. Once any test has booted the app, that happened thousands of
      tests earlier. `capture_logs()` swaps the processor list; the cached logger never consults it.
      The lines keep printing — the #631 report's captured stdout has a `conv_residency_slice_floor`
      line sitting right next to the empty capture. `test_residency_profile_rehome.py`,
      `test_engine_key_failures.py` and `test_deletion_vault.py` read the captured descriptor against
      the same root cause. This file cannot do that: a descriptor read only shows what the process's
      own log level admitted, and half of what is asserted here is DEBUG.
    * **The level filter runs before any processor.** `capture_logs()` replaces the processors and
      leaves `wrapper_class` alone — and that wrapper is the filter, `make_filtering_bound_logger` at
      the configured level. A `log.debug(...)` is discarded before a capture processor could see it,
      so the window's DEBUG population depends on which test booted the app first and at what level.
      The 11 repeats counted below are DEBUG by design (#618).

    Recording the calls the module actually makes answers both, because it observes the level the
    reporter *chose*, which is the thing under test here, rather than the level a deployment permits
    to be printed. The real chain's behaviour — JSON rendering, redaction, the operator's level — is
    not this file's claim, and `test_only_the_reporter_emits_the_floor_event` below already pins that
    the reporter has exactly two call sites, at `info` and `debug`. Restoring the original logger on
    the way out means a test that fails mid-window cannot leave the router logging into a closed list.
    """

    entries: list[dict]

    def __init__(self) -> None:
        self.entries = []

    def _record(self, level: str, event: str, **fields) -> None:
        self.entries.append({"event": event, "log_level": level, **fields})

    def info(self, event: str, **fields) -> None:
        self._record("info", event, **fields)

    def debug(self, event: str, **fields) -> None:
        self._record("debug", event, **fields)


@contextlib.contextmanager
def _captured_floor_logs():
    """Run the block with `routing/residency.py` logging into a list instead of the process."""
    recorder = _Recorder()
    previous = residency.log
    residency.log = recorder
    try:
        yield recorder.entries
    finally:
        residency.log = previous


# --------------------------------------------------------------------------- the volume
def test_twelve_re_asks_of_one_floor_decision_write_one_info_line():
    """The claim in its plainest form: 12 asks, 1 INFO line, 11 debug lines, one decision.

    The owner takes the pair, its window runs out under its reply floor, and a stranger re-asks
    twelve times at the real poll spacing. Every ask gets the same answer — the clock fired, the run
    has not reached 3 replies, nothing measured bounds the wait so its own ceiling does — so eleven
    of them are the countdown #618 is about.
    """
    with _planner(), _captured_floor_logs() as logs:
        residency_planner.note_dispatch(1, "m", _conv("owner"), now=1_000.0)
        for step in range(12):
            residency_planner.hold_before_dispatch(
                1, "m", _conv("stranger"), context_length=128_000, now=1_001.5 + step * 0.25)

        # The counts are spelled into the message on purpose. This is the assertion that misled the
        # first reading of #631: with an empty capture it read as "the floor is spamming INFO again",
        # which is the opposite of what had happened, and the real fault only showed up in the
        # `where` clause three lines below the failure.
        info, debug = _floor_lines(logs, "info"), _floor_lines(logs, "debug")
        assert len(info) == 1, (
            f"{len(info)} INFO floor line(s) for one decision; exactly one is owed, and 0 means the "
            "reporter stopped reporting the decision at all")
        assert len(debug) == 11, (
            f"{len(debug)} DEBUG line(s) for the eleven repeats; 0 means the repeats stopped being "
            "logged rather than being demoted, which is #618's other failure mode")
        # The countdown is not deleted, only demoted: verbose logging still answers "how long is this
        # caller being told to wait, right now?".
        last = debug[-1]
        assert last["conv_id"] == "owner"
        assert last["bound_by"] == SLICE_BOUND_CLOCK
        assert last["wait_bound"] == HOLD_BOUND_CAP


def test_the_answer_a_caller_acts_on_is_identical_across_every_re_ask():
    """The risk this change carries, pinned: log bookkeeping must never reach the verdict.

    `_report_floor` is the only code here that mutates anything, and it mutates a field no decision
    reads. If a refactor ever made the floor branch answer differently on the second ask — a wait that
    shortens because the first line was already printed, say — every line of this file could still
    count correctly while the fleet's waits changed shape.
    """
    with _planner():
        residency_planner.note_dispatch(1, "m", _conv("owner"), now=1_000.0)
        first = residency_planner.hold_before_dispatch(
            1, "m", _conv("stranger"), context_length=128_000, now=1_001.5)
        assert first is not None and first.wait_ms is not None and first.declined_by is None
        for step in range(1, 12):
            again = residency_planner.hold_before_dispatch(
                1, "m", _conv("stranger"), context_length=128_000, now=1_001.5 + step * 0.25)
            assert again is not None
            for field in ("wait_ms", "saved_ms", "interrupt_id", "declined_by",
                          "bound_by", "pair_waiters"):
                assert getattr(again, field) == getattr(first, field), field


# --------------------------------------------------------------------------- what is still news
def test_a_wait_bounded_by_something_else_is_reported_again():
    """The key is the pair of bounds, so a change of bound is a new decision and prints.

    The owner's turn never arrives and the wait is bounded by the caller's own ceiling; then the turn
    does arrive, the owner goes quiet inside its grace, and the bound in front of the caller becomes
    the remaining grace. That is a different fact about the machine, and a reader tracing one held
    caller has to be able to see the moment it changed.
    """
    with _planner(), _captured_floor_logs() as logs:
        residency_planner.note_dispatch(1, "m", _conv("owner"), now=1_000.0)
        residency_planner.hold_before_dispatch(
            1, "m", _conv("stranger"), context_length=128_000, now=1_001.5)
        residency_planner.note_completion(1, "m", "owner", ok=True, latency_ms=1_000, now=1_001.6)
        residency_planner.hold_before_dispatch(
            1, "m", _conv("stranger"), context_length=128_000, now=1_003.0)

        reported = [(e["bound_by"], e["wait_bound"]) for e in _floor_lines(logs, "info")]
        assert reported == [(SLICE_BOUND_CLOCK, HOLD_BOUND_CAP), (SLICE_BOUND_CLOCK, HOLD_BOUND_GRACE)]


def test_a_new_run_reports_its_floor_again():
    """The dedup is per run, not global — a fresh `_Resident` has a floor of its own to report.

    This is the failure mode of the cheap version of the fix. A module-level "already logged" flag
    would make the first test above pass and silently stop every later conversation on the fleet from
    ever appearing in the log, which is worse than the spam it removed: the floor would be invisible
    on every pair but the first.
    """
    with _planner(), _captured_floor_logs() as logs:
        residency_planner.note_dispatch(1, "m", _conv("owner"), now=1_000.0)
        for step in range(3):
            residency_planner.hold_before_dispatch(
                1, "m", _conv("stranger"), context_length=128_000, now=1_001.5 + step * 0.25)
        # A different conversation takes the pair: a fresh `_Resident`, a fresh run, and the same
        # `(clock, hold-cap)` decision — which must print, because it is about a different pair of
        # conversations.
        residency_planner.note_dispatch(1, "m", _conv("usurper"), now=1_005.0)
        residency_planner.hold_before_dispatch(
            1, "m", _conv("stranger"), context_length=128_000, now=1_006.5)

        reported = [(e["conv_id"], e["bound_by"], e["wait_bound"]) for e in _floor_lines(logs, "info")]
        assert reported == [("owner", SLICE_BOUND_CLOCK, HOLD_BOUND_CAP),
                            ("usurper", SLICE_BOUND_CLOCK, HOLD_BOUND_CAP)]


# --------------------------------------------------------------------------- the guard
_FLOOR_LOG_CALL = re.compile(r'log\.(info|debug)\(\s*"conv_residency_slice_floor"')
_FLOOR_FIELD_USE = re.compile(r"\bfloor_reported\b")


def _code_lines(path: pathlib.Path) -> list[str]:
    """The module's source with comment lines removed.

    A guard that reads source has to read the code, or an explanatory comment about the very thing it
    forbids trips it — the pattern #619's guard uses for the same reason.
    """
    return [line for line in path.read_text(encoding="utf-8").splitlines()
            if not line.strip().startswith("#")]


def test_only_the_reporter_emits_the_floor_event():
    """`_report_floor` is the single producer of the `conv_residency_slice_floor` event.

    The branch exists twice — once while the owner's turn is in flight, once between turns inside the
    grace — and a third site added later would bypass the dedup entirely while every test above stayed
    green, because each of them drives one branch.
    """
    body = "\n".join(_code_lines(_RESIDENCY))
    reporter = re.search(r"\ndef _report_floor\(.*?\n(?=\ndef |\nclass )", body, re.S)
    assert reporter, "`_report_floor` is gone"
    inside = reporter.group(0)
    assert len(_FLOOR_LOG_CALL.findall(inside)) == 2, (
        "the reporter must emit the event at exactly two levels — one for a first decision, "
        "one for a repeat")
    # Quoted, because `conv_residency_slice_floor_replies` is a setting and appears elsewhere.
    outside = body[:reporter.start()] + body[reporter.end():]
    assert '"conv_residency_slice_floor"' not in outside, (
        "a floor log line exists outside `_report_floor`, where nothing deduplicates it")


def test_the_dedup_field_is_read_by_nothing_that_decides():
    """`floor_reported` appears in the dataclass and in `_report_floor`, and nowhere else.

    That is the whole safety argument for putting log bookkeeping on the shared resident object: it is
    only ever an input to a log level. The moment it feeds a bound or a verdict, the countdown is back
    — and it would be back as behaviour, not as volume, which is much harder to see.
    """
    body = "\n".join(_code_lines(_RESIDENCY))
    uses = _FLOOR_FIELD_USE.findall(body)
    # One declaration on `_Resident`, and one read and one write inside `_report_floor`. More than
    # that is a second consumer, and a second consumer means a log-level field has started to mean
    # something to the rule.
    assert len(uses) == 3, (
        f"`floor_reported` is used {len(uses)} times; it belongs to the field declaration and to "
        "`_report_floor` only")
    assert body.count("resident.floor_reported") == 2
