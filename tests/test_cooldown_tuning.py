"""Cooldown tuning instrumentation (#718): reading what the windows are worth instead of guessing.

Six settings hold something back for a while — the pin-flip window (#352), the swap ping-pong window
and its rate axis (#333), the load-failure window (#312), the mid-swap re-check window (#181), and the
notification spike window (#110). The ticket asks for instrumentation that says what the *best values*
are. What lands here is the measurement half: what each window refused, on which machines, what it was
followed by, and which windows have no durable record at all.

The parts this suite pins, because they are the places a reader could be misled:

* **a cooldown refusal has no machine of its own** (#133), so the blame is read out of
  `admission_note` (#341) — a live refusal is a null-server row naming several hosts, and a report that
  only looked at `server_id` would attribute none of it (#718's first live read would have been empty);
* one refusal can hold out several machines, so per-machine counts are **exclusions** and can sum above
  the refusal total; both figures are reported rather than one of them;
* the **ask-back** gap is measured against the machine that was held back and the model it was held
  back for — a later 200 on another machine, or of another model, is not evidence about this hold;
* masking follows the **machine's owner** like `/evictions` (#206): a machine the viewer owns is named,
  a machine inside their own refusal that they do not own becomes `another server` with its figures
  kept, because which machine was held back is that machine's operator's fact;
* a refusal whose note named no machine is counted as unattributed, never guessed onto a machine;
* the two windows with no ledger row are read from counters in the process that holds them and named
  in `process_scope`, with `running: false` for a spike detector that never ran — an operator must not
  read a quiet report as evidence that `warm_busy_cooldown_s` or `notify_spike_cooldown_s` is right (#66);
* an empty window says "nothing was held back", which is *not measured*, never "these values are fine".

Counts are asserted on an **owner-scoped** read over a model name this suite minted, so a figure is
this test's rows and not everything another suite wrote into the same ledger.
"""
from __future__ import annotations

import asyncio
import os
import uuid
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlmodel import SQLModel

from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ConnectMode, RequestLog, Server, User, utcnow
from buncha_ai.monitor.cooldowns import KNOBS, cooldown_report
from buncha_ai.notify.detector import spike_cooldown_stats
from buncha_ai.proxy.admission import (
    LOAD_FAILED,
    MAX_NOTE_CHARS,
    SWAP_COOLDOWN,
    WARMING,
    AdmissionTrace,
    parse_note,
)
from buncha_ai.security import hash_password

# Long set (#354): each test pays real argon2 hashes for its own accounts.
pytestmark = pytest.mark.slow

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
DEAD_ENGINE = "http://127.0.0.1:59998"

SWAP = "model_swap_cooldown"


async def _ensure() -> None:
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)


async def _seed() -> dict:
    """Every evidence shape a cooldown window leaves in the ledger, in the shape traffic writes it.

    The model name carries this call's tag, so the read over it counts the rows written here rather
    than the whole shared ledger. Times are back from `utcnow()` and the window starts well before
    them, so what is under test is the attribution and the masking, not the period's bound.

    The refusals are **null-server** rows, because that is what #133 answers with: nothing waited and
    nothing was tried, so the row's only statement of who was kept out is its `admission_note`.
    """
    await _ensure()
    tag = uuid.uuid4().hex[:8]
    model = f"cool-model-{tag}"
    warm_model = f"cool-warm-{tag}"
    factory = get_session_factory()
    async with factory() as s:
        owner = User(username=f"cool-own-{tag}", password_hash=hash_password("coolpass1"),
                     is_admin=False, is_active=True)
        stranger = User(username=f"cool-str-{tag}", password_hash=hash_password("coolpass1"),
                        is_admin=False, is_active=True)
        s.add_all([owner, stranger])
        await s.commit()
        await s.refresh(owner)
        await s.refresh(stranger)

        owned = Server(owner_id=owner.id, name=f"cool-owned-{tag}", connect_mode=ConnectMode.direct,
                       engine_url=DEAD_ENGINE, single_model_mode=True)
        theirs = Server(owner_id=stranger.id, name=f"cool-theirs-{tag}",
                        connect_mode=ConnectMode.direct, engine_url=DEAD_ENGINE,
                        single_model_mode=True)
        s.add_all([owned, theirs])
        await s.commit()
        await s.refresh(owned)
        await s.refresh(theirs)

        now = utcnow()

        def add(user: User, *, status: int = 200, error_class: str | None = None,
                note: str | None = None, server_id: int | None = None, flip: str | None = None,
                minutes_ago: float = 5, seconds_ago: float = 0.0,
                of_model: str | None = None) -> None:
            """One ledger row: a refusal, a served turn, or a shadow verdict, at a stated instant."""
            chosen = of_model or model
            s.add(RequestLog(
                user_id=user.id, key_id=None, server_id=server_id, model_requested=chosen,
                model_resolved=chosen, status=status, error_class=error_class,
                admission_note=note, flip_verdict=flip,
                ts=now - timedelta(minutes=minutes_ago, seconds=seconds_ago),
            ))

        # Swap refusals (#333), null-server as #133 writes them: the owner's two refusals name their
        # machine, the stranger's two name the owner's machine and their own, which are each other
        # account's to see.
        add(owner, status=503, error_class=SWAP, minutes_ago=20, note=f"{owned.id}:{SWAP_COOLDOWN}")
        add(owner, status=503, error_class=SWAP, minutes_ago=19, note=f"{owned.id}:{SWAP_COOLDOWN}")
        add(stranger, status=503, error_class=SWAP, minutes_ago=10, note=f"{owned.id}:{SWAP_COOLDOWN}")
        add(stranger, status=503, error_class=SWAP, minutes_ago=6, note=f"{theirs.id}:{SWAP_COOLDOWN}")
        # The ask-back: `owned` serves the refused model 70 s after the owner's first refusal and 60 s
        # after the second. The 200 on `theirs` 30 s after the first is another machine's answer and
        # must not be read as ending the hold on `owned`; a non-200 on `owned` never ends one either.
        add(owner, server_id=owned.id, minutes_ago=18, seconds_ago=50)
        add(stranger, server_id=theirs.id, minutes_ago=19, seconds_ago=30)
        add(owner, server_id=owned.id, status=503, error_class="queue_full", minutes_ago=19,
            seconds_ago=30)

        # A refusal whose note names nothing this window did (#341's other reasons): it stays in the
        # refusal total and is blamed on no machine, because the router never said one was held back.
        add(owner, status=503, error_class=SWAP, minutes_ago=3,
            note=f"{owned.id}:offline")
        # And a refusal with neither a note nor a server: unattributed by definition.
        add(owner, status=503, error_class=SWAP, minutes_ago=2)

        # Load-failure refusals (#312) and the first attempt that followed each on the named machine:
        # one came back served, one came back failed. They run on `warm_model` so none of these turns
        # can be read as the swap window's ask-back.
        add(owner, status=503, error_class="model_load_failed", minutes_ago=12,
            of_model=warm_model, note=f"{owned.id}:{LOAD_FAILED}")
        add(owner, server_id=owned.id, minutes_ago=11, of_model=warm_model)
        add(owner, status=503, error_class="model_warming", minutes_ago=9,
            of_model=warm_model, note=f"{theirs.id}:{WARMING}")
        add(stranger, server_id=theirs.id, status=502, error_class="upstream_5xx", minutes_ago=7,
            of_model=warm_model)

        # The displacement shadow's verdicts, which choose `pin_flip_cooldown_s`. `no_alt` is a
        # displacement-shaped row that says nothing about the window and must not enter the rate.
        for flip in ("displaced", "displaced", "cooldown", "no_alt"):
            add(owner, server_id=owned.id, flip=flip, minutes_ago=4, of_model=warm_model)
        await s.commit()

    return {"owner_id": owner.id, "stranger_id": stranger.id, "model": model,
            "owned_id": owned.id, "theirs_id": theirs.id,
            "owned_name": owned.name, "theirs_name": theirs.name,
            "since": now - timedelta(hours=1)}


def _report(data: dict, user_id: int | None) -> dict:
    async def _go() -> dict:
        factory = get_session_factory()
        async with factory() as s:
            return await cooldown_report(s, since=data["since"], user_id=user_id)
    return asyncio.run(_go())


def test_a_null_server_refusal_is_attributed_to_the_machines_its_note_names() -> None:
    """#718's whole point on live traffic: the refusal row has no `server_id` to group by.

    A live cooldown refusal is an out-of-queue row (#133). Reading only `server_id` would say no
    machine was ever held back on a fleet that refused hundreds of times, so the blame comes out of
    `admission_note` (#341) and one refusal contributes one exclusion per machine it names.
    """
    data = asyncio.run(_seed())
    swap = _report(data, data["owner_id"])["swap"]
    assert swap["refusals"] == 4, "two refusals naming machines, plus two naming nothing"
    assert swap["machine_exclusions"] == 2
    assert swap["refusals_unattributed"] == 2, "an `offline` note and a noteless row blame no window"
    assert swap["refusals_attributed"] == 2
    machine = next(m for m in _report(data, data["owner_id"])["machines"]
                   if m["server_name"] == data["owned_name"])
    assert machine["swap_exclusions"] == 2


def test_the_swap_window_reports_its_ask_back_per_machine() -> None:
    data = asyncio.run(_seed())
    swap = _report(data, data["owner_id"])["swap"]
    assert swap["ask_back_measured"] == 2, (
        "both of the owner's refusals, measured against `owned` only: the 200 on `theirs` 30 s after "
        "the first is another machine's answer, and a 503 on `owned` does not end this hold")
    # Nearest-rank percentiles, the same read `queue_guard` uses: a percentile names a sample that
    # happened, never an interpolated number nobody waited for.
    assert swap["ask_back_p50_s"] == 10.0, swap
    assert swap["ask_back_p90_s"] == 70.0
    assert swap["ask_back_max_s"] == 70.0
    assert swap["ask_back_under_window"] == 1, (
        "the second refusal's machine served that model 10 s later, inside the 60 s hold — the shape "
        "that says the guard released on its own test rather than the window being the wait")
    assert swap["ping_pong_value_s"] == 60.0, (
        "the effective value travels with the figure it is read against")
    assert swap["rate_window_s"] == 300.0 and swap["max_swaps"] == 12
    assert swap["live_holds_now"] == 0


def test_the_rate_axis_reports_peak_and_spacing() -> None:
    """The rate axis is comparable with `max_swaps` only as a per-window peak, not a period total.

    Four exclusions spread over an hour say nothing about a cap of 12 per 300 s; four inside one
    window say the cap was nearly reached. Both fleets have the same period count.
    """
    data = asyncio.run(_seed())
    swap = _report(data, data["owner_id"])["swap"]
    assert swap["peak_exclusions_in_window"] == 2, (
        "the owner's machine was held back twice inside one rate window")
    assert swap["successive_pairs"] == 1 and swap["successive_within_window"] == 1
    assert swap["within_rate_window_share"] == 1.0
    assert swap["machines_at_cap"] == 0


def test_the_load_failure_window_reports_what_a_retry_did() -> None:
    data = asyncio.run(_seed())
    warm = _report(data, data["owner_id"])["warm"]
    assert warm["refusals"] == 2, "one failed load and one exhausted warming wait"
    assert warm["machine_exclusions"] == 2
    assert warm["retry_measured"] == 2, "each named machine had a later attempt on that model"
    assert warm["retry_served"] == 1 and warm["retry_failed"] == 1
    assert warm["retry_success_rate"] == 0.5, (
        "half of what the window held back came back served: the reading an operator weighs the "
        "30 s default against")


def test_the_flip_window_reports_its_own_utilisation() -> None:
    data = asyncio.run(_seed())
    flip = _report(data, data["owner_id"])["pin_flip"]
    assert flip["shadow_evaluated"] == 4
    assert flip["displaced"] == 2 and flip["held_back"] == 1
    assert flip["suppressed_rate"] == 0.333, "cooldown over displaced-plus-cooldown; `no_alt` is not evidence"


def test_machines_are_named_for_the_viewer_and_masked_for_every_other() -> None:
    """Both sides of #206, from the same rows.

    A refusal the viewer made can name a machine they do not own, and that machine is theirs to hide:
    which of someone else's engines was held back is that operator's fact, while the figures stay
    readable. Each account names its own machine and masks the other's.
    """
    data = asyncio.run(_seed())
    as_owner = {m["server_name"]: m for m in _report(data, data["owner_id"])["machines"]}
    assert data["owned_name"] in as_owner
    assert as_owner["another server"]["server_id"] is None, (
        "a machine inside the viewer's own refusal that they do not own is masked, figures kept")
    assert as_owner["another server"]["machines"] == 1
    assert as_owner["another server"]["warm_exclusions"] == 1
    assert data["theirs_name"] not in as_owner

    as_stranger = {m["server_name"]: m for m in _report(data, data["stranger_id"])["machines"]}
    assert data["theirs_name"] in as_stranger, "the stranger names the machine their own refusal named"
    assert as_stranger[data["theirs_name"]]["swap_exclusions"] == 1
    assert as_stranger["another server"]["swap_exclusions"] == 1, (
        "the owner's machine is the masked bucket on the stranger's read, figures kept")
    assert data["owned_name"] not in as_stranger


def test_an_admin_read_names_every_machine_and_keeps_the_stranger_row() -> None:
    data = asyncio.run(_seed())
    report = _report(data, None)
    names = [m["server_name"] for m in report["machines"]]
    assert data["owned_name"] in names and data["theirs_name"] in names
    assert "another server" not in names
    assert report["swap"]["refusals"] >= 5, "the stranger's refusal is in an admin's window too"


def test_the_process_scoped_windows_are_named_and_not_invented() -> None:
    """#181 and #110 leave no ledger row, so their evidence is this process's counters (#718).

    Two things have to hold at once: the report says which knobs it read from the process rather than
    the ledger, and it does not turn "this process counted nothing" into a figure that reads as the
    window doing nothing useful (#66).
    """
    report = _report(asyncio.run(_seed()), None)
    scoped = {k["id"] for k in report["process_scope"]}
    assert scoped == {"warm_busy_cooldown_s", "notify_spike_cooldown_s"}
    for entry in report["process_scope"]:
        assert entry["value_s"] > 0, "the value is still reported; only the period is not"
        assert entry["why"], "a process-scoped figure has to say why it is one"
    assert len(report["knobs"]) == len(KNOBS) == 6
    scopes = {k["id"]: k["scope"] for k in report["knobs"]}
    assert scopes["warm_busy_cooldown_s"] == "process"
    assert scopes["notify_spike_cooldown_s"] == "process"
    assert all(scope == "ledger" for id_, scope in scopes.items()
               if id_ not in scoped), "the four ledger knobs stay ledger-read"
    assert all(k["measured"] for k in report["knobs"]), "every knob now names its evidence"
    busy = report["warm_busy"]
    assert busy["scope"] == "process" and busy["value_s"] > 0
    assert busy["gap_p50_s"] is None, "a process that has seen no verdict has no gap, not a zero gap"
    spike = report["notify_spike"]
    stats = spike_cooldown_stats()
    assert spike["scope"] == "process" and spike["value_s"] > 0
    assert spike["running"] is (stats is not None), (
        "no detector consulted is reported as not running, not as suppressing nothing")
    if stats is not None:
        assert spike["alerts_suppressed"] == stats["alerts_suppressed"]


def test_an_empty_window_says_it_measured_nothing() -> None:
    """A period with no rows in it, asked for directly rather than by clearing the database.

    Other suites write rows into the same ledger, so "empty" has to mean a period nothing wrote —
    the next hour, not a deleted table. That is also the shape an operator hits in reality: a window
    chosen before the fleet ran anything.
    """
    async def _go() -> dict:
        await _ensure()
        factory = get_session_factory()
        async with factory() as s:
            return await cooldown_report(s, since=utcnow() + timedelta(hours=1), user_id=None)
    report = asyncio.run(_go())
    assert report["swap"]["refusals"] == 0
    assert report["swap"]["machine_exclusions"] == 0
    assert report["swap"]["peak_exclusions_in_window"] == 0
    assert report["swap"]["within_rate_window_share"] is None, "a quiet window is not a 0 % window"
    assert report["pin_flip"]["suppressed_rate"] is None
    assert report["warm"]["retry_success_rate"] is None
    assert report["machines"] == []
    assert "not measured" in report["verdict"]


def test_parse_note_reads_back_what_render_writes() -> None:
    """The report's machine attribution depends on this grammar, so it is tested against `render`."""
    trace = AdmissionTrace()
    trace.exclude(7, "load_failed")
    trace.exclude(3, "swap_cooldown")
    trace.exclude(9, "capability(tools,vision)")  # evidence in parentheses folds to the code
    trace.exclude(None, "route")                  # a synthesized candidate has no id to name
    trace.exclude(3, "swap_cooldown")             # a reason stated twice is not a stronger reason
    pairs, dropped = parse_note(trace.render())
    assert pairs == [(9, "capability"), (7, "load_failed"), (3, "swap_cooldown")], (
        "the note's render order is by reason, then by id: `capability` sorts before "
        "`load_failed`, which sorts before `swap_cooldown`")
    assert dropped == 0

    assert parse_note(None) == ([], 0)
    assert parse_note("") == ([], 0)
    assert parse_note("nonsense and prose only") == ([], 0)

    crowded = AdmissionTrace()
    for i in range(1, 60):
        crowded.exclude(i, "capability(tools,vision)")
    text = crowded.render()
    assert len(text) <= MAX_NOTE_CHARS, "the bound is what truncation is measured against"
    pairs, dropped = parse_note(text)
    assert dropped > 0 and f"(+{dropped} more)" in text, (
        "the cut count in the string is the count this reads back — a report that dropped it would "
        "read a partial list as the whole one")
    assert len(pairs) + dropped == 59


def test_the_endpoint_answers_for_the_bootstrap_admin() -> None:
    asyncio.run(_seed())
    with TestClient(app) as client:
        client.get("/login")
        csrf = client.cookies.get("lr_csrf")
        r = client.post("/login", data={"username": ADMIN_USER, "password": ADMIN_PASS,
                                        "csrf_token": csrf}, follow_redirects=False)
        assert r.status_code == 303
        got = client.get("/admin/api/v1/analytics/cooldowns?window=24h")
        assert got.status_code == 200
        body = got.json()
        assert len(body["knobs"]) == 6
        assert body["swap"]["refusals"] >= 1
        assert {s["id"] for s in body["process_scope"]} == {
            "warm_busy_cooldown_s", "notify_spike_cooldown_s"}
        assert body["warm_busy"]["scope"] == "process"
        assert body["notify_spike"]["scope"] == "process"
        assert body["verdict"]


def test_the_endpoint_rejects_a_malformed_period_like_every_other_read() -> None:
    with TestClient(app) as client:
        client.get("/login")
        csrf = client.cookies.get("lr_csrf")
        r = client.post("/login", data={"username": ADMIN_USER, "password": ADMIN_PASS,
                                        "csrf_token": csrf}, follow_redirects=False)
        assert r.status_code == 303
        assert client.get(
            "/admin/api/v1/analytics/cooldowns?from=2026-11-05T13:00&to=2026-11-05T12:00"
        ).status_code == 422
