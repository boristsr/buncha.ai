"""Cooldown tuning instrumentation (#718): reading what the windows are worth instead of guessing.

Six settings hold something back for a while — the pin-flip window (#352), the swap ping-pong window
and its rate axis (#333), the load-failure window (#312), the mid-swap re-check window (#181), and the
notification spike window (#110). The ticket asks for instrumentation that says what the *best values*
are. What lands here is the measurement half: what each window refused, what it was followed by, and
which windows have no durable record at all.

The parts this suite pins, because they are the places a reader could be misled:

* the **ask-back** gap is measured against the machine that was refused and the model it was refused
  for — a later 200 on another machine, or of another model, is not evidence about this hold;
* a refusal with no machine (#133) stays in the totals and gets its own `no machine named` row, so
  buckets and totals reconcile;
* masking follows the **machine's owner** like `/evictions` (#206): a stranger's traffic on the
  viewer's machine is attributed to the named machine, while a machine the viewer does not own
  becomes `another server` with its figures kept;
* the two unmeasurable knobs are reported in `gaps`, not scored zero — an operator must not read a
  quiet report as evidence that `warm_busy_cooldown_s` or `notify_spike_cooldown_s` is right (#66);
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
    """Every evidence shape a cooldown window leaves in the ledger, on both sides of the scope line.

    The model name carries this call's tag, so the report read over it counts the rows written here
    rather than the whole shared ledger. Times are back from `utcnow()` and the window starts well
    before them, so what is under test is the pairings and the masking, not the period's bound.

    `owned`   — the viewer's machine: their own refusal **and** a stranger's refusal on it, both
                attributed to the same named bucket, because the swap economics are the machine's.
    `theirs`  — a stranger's machine carrying a stranger's refusal: outside the owner's scope.
    refusal   — an out-of-queue refusal (#133): in the totals, in no bucket.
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

        def add(user: User, server_id: int | None, *, status: int = 200,
                error_class: str | None = None, flip: str | None = None,
                minutes_ago: float = 5, seconds_ago: float = 0.0,
                of_model: str | None = None) -> None:
            """One ledger row: a refusal, a served turn, or a shadow verdict, at a stated instant.

            `of_model` lets the load-failure family run on a model of its own. Both families are
            paired by (machine, model), so a served turn written for the warm model must not read as
            the swap window's ask-back — that conflation is exactly what the report has to avoid.
            """
            chosen = of_model or model
            s.add(RequestLog(
                user_id=user.id, key_id=None, server_id=server_id, model_requested=chosen,
                model_resolved=chosen, status=status, error_class=error_class,
                admission_note="3:swap_cooldown" if error_class == SWAP else None,
                flip_verdict=flip, ts=now - timedelta(minutes=minutes_ago, seconds=seconds_ago),
            ))

        # Swap refusals: the owner's own, a stranger's on the owner's machine, and a stranger's on
        # the stranger's machine (out of the owner's scope).
        add(owner, owned.id, status=503, error_class=SWAP, minutes_ago=20)
        add(stranger, owned.id, status=503, error_class=SWAP, minutes_ago=15)
        add(stranger, theirs.id, status=503, error_class=SWAP, minutes_ago=10)
        # The ask-back: `owned` serves the refused model 70 s after the owner's refusal. The 200 on
        # `theirs` is another machine's answer, and a non-200 never ends a hold.
        add(owner, owned.id, minutes_ago=18, seconds_ago=50)
        add(stranger, theirs.id, minutes_ago=8)
        add(owner, owned.id, status=503, error_class="queue_full", minutes_ago=19)
        # Out-of-queue refusal (#133): in the totals, in no bucket.
        add(owner, None, status=503, error_class=SWAP, minutes_ago=5)

        # Load-failure refusals on the owner's machine and the first attempt that followed each:
        # one served, one failed — the two answers that say whether the window earned its keep. They
        # run on `warm_model` so none of these turns can be read as the swap window's ask-back.
        add(owner, owned.id, status=503, error_class="model_load_failed", minutes_ago=12,
            of_model=warm_model)
        add(owner, owned.id, minutes_ago=11, of_model=warm_model)
        add(owner, owned.id, status=503, error_class="model_warming", minutes_ago=9,
            of_model=warm_model)
        add(stranger, owned.id, status=502, error_class="upstream_5xx", minutes_ago=7,
            of_model=warm_model)

        # The displacement shadow's verdicts, which choose `pin_flip_cooldown_s`. `no_alt` is a
        # displacement-shaped row that says nothing about the window and must not enter the rate. They
        # ride the warm model on purpose: a verdict row is a served turn, and a served turn of the
        # *refused* model is precisely what ends a swap hold — the ask-back must not be able to read
        # these as one.
        for flip in ("displaced", "displaced", "cooldown", "no_alt"):
            add(owner, owned.id, flip=flip, minutes_ago=4, of_model=warm_model)
        await s.commit()

    return {"owner_id": owner.id, "stranger_id": stranger.id, "model": model,
            "owned_name": owned.name, "theirs_name": theirs.name,
            "since": now - timedelta(hours=1)}


def _report(data: dict, user_id: int | None) -> dict:
    async def _go() -> dict:
        factory = get_session_factory()
        async with factory() as s:
            return await cooldown_report(s, since=data["since"], user_id=user_id)
    return asyncio.run(_go())


def test_the_swap_window_reports_its_refusals_and_its_ask_back() -> None:
    data = asyncio.run(_seed())
    swap = _report(data, data["owner_id"])["swap"]
    assert swap["refusals"] == 3, "the owner's refusal, a stranger's on the owner's machine, and #133's"
    assert swap["ask_back_measured"] == 1, (
        "only a refusal whose own machine served that model again is measurable: another machine "
        "answering, or a non-200, does not end this hold")
    assert swap["ask_back_p50_s"] == 70.0, swap
    assert swap["ask_back_p90_s"] == 70.0
    assert swap["ask_back_max_s"] == 70.0
    assert swap["ping_pong_value_s"] == 60.0, (
        "the effective value travels with the figure it is read against")
    assert swap["rate_window_s"] == 300.0 and swap["max_swaps"] == 12
    assert swap["live_holds_now"] == 0


def test_the_load_failure_window_reports_what_a_retry_did() -> None:
    data = asyncio.run(_seed())
    warm = _report(data, data["owner_id"])["warm"]
    assert warm["refusals"] == 2, "one failed load and one exhausted warming wait, both on this test's model"
    assert warm["retry_measured"] == 2, "each refusal had a later attempt on the same machine and model"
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


def test_machines_are_named_by_owner_and_masked_like_evictions() -> None:
    """Read as the owner and as the stranger: each names its own machine and masks the other's.

    The owner's machine carries a stranger's refusal too — the residency and swap economics belong to
    the engine, not the caller — while the stranger's own machine, which the owner's scope can reach
    only through the stranger's traffic on it, becomes `another server` with its figures kept (#206).
    """
    data = asyncio.run(_seed())
    as_owner = {m["server_name"]: m for m in _report(data, data["owner_id"])["machines"]}
    assert as_owner[data["owned_name"]]["refusals"] == 2, (
        "the viewer's machine carries a stranger's refusal too")
    assert as_owner[data["owned_name"]]["ask_back_p50_s"] == 70.0
    assert as_owner["no machine named"]["refusals"] == 1
    totals = sum(m["refusals"] for m in _report(data, data["owner_id"])["machines"])
    assert totals == _report(data, data["owner_id"])["swap"]["refusals"], (
        "buckets and totals must reconcile, #133's row included")

    as_stranger = {m["server_name"]: m for m in _report(data, data["stranger_id"])["machines"]}
    assert data["theirs_name"] in as_stranger, "the stranger names their own machine"
    assert as_stranger["another server"]["refusals"] == 1, (
        "the owner's machine becomes the masked bucket for the stranger, figures kept")
    assert data["owned_name"] not in as_stranger


def test_a_scope_read_only_sees_its_own_traffic_and_its_own_machines() -> None:
    data = asyncio.run(_seed())
    report = _report(data, data["owner_id"])
    assert report["swap"]["refusals"] == 3, (
        "the stranger's refusal on the stranger's machine is out of scope")
    names = [m["server_name"] for m in report["machines"]]
    assert data["owned_name"] in names and "no machine named" in names
    assert data["theirs_name"] not in names


def test_the_unmeasurable_windows_are_stated_as_gaps_not_zeros() -> None:
    report = _report(asyncio.run(_seed()), None)
    gap_ids = {g["id"] for g in report["gaps"]}
    assert gap_ids == {"warm_busy_cooldown_s", "notify_spike_cooldown_s"}
    for gap in report["gaps"]:
        assert gap["value_s"] > 0, "the value is still reported; only the evidence is missing"
        assert gap["why"], "a gap has to say why it is a gap"
    assert len(report["knobs"]) == len(KNOBS) == 6
    measured = {k["id"]: k["measured"] for k in report["knobs"]}
    assert measured["warm_busy_cooldown_s"] is False
    assert measured["notify_spike_cooldown_s"] is False
    assert measured["model_swap_cooldown_s"] is True
    assert measured["warm_cooldown_s"] is True
    assert measured["pin_flip_cooldown_s"] is True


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
    assert report["pin_flip"]["suppressed_rate"] is None, "a quiet window is not a 0 % window"
    assert report["warm"]["retry_success_rate"] is None
    assert report["swap"]["ask_back_p50_s"] is None
    assert report["machines"] == []
    assert "not measured" in report["verdict"]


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
        assert {g["id"] for g in body["gaps"]} == {"warm_busy_cooldown_s", "notify_spike_cooldown_s"}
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
