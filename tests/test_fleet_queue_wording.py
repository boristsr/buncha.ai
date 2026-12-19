"""#535 ¶2: what a queue refusal and the Settings page *say* about a wait is the fleet's, not one machine's.

Ruling 23010 (2026-12-13) answered Q1 with option B — a `queue_full` describes one fleet line, not the line
the caller happened to join — and Q2 with the wording following: "*the docs, the Settings wording and the
queue-full refusal are rewritten to match in the same change. If the two read differently, the docs are
wrong.*"

The verdict and the hint got there first, through three tickets that each moved one piece: #393's SPEC-R1
retired the per-machine depth cap, #548 ruled which candidates may speak for the fleet's `Retry-After`, and
#642 took the hint off the per-key refusal. What this module owns is the copy those three left behind, and
the reason it is worth a guard rather than a fix-it-once is that a wrong sentence here sends an operator
after a machine that never refused anybody:

* the fleet bound answered `Server queue is full`, naming one box for a bound that is `queue_global_depth`;
* `queue_wait_timeout_s` told an operator the wait is "for a slot on the server already chosen" and that
  "when it expires the router does not try another one", which is what the queue did **before** #393 — with
  one line and #497's fleet award, any allowed machine ends the wait;
* `queue_per_key_depth` pointed at "the same queue-full error a full server answers" — a refusal class no
  machine raises any more;
* `docs/routing.md` twice promised that a timed-out waiter becomes re-dispatchable "when #315 moves the
  queue", a move #393 already made, and said so in the opposite direction from SPEC-Q3, which rules the
  terminality the *right* shape on the moved queue.

Each test below pins the property, not just the string: a name for the machine that did not refuse, or a
condition that has already happened written as a promise, is the regression.
"""
from __future__ import annotations

import contextlib
from collections.abc import Iterator
from pathlib import Path

import pytest

from buncha_ai import settings_catalog
from buncha_ai.config import get_settings
from buncha_ai.models import ConnectMode, Server
from buncha_ai.proxy.errors import OpenAIAPIError
from buncha_ai.routing.scheduler import acquire_slot, scheduler_registry

REPO = Path(__file__).resolve().parents[1]

# High, unused ids: these are scratch machines, and a leftover entry would hand its counters to another
# module's server id (same discipline as `tests/test_queue_full_hint.py`).
SCRATCH_SERVER_ID = 9781


@contextlib.contextmanager
def _settings(**overrides) -> Iterator[None]:
    """Override live settings on the cached instance, restored afterwards."""
    live = get_settings()
    previous = {key: getattr(live, key) for key in overrides}
    for key, value in overrides.items():
        setattr(live, key, value)
    try:
        yield
    finally:
        for key, value in previous.items():
            setattr(live, key, value)


@contextlib.contextmanager
def _busy_scratch_server() -> Iterator[Server]:
    """A machine with its slots taken and nothing else scheduled, dropped again afterwards."""
    server = Server(
        id=SCRATCH_SERVER_ID, owner_id=1, name=f"fleet-word-{SCRATCH_SERVER_ID}",
        connect_mode=ConnectMode.direct, engine_url="http://127.0.0.1:9", max_concurrent=1,
    )
    sched = scheduler_registry.get(server)
    sched.active = 1
    try:
        yield server
    finally:
        scheduler_registry.drop(SCRATCH_SERVER_ID)


async def test_the_fleet_bound_names_the_routers_queue_and_not_a_server() -> None:
    """The bound that fires is `queue_global_depth`, so the sentence belongs to the router.

    Only the fleet bound is asserted here; the per-key refusal already says "this key", and
    `tests/test_key_waiting_bound.py::test_the_two_bounds_refuse_with_one_code_and_only_the_fleet_bound_hints`
    owns that half. What it does not own is the direction of the mistake: the caller of this refusal cannot
    see the fleet, and #206 withholds a shared machine's load, so a message naming a *server* sends it
    looking for one it is not allowed to know about — and, since ¶1, is not the thing that refused it.
    """
    # `queue_global_depth=0` puts every arrival at the cap; `queue_per_key_depth=0` takes the other bound
    # out so the refusal under test can only have come from the fleet's line.
    with _busy_scratch_server() as server, _settings(queue_global_depth=0, queue_per_key_depth=0):
        with pytest.raises(OpenAIAPIError) as caught:
            await acquire_slot(server, user_id=2, rank=4)
    exc = caught.value
    assert exc.code == "queue_full", exc.code
    assert exc.message.lower().count("server") == 0, (
        "#535 ¶2: no server refused this caller, so no server may be named: " + exc.message
    )
    assert "queue" in exc.message.lower(), exc.message


def test_the_wait_window_is_described_as_one_fleet_clock() -> None:
    """The Settings sentence for `queue_wait_timeout_s` must describe the queue the router has now.

    The two clauses this test bans were true of the per-machine heaps: "the server already chosen" and
    "the router does not try another one". Since #393 a waiter stands in one line and since #497 any
    machine it may run on ends the wait, so the banned wording does not merely date the sentence — it tells
    an operator that raising the window cannot help a request that another machine could take, which is
    backwards. The positive half pins what the sentence now says: one clock, and any allowed machine.
    """
    meaning = settings_catalog.SETTING_MEANINGS["queue_wait_timeout_s"]
    for banned in ("already chosen", "does not try another one", "per server", "on the server"):
        assert banned not in meaning, (
            f"#535 ¶2: the wait limit must read as one fleet-wide wait, found {banned!r}"
        )
    assert "one clock per request" in meaning, (
        "the sentence should say whose clock this is, since the bound above it counts the fleet's line"
    )
    assert "any machine" in meaning, (
        "#497's fleet award ends a wait on whichever allowed machine frees a slot; the tooltip for the "
        "window that bounds it has to say so or an operator tunes the wrong knob"
    )


def test_the_per_key_depth_prose_names_no_full_server() -> None:
    """`queue_per_key_depth` compares itself to the other bound, not to a refusal no machine raises.

    It points at "the same queue-full error …" as its reference point, and the thing after that ellipsis is
    what this pins: SPEC-R1 (#393 comment 14939) retired the per-machine cap, so "a full server answers"
    names a refusal class that no longer exists, and an operator following the sentence to a busy machine
    finds a machine the fleet bound never refused.
    """
    meaning = settings_catalog.SETTING_MEANINGS["queue_per_key_depth"]
    assert "a full server" not in meaning, (
        "#535 ¶2: no machine answers `queue_full` for its own depth since SPEC-R1 — the comparison is "
        "with the fleet bound"
    )
    assert "fleet" in meaning, (
        "the sentence still has to name which bound it is being compared with"
    )


def test_the_settings_reference_repeats_both_meanings_word_for_word() -> None:
    """#303's rule for the two keys this ticket rewords: the catalogue owns the sentence, the page and the
    reference render it. A copy edited on its own is the drift that test prevents, and it is how a doc ends
    up telling an operator something the tooltip contradicts."""
    reference = (REPO / "docs" / "settings.md").read_text(encoding="utf-8")
    for key in ("queue_wait_timeout_s", "queue_per_key_depth"):
        meaning = settings_catalog.SETTING_MEANINGS[key]
        assert f"| {meaning} |" in reference, (
            f"docs/settings.md does not repeat {key}'s catalogue meaning: rewrite the catalogue, not the row"
        )


def test_no_document_promises_a_queue_move_that_already_happened() -> None:
    """SPEC-Q3 is terminal *because* the queue moved, so nothing may keep promising the move as a future.

    Three copies said a timed-out waiter becomes re-dispatchable once #315 had moved the queue. #393 moved
    it, and the corpus rules the other way from the promise: `routing-principles.md`'s SPEC-Q3 says the waiter
    "in one queue … has already contested every machine it was allowed on", which makes the 504 a fleet
    verdict rather than a leftover. Left standing, the promise reads as owed work that nobody ruled, and a
    reader of §11 would count it as a decision pending.

    The second phrase is the same misattribution in the other tense: a waiter pays its wait in the router's
    one line, not on a machine, and a document that says otherwise sends a reader to a box that never refused
    anybody. The scan covers the whole tree, module and markdown alike, so a new copy of either sentence is
    caught wherever it is written — including here, which is why this file's own prose avoids both.
    """
    banned = ("moves the queue", "until #315", "machine it chose", "server it chose")
    paths = [p for p in REPO.rglob("*")
             if p.suffix in (".py", ".md", ".html") and "__pycache__" not in p.parts
             and "/.git/" not in str(p.parent) and p.name != Path(__file__).name]
    assert len(paths) > 400, "the scan lost its tree"
    for path in paths:
        text = path.read_text(encoding="utf-8")
        for phrase in banned:
            assert phrase not in text, f"{path.relative_to(REPO)} still says {phrase!r}"
