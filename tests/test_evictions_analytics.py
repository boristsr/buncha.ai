"""Eviction analytics (#368): reading #344's shadow fleet-wide instead of by hand.

The eviction shadow records five columns per candidate and no route mined them, so answering the
question it exists to answer — *is spending this machine's cache ever worth it here* — meant writing
SQL over the ledger (`select shadow_evict_verdict, count(*), avg(shadow_evict_cost_ms) …`). That is
not what an operator does when choosing a threshold, and it is why #352's flip shadow got
`GET /analytics/flips` and #344's did not (#368).

`evict_report` mirrors `flip_report` over the same window and the same scope, grouped **per machine**
rather than per (key, model, pinned server): the eviction trade is one machine's residency, not one
client's routing map. Two consequences of that grouping are what this suite pins hardest, because they
are the places the two reports deliberately differ:

* masking follows the **machine's owner**, not the caller — a machine the viewer owns is named even
  on a stranger's rows, and a machine they do not own becomes `another server` with its figures kept
  (#206 applied to residency, where the economics belong to the operator of the engine);
* a verdict carried by an out-of-queue refusal (#133) has no machine to name, so it stays in the
  totals and `unattributed_rows` says how many, keeping buckets and totals reconcilable.

Also pinned: only the two priced verdicts carry a trade (`evict` cleared the enforcing floor, `costly`
did not) and their figures are means over the rows that carry a price, never over the window (#66);
`worth_it_rate` is that floor's utilisation and the number #344's acting commit picks its threshold
from; the ratio bands are anchored on the floor itself and cover every priced row exactly once; and a
deployment that never asked the question reports *not measured*, never *nothing worth evicting*.
"""
from __future__ import annotations

import asyncio
import os
import uuid
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlmodel import SQLModel

from llm_router.db import get_engine, get_session_factory
from llm_router.main import app
from llm_router.models import (
    ConnectMode,
    RequestLog,
    Server,
    User,
    utcnow,
)
from llm_router.monitor.analytics import OTHER_SERVER, evict_report
from llm_router.routing.residency import (
    _EVICT_ENFORCE_RATIO,
    EVICT_VERDICTS,
    VERDICT_COOLDOWN,
    VERDICT_COSTLY,
    VERDICT_EVICT,
    VERDICT_INFLIGHT,
    VERDICT_PINNED,
    VERDICT_UNKNOWN,
    VERDICT_WANTED,
    VERDICT_WINDOW,
)
from llm_router.security import hash_password

# Long set (#354): each test pays real argon2 hashes for its own pair of accounts.
pytestmark = pytest.mark.slow

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]
DEAD_ENGINE = "http://127.0.0.1:59997"


async def _seed_report() -> dict:
    """One owner, one stranger, and every verdict shape on machines either side of the scope line.

    Each call writes fresh accounts and fresh servers, so *that owner's* window is exactly the rows
    this helper just wrote and the assertions below can state exact figures rather than count
    everything every module has inserted into one shared database. The numbers are chosen so every
    mean and ratio is hand-computable, and so all four ratio bands are populated:

    `owned`   — the viewer's machine: their own traffic **and** a stranger's traffic on it, both
                attributed to the same named bucket, because residency is the machine's own economics.
    `theirs`  — a stranger's machine carrying the viewer's own traffic: in scope (#133) and therefore
                present, but masked, because the residency being described is not theirs (#206).
    refusal   — an out-of-queue refusal carrying a verdict: in the totals, in no bucket (#133).
    """
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    tag = uuid.uuid4().hex[:8]
    factory = get_session_factory()
    async with factory() as s:
        owner = User(username=f"ev-own-{tag}", password_hash=hash_password("evpass123"),
                     is_admin=False, is_active=True)
        stranger = User(username=f"ev-str-{tag}", password_hash=hash_password("evpass123"),
                        is_admin=False, is_active=True)
        s.add_all([owner, stranger])
        await s.commit()
        await s.refresh(owner)
        await s.refresh(stranger)

        owned_name, theirs_name = f"ev-owned-{tag}", f"ev-theirs-{tag}"
        owned = Server(owner_id=owner.id, name=owned_name, connect_mode=ConnectMode.direct,
                       engine_url=DEAD_ENGINE, single_model_mode=True)
        theirs = Server(owner_id=stranger.id, name=theirs_name, connect_mode=ConnectMode.direct,
                        engine_url=DEAD_ENGINE, single_model_mode=True)
        s.add_all([owned, theirs])
        await s.commit()
        await s.refresh(owned)
        await s.refresh(theirs)

        def row(user: User, server_id: int | None, verdict: str | None, model: str,
                cost: int | None, saved: int | None, waiters: int | None, *,
                refusal: bool = False) -> RequestLog:
            """One shadow row: the verdict the planner recorded, with its price and its waiting.

            A verdict stopped by a condition carries `saved_ms` and no `cost_ms`: the question never
            reached the weighing, so there is nothing to average (#66) — while a row with no verdict
            at all was never asked, and must not appear as a zero of any kind.
            """
            return RequestLog(
                user_id=user.id, server_id=server_id, model_requested=model, status=503 if refusal else 200,
                error_class="queue_full" if refusal else None,
                shadow_evict_verdict=verdict, shadow_evict_model=f"resident-{tag}" if verdict else None,
                shadow_evict_cost_ms=cost, shadow_evict_saved_ms=saved, shadow_evict_waiters=waiters,
            )

        resident = f"rival-{tag}"
        wanted = f"wanted-{tag}"
        # The viewer's own traffic on their machine: the two priced verdicts (ratios 3.0, 1.5, 1.2,
        # 0.8) and each of the five condition verdicts, plus one row the shadow never evaluated.
        s.add_all([
            row(owner, owned.id, VERDICT_EVICT, wanted, 100, 300, 2),
            row(owner, owned.id, VERDICT_EVICT, wanted, 200, 300, 1),
            row(owner, owned.id, VERDICT_COSTLY, wanted, 1_000, 1_200, 3),
            row(owner, owned.id, VERDICT_COSTLY, wanted, 500, 400, 0),
            row(owner, owned.id, VERDICT_COOLDOWN, wanted, None, 900, 2),
            row(owner, owned.id, VERDICT_INFLIGHT, wanted, None, 300, 1),
            row(owner, owned.id, VERDICT_PINNED, wanted, None, 100, 0),
            row(owner, owned.id, VERDICT_WANTED, wanted, None, 50, 4),
            row(owner, owned.id, VERDICT_WINDOW, wanted, None, 20, 1),
            row(owner, owned.id, VERDICT_UNKNOWN, wanted, None, 1_000, 2),
            row(owner, owned.id, None, wanted, None, None, None),
        ])
        # A stranger's traffic on the viewer's machine: the machine stays named, and its bucket gains
        # a priced swap of its own (#206 masks identities, never the economics of the viewer's engine).
        s.add_all([
            row(stranger, owned.id, VERDICT_EVICT, wanted, 2_000, 9_000, 5),
            row(stranger, owned.id, VERDICT_WINDOW, wanted, None, 600, 1),
        ])
        # The viewer's own traffic on a machine they do not own: in scope, and masked.
        s.add_all([
            row(owner, theirs.id, VERDICT_EVICT, wanted, 1_000, 5_000, 2),
            row(owner, theirs.id, VERDICT_COOLDOWN, wanted, None, 200, 1),
        ])
        # #344 also answers on the refusal that ended a wait (#133): a verdict with no machine.
        s.add(row(owner, None, VERDICT_COOLDOWN, wanted, None, 700, 3))
        await s.commit()
        return {
            "owner_id": owner.id, "owner_name": owner.username, "owner_pass": "evpass123",
            "owned_id": owned.id, "owned_name": owned_name,
            "theirs_id": theirs.id, "theirs_name": theirs_name,
            "stranger_name": stranger.username, "model": wanted, "resident": resident,
        }


def _report(user_id: int | None) -> dict:
    """The eviction report as one viewer sees it, over the 24 h window holding the seeded rows."""
    async def _go() -> dict:
        async with get_session_factory()() as s:
            return await evict_report(s, since=utcnow() - timedelta(hours=24), user_id=user_id)

    return asyncio.run(_go())


def test_the_report_counts_every_verdict_the_shadow_recorded():
    seed = asyncio.run(_seed_report())
    # The owner's window is exactly this seed's rows — their own traffic plus traffic on the machine
    # they own — so every figure below is one they can be asserted against (#133's scope).
    report = _report(seed["owner_id"])
    assert report["evaluated"] == 15  # the unevaluated row is absent, not a verdict (#66)
    assert report["verdicts"] == {
        VERDICT_EVICT: 4, VERDICT_COSTLY: 2, VERDICT_COOLDOWN: 3, VERDICT_UNKNOWN: 1,
        VERDICT_WINDOW: 2, VERDICT_WANTED: 1, VERDICT_PINNED: 1, VERDICT_INFLIGHT: 1}
    assert sorted(report["verdicts"]) == sorted(EVICT_VERDICTS)
    # Six rows reached the weighing; the five a condition stopped carry no price to average (#66).
    assert report["priced_rows"] == 6
    assert report["enforce_ratio"] == _EVICT_ENFORCE_RATIO


def test_the_priced_trade_is_reported_on_both_sides_per_verdict():
    """`evict` and `costly` are the same two numbers agreeing or failing, so each is priced alone."""
    seed = asyncio.run(_seed_report())
    report = _report(seed["owner_id"])
    # The four swaps the shadow approved: 300 + 300 + 9 000 + 5 000 ms of queueing removed, at
    # 100 + 200 + 2 000 + 1 000 ms of prefix rebuild.
    assert report["evict_rows"] == 4
    assert report["evict_saved_ms"] == 14_600 and report["evict_cost_ms"] == 3_300
    assert report["evict_avg_saved_ms"] == 3_650.0 and report["evict_avg_cost_ms"] == 825.0
    assert report["evict_max_saved_ms"] == 9_000
    # Waiting is a count as well as a duration: the same milliseconds mean different things at one
    # request and at five.
    assert report["evict_waiters"] == 10 and report["evict_max_waiters"] == 5
    # (3.0 + 1.5 + 4.5 + 5.0) / 4 — the mean ratio over the approved swaps.
    assert report["evict_avg_ratio"] == 3.5
    # The two that were weighed and failed the floor: 1.2x and 0.8x of their own cost.
    assert report["costly_rows"] == 2
    assert report["costly_saved_ms"] == 1_600 and report["costly_cost_ms"] == 1_500
    assert report["costly_avg_cost_ms"] == 750.0 and report["costly_avg_saved_ms"] == 800.0
    assert report["costly_avg_ratio"] == 1.0 and report["costly_max_saved_ms"] == 1_200
    assert report["costly_waiters"] == 3 and report["costly_max_waiters"] == 3
    # The floor's utilisation: four of the six weighed swaps cleared 2x. This is the figure #344's
    # acting commit chooses its threshold from, and the condition verdicts are not evidence for it.
    assert report["worth_it_rate"] == 0.667


def test_the_ratio_bands_are_anchored_on_the_floor_and_cover_every_priced_row():
    seed = asyncio.run(_seed_report())
    report = _report(seed["owner_id"])
    # Ratios 0.8, 1.5, 1.2, 3.0, 4.5, 5.0 against a floor of 2.0: one short of paying for itself, two
    # that pay but not twice over, one past the floor, two past double it.
    assert report["below_1x"] == 1
    assert report["from_1x"] == 2
    assert report["from_enforce_ratio"] == 1
    assert report["from_2x_enforce_ratio"] == 2
    # The bands are a partition of the weighed population, not a histogram over the window: a row a
    # condition stopped belongs to none of them (#66).
    assert (report["below_1x"] + report["from_1x"] + report["from_enforce_ratio"]
            + report["from_2x_enforce_ratio"]) == report["priced_rows"]
    assert report["priced_rows"] <= report["evaluated"]


def test_a_machine_the_viewer_owns_is_named_even_on_a_strangers_rows():
    """The masking difference from `flip_report`: residency belongs to the machine's operator."""
    seed = asyncio.run(_seed_report())
    report = _report(seed["owner_id"])
    buckets = report["buckets"]
    own = next(b for b in buckets if b["server_id"] == seed["owned_id"])
    assert own["server_masked"] is False and own["server_name"] == seed["owned_name"]
    assert own["server_count"] == 1
    # A stranger's swap on the viewer's machine is counted in the viewer's bucket: the queueing it
    # removes and the prefix it spends are both facts about the viewer's engine (#206 masks
    # identities, and this report carries none).
    assert own["evaluated"] == 12
    assert own["evict"] == 3 and own["costly"] == 2 and own["cooldown"] == 1
    assert own["window"] == 2  # one from each account, on the same machine
    assert own["evict_saved_ms"] == 9_600 and own["evict_cost_ms"] == 2_300
    assert own["costly_saved_ms"] == 1_600 and own["costly_cost_ms"] == 1_500
    assert own["max_waiters"] == 5  # the stranger's swap is the one with five requests waiting
    assert own["worth_it_rate"] == 0.6

    # The viewer's own traffic on a machine they do not own: kept, unnamed, and labelled.
    foreign = next(b for b in buckets if b["server_masked"])
    assert foreign["server_name"] == OTHER_SERVER and foreign["server_id"] is None
    assert foreign["evaluated"] == 2 and foreign["evict"] == 1 and foreign["cooldown"] == 1
    assert foreign["evict_saved_ms"] == 5_000 and foreign["evict_cost_ms"] == 1_000
    assert foreign["worth_it_rate"] == 1.0 and foreign["max_waiters"] == 2
    # The bucket says how many machines the label stands for (#206's scale-without-names promise).
    assert foreign["server_count"] == 1
    # Neither of the stranger's names appears anywhere in the report — not as a label, not leaked
    # through a figure.
    assert seed["stranger_name"] not in str(report)
    assert seed["theirs_name"] not in str(report)


def test_a_refusal_verdict_is_in_the_totals_and_said_to_have_no_machine():
    """#133's refusals carry verdicts with nothing to group them by; the report says which, so the
    buckets and the totals reconcile instead of quietly disagreeing."""
    seed = asyncio.run(_seed_report())
    report = _report(seed["owner_id"])
    assert report["unattributed_rows"] == 1
    assert report["verdicts"][VERDICT_COOLDOWN] == 3  # two on machines, one on the refusal
    assert sum(b["evaluated"] for b in report["buckets"]) == report["evaluated"] - 1
    assert sum(b["evaluated"] for b in report["buckets"]) + report["unattributed_rows"] == (
        report["evaluated"])


def test_an_admin_window_names_both_machines():
    """The same report read by a fleet operator: nothing is masked, because they own the fleet."""
    seed = asyncio.run(_seed_report())
    buckets = [b for b in _report(None)["buckets"]
               if b["server_name"] in (seed["owned_name"], seed["theirs_name"])]
    assert {b["server_name"] for b in buckets} == {seed["owned_name"], seed["theirs_name"]}
    assert all(not b["server_masked"] for b in buckets)
    theirs = next(b for b in buckets if b["server_name"] == seed["theirs_name"])
    assert theirs["server_id"] == seed["theirs_id"]
    # The viewer's two rows on that machine are the admin's whole view of it: one approved swap and
    # one cooldown, named rather than folded into a label.
    assert theirs["evaluated"] == 2 and theirs["evict"] == 1 and theirs["evict_saved_ms"] == 5_000


def test_a_window_the_shadow_never_asked_about_says_so_rather_than_zero_evictions():
    tag = uuid.uuid4().hex[:8]

    async def _go() -> dict:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
        async with get_session_factory()() as s:
            owner = User(username=f"ev-quiet-{tag}", password_hash=hash_password("evpass123"),
                         is_admin=False, is_active=True)
            s.add(owner)
            await s.commit()
            await s.refresh(owner)
            srv = Server(owner_id=owner.id, name=f"ev-quiet-srv-{tag}",
                         connect_mode=ConnectMode.direct, engine_url=DEAD_ENGINE,
                         single_model_mode=True)
            s.add(srv)
            await s.commit()
            # A served request that waited 5 s and a refusal, with no verdict anywhere: exactly the
            # deployment that reports "not measured" — the switch off, or nothing resident to push out.
            s.add_all([
                RequestLog(user_id=owner.id, server_id=srv.id, model_requested=f"q-{tag}",
                           status=200, queue_wait_ms=5_000),
                RequestLog(user_id=owner.id, server_id=None, model_requested=f"q-{tag}",
                           status=503, error_class="queue_full"),
            ])
            await s.commit()
        async with get_session_factory()() as s:
            return await evict_report(s, since=utcnow() - timedelta(hours=24), user_id=owner.id)

    report = asyncio.run(_go())
    # A quiet deployment must not read as "no swap was ever worth it": the waiting it logged is not
    # evidence about a counterfactual nobody weighed.
    assert report["evaluated"] == 0 and report["buckets"] == []
    assert report["priced_rows"] == 0 and report["unattributed_rows"] == 0
    assert report["worth_it_rate"] is None
    assert all(report["verdicts"][v] == 0 for v in EVICT_VERDICTS)
    assert report["evict_rows"] == 0 and report["evict_saved_ms"] == 0
    assert report["evict_avg_cost_ms"] is None and report["evict_avg_ratio"] is None
    assert report["costly_avg_saved_ms"] is None and report["costly_max_waiters"] is None
    assert report["below_1x"] == report["from_1x"] == 0


def test_a_tiny_resident_is_priced_as_free_and_still_counted_once():
    """A cost of 0 is a measurement, not a missing one: it must land in a band and never divide.

    SQLite answers a float division by zero with NULL, so an unguarded ratio would drop the row from
    the mean silently. The band predicate multiplies instead of dividing, which keeps the row in the
    population and says what it means: evicting a resident with nothing to rebuild is free.
    """
    tag = uuid.uuid4().hex[:8]

    async def _go() -> dict:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
        async with get_session_factory()() as s:
            owner = User(username=f"ev-free-{tag}", password_hash=hash_password("evpass123"),
                         is_admin=False, is_active=True)
            s.add(owner)
            await s.commit()
            await s.refresh(owner)
            srv = Server(owner_id=owner.id, name=f"ev-free-srv-{tag}",
                         connect_mode=ConnectMode.direct, engine_url=DEAD_ENGINE,
                         single_model_mode=True)
            s.add(srv)
            await s.commit()
            await s.refresh(srv)
            s.add_all([
                RequestLog(user_id=owner.id, server_id=srv.id, model_requested=f"f-{tag}",
                           status=200, shadow_evict_verdict=VERDICT_EVICT,
                           shadow_evict_model=f"f-r-{tag}", shadow_evict_cost_ms=0,
                           shadow_evict_saved_ms=0, shadow_evict_waiters=0),
                RequestLog(user_id=owner.id, server_id=srv.id, model_requested=f"f-{tag}",
                           status=200, shadow_evict_verdict=VERDICT_EVICT,
                           shadow_evict_model=f"f-r-{tag}", shadow_evict_cost_ms=10,
                           shadow_evict_saved_ms=90, shadow_evict_waiters=1),
            ])
            await s.commit()
        async with get_session_factory()() as s:
            return await evict_report(s, since=utcnow() - timedelta(hours=24), user_id=owner.id)

    report = asyncio.run(_go())
    assert report["evaluated"] == 2 and report["priced_rows"] == 2
    assert report["evict_rows"] == 2 and report["evict_cost_ms"] == 10 and report["evict_avg_cost_ms"] == 5.0
    # Both cleared the floor — a free swap always does — and both are counted, so the mean is over
    # two rows and the top band holds both.
    assert report["from_2x_enforce_ratio"] == 2 and report["from_enforce_ratio"] == 0
    assert report["worth_it_rate"] == 1.0
    # The zero-cost row contributes no ratio rather than an infinite one: 9.0 is the mean of the one
    # row that has a denominator.
    assert report["evict_avg_ratio"] == 9.0


# --------------------------------------------------------------------------- the surfaces
def _login(client: TestClient, username: str, password: str) -> None:
    client.get("/login")
    csrf = client.cookies.get("lr_csrf")
    r = client.post(
        "/login", data={"username": username, "password": password, "csrf_token": csrf},
        follow_redirects=False,
    )
    assert r.status_code == 303


def test_the_evictions_route_answers_for_the_window_it_is_asked_about():
    seed = asyncio.run(_seed_report())
    with TestClient(app) as c:
        _login(c, seed["owner_name"], seed["owner_pass"])
        r = c.get("/admin/api/v1/analytics/evictions?window=24h")
        assert r.status_code == 200, r.text
        body = r.json()
        assert {"evaluated", "verdicts", "priced_rows", "enforce_ratio", "worth_it_rate",
                "unattributed_rows", "evict_saved_ms", "evict_avg_ratio", "below_1x",
                "from_enforce_ratio", "buckets"} <= set(body)
        # The caller's own scope, so the same figures the report test derives (#133).
        assert body["evaluated"] == 15 and body["priced_rows"] == 6
        assert body["verdicts"][VERDICT_EVICT] == 4 and body["worth_it_rate"] == 0.667
        assert body["enforce_ratio"] == 2.0
        # An API response carries the label, not the stranger's machine (#206).
        masked = [b for b in body["buckets"] if b["server_masked"]]
        assert masked and all(b["server_name"] == OTHER_SERVER for b in masked)
        assert seed["theirs_name"] not in r.text and seed["stranger_name"] not in r.text
        # #351's absolute period answers on this route too, and a bound that cannot be parsed is a
        # 422 rather than a silent fallback to the rolling window.
        fixed = c.get(f"/admin/api/v1/analytics/evictions?from={seed['owner_name']}")
        assert fixed.status_code == 422


def test_the_analytics_page_shows_the_eviction_trade_and_hides_a_strangers_machine():
    """#387: the card #368's route never got.

    A shadow whose only reader is `curl` is a shadow nobody reads, and the figure #344's acting
    commit re-chooses its threshold from — `worth_it_rate` against the 2× floor — was exactly that.
    So the page has to carry the tiles, the per-machine rows, and the two honesty figures that say
    how much either is worth: `priced_rows` (means are never over all judged attempts) and
    `unattributed_rows` (a refusal's verdict is in every tile and in no machine row, #133).
    """
    seed = asyncio.run(_seed_report())
    with TestClient(app) as c:
        _login(c, seed["owner_name"], seed["owner_pass"])
        page = c.get("/analytics?window=24")
        assert page.status_code == 200, page.text
        assert "Resident-model eviction" in page.text
        assert "Would evict" in page.text and "Below the floor" in page.text
        # 4 approved swaps of 6 weighed, printed beside the floor it is measured against.
        assert '67% <span class="muted">vs 2×</span>' in page.text
        # The tiles average, the machine rows sum: 3 650 ms of queueing removed per approved swap at
        # 825 ms of rebuild, and on their own machine 9 600 removed against 2 300 spent.
        assert "3,650" in page.text and "825" in page.text
        assert "9,600" in page.text and "2,300" in page.text
        assert "The two figures above average the 6 attempts" in page.text
        # The majority of this window's verdicts have no machine to attribute them to (#133), and a
        # per-machine figure read without that number is read wrong.
        assert "1 of the 15" in page.text
        # Their own machine, named, with the grouped "not idle" column reconciling against the
        # verdict histogram the route reports separately.
        assert seed["owned_name"] in page.text
        assert "In flight 1 · Pinned 1 · Wanted 1 · Residency window 2" in page.text
        # A machine they do not own is figures without identity (#206), with the line that says so.
        assert OTHER_SERVER in page.text
        assert "A machine you do not own keeps its counts" in page.text
        assert seed["theirs_name"] not in page.text and seed["stranger_name"] not in page.text

    with TestClient(app) as c:
        # A fleet operator owns the fleet, so nothing is masked and the machine's own name appears.
        _login(c, ADMIN_USER, ADMIN_PASS)
        page = c.get("/analytics?window=24")
        assert page.status_code == 200, page.text
        assert seed["theirs_name"] in page.text and seed["owned_name"] in page.text


def test_a_page_with_no_verdicts_says_not_measured_rather_than_nothing_worth_evicting():
    """#66 on the card: an empty table is not evidence that eviction is never wanted here."""
    seed = asyncio.run(_seed_report())
    with TestClient(app) as c:
        _login(c, seed["owner_name"], seed["owner_pass"])
        # The seed's rows are real and recent, so the window that holds none of them is a period in
        # the past rather than a filter that hides them.
        page = c.get("/analytics?from=2001-01-01T00:00&to=2001-01-02T00:00")
        assert page.status_code == 200, page.text
        assert "Resident-model eviction" in page.text
        assert "not measured" in page.text
        assert "no eviction was ever worth it" in page.text
        assert "Would evict" not in page.text
