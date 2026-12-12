"""A residency planner fault names itself (#783's instrument half).

`proxy/router.py` calls the residency planner at three points — the shadow's `decide`, the acting gate's
`hold_before_dispatch`, and `note_dispatch` after the slot is taken — and each of the three had the same
shape: `except Exception`, swallow, continue. The continue is correct and ruled (#165: a residency
decision must never break a request). The swallow was not, because every one of those three fall-throughs
is *indistinguishable from a call that never happened* to everything downstream: `hold is None` writes
neither residency machine id, neither decline reason, and no row field, so `routing/residency.py`'s meaning
for `None` — "the question was not asked" — is what a reader gets, and `queue_guard`'s SPEC-H4 read reports
it as a gap. On `router.example`'s 24 h window ending 2026-12-12 16:00Z that bucket was **7,108 of 18,236**
conversation rows on the fleet's only residency-enabled box, and the hint telling whoever read it to
"reconcile the counts" could not be followed, because one of the two counts had no producer.

What this rig pins is the line that now exists, `residency_planner_failed`, at all three sites — plus the
two things the ticket's fix must *not* change: the request still serves, and the row still reads "never
asked". Those are not incidental. #783 is instrumentation, so a commit that made a fault look like a
decline on the row would silently redefine #66's NULL discipline and turn a measurement problem into a
routing one.

The exception's message is deliberately absent from the log (the comment at the acting gate says why), so
this file asserts its absence: a swallowed exception is often a formatter complaining about a value that
came from the caller, and this log line is a shared surface.
"""
from __future__ import annotations

import asyncio
import json
import sys

import httpx
import pytest
from sqlmodel import select

from buncha_ai.db import get_session_factory
from buncha_ai.models import KeyPriority, RequestLog
from buncha_ai.routing.residency import residency_planner
from sim_fleet import EngineSpec, KeySpec, ServerSpec, sim_fleet

# One box, one turn each: this file is about whether a fault is *named*, so nothing here needs a hold to
# actually be owed — and the patched gate never gets that far.
pytestmark = pytest.mark.slow

_ENGINE = EngineSpec(name="resid", models=("shared",), turn_ms=600, cold_chain_ms=400)

_SETTINGS = {
    "conv_residency_enabled": True,
    "conv_shadow_enabled": True,
    "conv_residency_grace_s": 5.0,
    "conv_residency_window_s": 30.0,
    "conv_residency_hold_cap_s": 10.0,
    "queue_wait_timeout_s": 20.0,
    "warm_probe_timeout_s": 2.0,
}


def _rig() -> dict:
    return {
        "engines": [_ENGINE],
        "servers": [ServerSpec(name="resid", engine="resid", max_concurrent=1,
                               residency_enabled=True)],
        "keys": [KeySpec(label="caller", user="caller_acct", priority=KeyPriority.medium)],
        "settings": _SETTINGS,
    }


async def _ask(fleet, *, turns: int = 1) -> httpx.Response:
    """One conversation turn, sent the way a client sends a conversation."""
    messages = [{"role": "user", "content": f"boom|{k}"} for k in range(1, turns + 1)]
    async with httpx.AsyncClient(base_url=fleet.base, timeout=60.0) as client:
        return await client.post(
            "/v1/chat/completions",
            json={"model": fleet.direct_model("resid", "shared"), "messages": messages},
            headers={"Authorization": f"Bearer {fleet.keys['caller']}"},
        )


async def _row(fleet, timeout: float = 25.0) -> RequestLog:  # noqa: ASYNC109
    """This fleet's ledger row, polled through the batched writer."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        async with get_session_factory()() as s:
            rows = list((await s.exec(select(RequestLog).where(
                RequestLog.model_requested.contains(fleet.uid),  # type: ignore[arg-type]
            ))).all())
        if rows:
            return sorted(rows, key=lambda r: int(r.id or 0))[-1]
        if loop.time() > deadline:
            raise AssertionError("no ledger row appeared for the faulted request")
        await asyncio.sleep(0.05)


def _events(capfd, wanted: str) -> list[dict]:
    """Structured lines this process wrote, filtered by event.

    `capfd` rather than `structlog.testing.capture_logs`, for the reason #247's file gives: the lifespan
    binds each logger's processor chain on first use, so a window opened later captures nothing.
    """
    sys.stdout.flush()
    out: list[dict] = []
    for line in capfd.readouterr().out.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and entry.get("event") == wanted:
            out.append(entry)
    return out


def _patch_all(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every planner call the walk makes, made to raise — each with its own exception type.

    Three distinct types so an event's `error` field names the faulting call as well as the stage: the
    point of the line is to be countable per path, and three identical `RuntimeError`s would leave a
    reader inferring the path from the stage alone.
    """
    monkeypatch.setattr(residency_planner, "decide",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("shadow exploded")))
    monkeypatch.setattr(residency_planner, "hold_before_dispatch",
                        lambda *a, **k: (_ for _ in ()).throw(ValueError("gate exploded")))
    monkeypatch.setattr(residency_planner, "note_dispatch",
                        lambda *a, **k: (_ for _ in ()).throw(KeyError("note exploded")))


async def test_each_call_site_reports_its_own_fault(monkeypatch, capfd) -> None:
    """One request reaches all three calls, so one request witnesses all three lines.

    The walk asks the shadow, then the acting gate, then notes the pair after dispatch, so a single turn
    exercises every `except` that used to swallow in silence. Each event must name the stage, the box, the
    model, and the type — the four fields #783 asked for, and the minimum that makes two of the three
    paths countable separately.
    """
    _patch_all(monkeypatch)
    async with sim_fleet(**_rig()) as fleet:
        capfd.readouterr()  # boot noise, so the assertion below sees only this request's lines
        resp = await _ask(fleet)
        assert resp.status_code == 200, await resp.aread()
        events = _events(capfd, "residency_planner_failed")

    stages = sorted(e.get("stage") for e in events)
    assert stages == ["hold", "note", "shadow"], (
        f"the faulted request produced {events}; all three sites must write the line, because the "
        "three fall-throughs were silent as a set and fixing one of them leaves two gap-producing paths")
    for event in events:
        assert event["server_id"] == fleet.server_ids["resid"], event
        assert event["server"] == f"{fleet.uid}-resid", event
        assert event["model"] == fleet.model("shared"), event
        assert event["error"] in ("RuntimeError", "ValueError", "KeyError"), event
    # The acting gate distinguishes its two asks, because #532's row has two machines and a reader needs
    # to know which one the fault was about.
    hold = next(e for e in events if e["stage"] == "hold")
    assert hold["ask"] == "first", hold
    # The message stays out of the shared log (#783's reason for logging only the type).
    assert "exploded" not in json.dumps(events), events


async def test_a_fault_at_the_gate_serves_and_still_reads_never_asked(monkeypatch, capfd) -> None:
    """The fix is instrumentation: the request serves, and its row keeps #66's NULL.

    Both halves are the assertion. A commit that made a fault write a decline reason would redefine
    "residency was never consulted", and SPEC-H4's whole evidence is that NULL — so the row has to stay
    indistinguishable in the ledger and the log line has to be the only new record.
    """
    monkeypatch.setattr(residency_planner, "hold_before_dispatch",
                        lambda *a, **k: (_ for _ in ()).throw(ValueError("gate exploded")))
    async with sim_fleet(**_rig()) as fleet:
        capfd.readouterr()
        resp = await _ask(fleet)
        assert resp.status_code == 200, await resp.aread()
        row = await _row(fleet)
        events = _events(capfd, "residency_planner_failed")

    assert row.status == 200, f"the gate faulted and the request answered {row.status}"
    assert row.server_id == fleet.server_ids["resid"]
    assert row.residency_asked_server_id is None, (
        "a fault must not become an ask: SPEC-H4 reads this id's NULL as 'never consulted', and writing "
        "an id here would hide the gap the ticket is measuring rather than explaining it")
    assert row.residency_declined_by is None, (
        f"the row reads decline {row.residency_declined_by!r}; a planner fault is not one of the ruled "
        "declines and must not be recorded as one")
    assert len(events) == 1 and events[0]["stage"] == "hold", events
    assert events[0]["error"] == "ValueError", events
