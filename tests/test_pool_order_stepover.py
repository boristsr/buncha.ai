"""#557 option B on live traffic: an owner's `best`/`custom` order steps over an avoided machine.

The unit proofs are `test_routing_units.py` and `test_engine_trip.py`, and they show the sort. This
shows the consequence the ruling was written for. #556's measured outage had a `custom` profile whose
first entry was unreachable for 65 minutes: every request through it tried that machine first and
spent one of its two dispatch attempts (`_MAX_ATTEMPTS`) learning what the health cycle already knew,
because `routing/virtual.py` returned the owner's order unchanged.

Ruled 2026-12-13 (option B, #557 comment 23162): **the order decides who is tried first among the
machines the router currently believes can answer.** Two things that ruling does not change, and both
are checked here rather than only at the sort, because both are one refactor away from being true by
accident:

* A stepped-over machine is **demoted, not dropped**. A pool whose only member is avoided still serves,
  and its own traffic stays the probe that learns it recovered — so "the router has a bad feeling about
  the only machine that has this model" never becomes a refusal.
* What this reads is the router's own belief (`routing/reachability.py`), written here the way the
  health cycle writes it: #32's window. It is not a status. `Server.status` defaults to `offline`, so a
  machine the router has never probed looks exactly like one that stopped answering, and #32's answer to
  that is to try it.

Harness borrowed from `test_start_now_admission`, which owns the only rig that routes live traffic
through a `custom` pool; `test_queue_full_hint.py` borrows it the same way. The pin is deliberately not
in either test below: one request cannot have a pin, and §6.4's jump-to-front has its own proofs.
"""
from __future__ import annotations

import uuid
from datetime import timedelta

import httpx
import pytest
from fastapi import FastAPI, Request
from sqlmodel import select

import test_start_now_admission as sta  # the harness, reused rather than copied
from buncha_ai.db import get_session_factory
from buncha_ai.models import Server, utcnow

# Long set (#354): 2.6 s for the two — each starts two stub engines and a router, then waits on one
# real dispatch.
pytestmark = pytest.mark.slow

WINDOW_S = 120  # an open #32 window: the whole test is inside it


def _counting_engine(model: str, served_by: str, hits: list[str]) -> FastAPI:
    """`sta`'s stub engine, with a memory of the requests that actually reached it."""
    app = sta._engine(model, served_by, 0.0)

    @app.middleware("http")
    async def _record(request: Request, call_next):
        if request.url.path == "/v1/chat/completions":
            hits.append(served_by)
        return await call_next(request)

    return app


async def _fleet(uid: str, *, members: list[str]):
    """Two engines advertising the **same** model, behind one `custom` pool.

    `members` is the pool in the owner's order, spelled with the machine prefix the way a real curated
    pool is (`fatboysalimshady/qwen38-flash-next`'s entries all name their host). "A" is the first
    engine, "B" the second, which is what `served_by` and `hits` report.
    """
    model = f"sm-{uid}"
    port_a, port_b, router_port = sta._free_port(), sta._free_port(), sta._free_port()
    hits: list[str] = []
    engine_a = await sta._start(_counting_engine(model, "A", hits), port_a)
    engine_b = await sta._start(_counting_engine(model, "B", hits), port_b)
    router = await sta._start(sta.router_app, router_port)
    client = httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}", timeout=30)
    admin_id = await sta._admin_id()
    key = await sta._create_key(admin_id, f"po-{uid}")
    server_a = await sta._server(admin_id, port_a, "po-a")
    server_b = await sta._server(admin_id, port_b, "po-b")
    names = await _names(server_a, server_b)
    by_letter = {"a": server_a, "b": server_b}
    profile = f"pool-{uid}"
    await sta._profile(admin_id, profile, [f"{names[by_letter[letter]]}/{model}" for letter in members])
    return client, key, profile, server_a, server_b, hits, (engine_a, engine_b, router)


async def _names(*server_ids: int) -> dict[int, str]:
    """The names `_server` actually wrote — a pool entry has to spell them exactly."""
    async with get_session_factory()() as session:
        rows = (await session.exec(select(Server).where(Server.id.in_(list(server_ids))))).all()
    return {r.id: r.name for r in rows}


async def _avoid(server_id: int) -> None:
    """Open #32's window on a machine, which is how the router says *I have stopped believing it answers*.

    Only the window, not the status: a status change is eligibility's exclusion (§4) and would remove
    the candidate from the pool instead of demoting it, which is the distinction #557 is about.
    """
    async with get_session_factory()() as session:
        row = await session.get(Server, server_id)
        assert row is not None
        row.backoff_until = utcnow() + timedelta(seconds=WINDOW_S)
        session.add(row)
        await session.commit()


async def test_an_avoided_first_entry_is_stepped_over_and_never_called():
    """The outage shape, in one request: the owner's first entry is not tried, and its second is.

    The strong assertion is `hits`, not the status code. Failover alone would also answer 200 from B —
    after spending an attempt on A, which is the cost the ruling closed. `hits == ["B"]` says the
    avoided machine was never contacted at all.
    """
    uid = uuid.uuid4().hex[:8]
    client, key, profile, server_a, _b, hits, engines = await _fleet(uid, members=["a", "b"])
    try:
        await _avoid(server_a)
        answer = await sta._chat(client, key, profile)
        assert answer.status_code == 200, answer.text
        assert answer.json()["served_by"] == "B", answer.text
        assert hits == ["B"], f"the avoided first entry still took a dispatch attempt: {hits}"
    finally:
        await client.aclose()
        await sta._shutdown(*engines)


async def test_the_only_machine_left_is_avoided_and_still_serves():
    """Demote, do not delete: an avoided machine that is all there is still gets the request.

    Read from the ordering layer this is the tempting mistake — the router believes this machine cannot
    answer, so dropping it looks like the honest move. It is not: belief is not proof, there is nothing
    else to try, and the request is what finds out. Removing it would turn a bad feeling about the only
    host of a model into a `503 model_unavailable`.
    """
    uid = uuid.uuid4().hex[:8]
    client, key, profile, server_a, _b, hits, engines = await _fleet(uid, members=["a"])
    try:
        await _avoid(server_a)
        answer = await sta._chat(client, key, profile)
        assert answer.status_code == 200, answer.text
        assert answer.json()["served_by"] == "A", answer.text
        assert hits == ["A"], f"an avoided sole member was skipped rather than tried: {hits}"
    finally:
        await client.aclose()
        await sta._shutdown(*engines)
