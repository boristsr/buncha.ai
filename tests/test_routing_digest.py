"""#408: the routing digest — one window read the way the queue work needs reading.

The next pieces of queue work (#393's fleet-wide pool, #381's residency lease, #411's swap pricing) are
sized from measurements, and the deployment that will produce them is a container nobody can shell into.
So the measurement surface is what is under test here, not a chart:

* **the classes are kept apart** — a fault, a refusal, a route gap and a caller that hung up are four
  different answers, and #234/#322/#334 each pulled one of them out of the fleet's error rate;
* **the two windows are kept apart** — a gate that ran and found the model resident is not a load, and
  quantiles taken over both read as `p50 0 ms` (#211);
* **absent is not zero** — a shadow with its switch off and a shadow that found nothing leave different
  numbers in `evaluated`, and #397's acting commit is chosen from exactly that difference (#66);
* **the text says which of the two it is**, is ASCII, and does not differ from the page or from
  `/digest.txt`;
* **the scope and the masking are the listing's**, because a detail page with its own rules is a second
  answer to "what may this viewer see" for the same row (#206).

One dataset per module (`seed()`), built once, because most of these assertions are about *counts*: a
dataset that grew per test would make every expected number a sum over the tests that ran first.
"""
from __future__ import annotations

import asyncio
import copy
import html
import os
import uuid
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai import models
from buncha_ai.admin.digest import digest_text
from buncha_ai.auth.tokens import generate_client_key, hash_token
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import (
    CLIENT_CANCELLED,
    PREWARM_LOAD,
    ClientKey,
    ConnectMode,
    RequestLog,
    Server,
    User,
    utcnow,
)
from buncha_ai.monitor import analytics
from buncha_ai.proxy.route_gaps import GAP_ENDPOINT
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]

_TAG = uuid.uuid4().hex[:10]
MODEL = f"digest-model-{_TAG}"        # the name most rows here ask for
STARVED = f"digest-starved-{_TAG}"    # a second name, refused, so per-model grouping has two rows
OWNER_KEY_NAME = f"digest-owner-key-{_TAG}"
STRANGER_KEY_NAME = f"digest-stranger-key-{_TAG}"
SERVER_A = f"digest-srv-a-{_TAG}"     # owned by the non-admin viewer
SERVER_B = f"digest-srv-b-{_TAG}"     # owned by the stranger
CONV_A = "c0ffee" + _TAG[:26]         # conversation ids are hashes; these are opaque to the router
CONV_B = "beef" + _TAG[:28]
LEASE_RESIDENT = f"digest-resident-{_TAG}"  # the model #381's lease rows name as the machine's holder


def _seed() -> dict:
    """Ten client rows and one pre-warm row, each written to make one digest line mean something.

    Row shapes:

    * `served_a_owner` / `served_b_stranger` / `served_a_displaced` — served, with a queue wait, and
      between them every shadow verdict this dataset has to count (a `no_alt` and a `displaced` flip,
      one `evict`, one `same` and one `idle_fill` backlog with its #397 startability recorded, and three
      turns of two conversations).
    * `cold_a_stranger` — served on A and the only row that *paid* for a load (`warm_gate_ms` 6.5 s),
      while two other served rows have `warm_gate_ms` 0: the gate ran and the model was already there.
      That split is what the load section is for (#211).
    * `refused_full` (503), `refused_timeout` (504, waited the 600 s ceiling #409 ships) and
      `refused_unavailable` (503, under a second, starved name) — null-server rows, so the refusal
      figures and the per-model table can both see them (#133).
    * `gone_owner` — 499 `client_cancelled`: a caller that hung up, which is not a fault (#322).
    * `engine_5xx` — a machine's own fault.
    * `route_gap` — an engine's "no such route" answer: a failed attempt, never a fault (#234).
    * the pre-warm row — the router's own load (#334), `warm_gate_ms` 30 s. It is in the ledger and must
      appear in no digest figure at all, which is why its load is the largest number in the dataset.
    """
    info: dict = {}

    async def _go() -> None:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            if admin is None:
                admin = User(username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS), is_admin=True)
                session.add(admin)
                await session.commit()
                await session.refresh(admin)

            def _user(name: str) -> User:
                return User(username=name, password_hash=hash_password("passw0rd123"))

            owner = _user(f"digest-owner-{_TAG}")
            stranger = _user(f"digest-stranger-{_TAG}")
            outsider = _user(f"digest-outsider-{_TAG}")
            session.add_all([owner, stranger, outsider])
            await session.commit()
            for person in (owner, stranger, outsider):
                await session.refresh(person)

            def _server(name: str, owner_id: int) -> Server:
                return Server(owner_id=owner_id, name=name, connect_mode=ConnectMode.direct,
                              engine_url="http://127.0.0.1:1")

            server_a = _server(SERVER_A, owner.id)
            server_b = _server(SERVER_B, stranger.id)
            session.add_all([server_a, server_b])
            await session.commit()
            for machine in (server_a, server_b):
                await session.refresh(machine)

            owner_key = ClientKey(user_id=owner.id, name=OWNER_KEY_NAME,
                                  key_hash=hash_token(generate_client_key()), key_prefix="sk-lr-dg")
            stranger_key = ClientKey(user_id=stranger.id, name=STRANGER_KEY_NAME,
                                     key_hash=hash_token(generate_client_key()), key_prefix="sk-lr-ds")
            session.add_all([owner_key, stranger_key])
            await session.commit()
            for credential in (owner_key, stranger_key):
                await session.refresh(credential)

            ts = utcnow()

            def _row(**fields) -> RequestLog:
                base = {
                    "ts": ts, "model_requested": MODEL, "model_resolved": MODEL,
                    "user_id": owner.id, "key_id": owner_key.id, "server_id": server_a.id,
                }
                return RequestLog(**{**base, **fields})

            rows = {
                # Served on A, waited 5 s, gate ran with nothing to load. Holds a `no_alt` flip and a
                # `same` backlog with startability left NULL — the row is one the shadow judged before
                # #397 recorded what the machine could do — so the cross-tab must show "not recorded"
                # rather than invent a state. Third turn of a conversation the residency shadow judged
                # worth holding.
                "served_a_owner": _row(
                    status=200, latency_ms=1_000, ttft_ms=200, queue_wait_ms=5_000, warm_gate_ms=0,
                    prompt_tokens=100, completion_tokens=200, cached_tokens=40, streamed=True,
                    pin_state="hit", model_status="ready",
                    flip_verdict="no_alt",
                    backlog_verdict="same", backlog_alt_count=0,
                    # #475: the trade today's order makes silently. This request went to A while B held
                    # the model and was mid-turn; B was projected to free up in 2 s (its own queue depth
                    # times its measured mean served time), and rebuilding this chain on A was priced at
                    # 6 s, so waiting would have been the expensive side. Both figures, and the flag
                    # saying the wait is a projection rather than the one-second floor.
                    warm_wait_verdict="start-cheaper", warm_wait_spared_server_id=server_b.id,
                    warm_wait_ms=2_000, warm_wait_cost_ms=6_000, warm_wait_drain_measured=True,
                    conversation_id=CONV_A, conv_turn_no=3, conv_prefix_blocks=2,
                    conv_chain_chars=4_000, shadow_conv_eligible=True,
                    shadow_hold_ms=60_000, shadow_saved_ms=1_234,
                    # #381: deliberately no lease columns. This row's `warm_gate_ms` is 0 — the model was
                    # already on the machine, so there was no hand-over for the rule to weigh and every
                    # column stays NULL (#66). `evaluated` is therefore 2 of the 4 rows on machine A, and
                    # the digest has to say so rather than counting a silent row as agreement.
                ),
                # Another account's request on the viewer's machine, and the only row that paid for a
                # load. Its eviction verdict and its first turn are what the masked detail page shows.
                "cold_a_stranger": _row(
                    user_id=stranger.id, key_id=stranger_key.id,
                    status=200, latency_ms=800, ttft_ms=800, warm_gate_ms=6_500,
                    prompt_tokens=50, completion_tokens=50, pin_state="hit", model_status="loading",
                    shadow_evict_verdict="evict", shadow_evict_model=f"digest-evicted-{_TAG}",
                    shadow_evict_cost_ms=900, shadow_evict_saved_ms=5_000, shadow_evict_waiters=3,
                    conversation_id=CONV_B, conv_turn_no=1,
                    # #381: the machine changed hands for this request — `warm_gate_ms` 6 500 is the load
                    # it paid — and the lease rule agrees with that: the resident's burst had run out, so
                    # there was nothing to hold and the hand-over was granted. The waiting spent here
                    # belongs to the model being pushed out, which is why the granted column is read
                    # apart from the held one rather than added to it.
                    shadow_lease_verdict="granted", shadow_lease_owner=LEASE_RESIDENT,
                    shadow_lease_wait_ms=4_000, shadow_lease_waiters=2,
                    shadow_lease_age_ms=45_000,
                ),
                # The stranger's own machine: invisible to the A owner, so it is the row the scope test
                # expects to find *not* in their digest. #475: the other side of that shadow — B was
                # chosen over A, which held the model but was mid-turn with nobody queued ahead of it, so
                # its wait is the one-second floor (`warm_wait_drain_measured` false), and the rebuild
                # price on B was 1.5 s: waiting would have been cheaper. This is the row type #475 exists
                # to count.
                "served_b_stranger": _row(
                    user_id=stranger.id, key_id=stranger_key.id, server_id=server_b.id,
                    status=200, latency_ms=600, ttft_ms=300, queue_wait_ms=50,
                    prompt_tokens=30, completion_tokens=10,
                    warm_wait_verdict="wait-cheaper", warm_wait_spared_server_id=server_a.id,
                    warm_wait_ms=1_000, warm_wait_cost_ms=1_500, warm_wait_drain_measured=False,
                ),
                # Refusals: null-server rows (#133). One at the ceiling #409 ships, so the deepest
                # bucket has a row in it, and one under a name nothing can serve, so a starved model has
                # a row that no per-server table can show.
                "refused_full": _row(
                    server_id=None, status=503, error_class="queue_full",
                    queue_wait_ms=12_000, latency_ms=12_000,
                    admission_note="1:queue_full,2:warming",
                ),
                "refused_timeout": _row(
                    server_id=None, status=504, error_class="queue_timeout",
                    queue_wait_ms=600_000, latency_ms=600_000,
                ),
                "refused_unavailable": _row(
                    server_id=None, status=503, error_class="model_unavailable",
                    model_requested=STARVED, model_resolved=None, latency_ms=0,
                ),
                # A caller that hung up: failed, and not a fault (#322).
                "gone_owner": _row(
                    server_id=None, status=499, error_class=CLIENT_CANCELLED,
                    queue_wait_ms=7_000, latency_ms=7_000,
                ),
                # A machine's own fault, and an engine's "no such route" answer (#234). #475: the trade
                # was observed here too — the order passed a warm machine over and the startable one then
                # answered 5xx — but there was no chain to price, so the verdict is `unpriced`: a row that
                # happened, kept apart from the two verdicts so the ratio is not taken over a subset
                # nobody chose (#66). Engine-failure rows carry the shadow for this reason.
                "engine_5xx": _row(
                    user_id=stranger.id, key_id=stranger_key.id, server_id=server_b.id,
                    status=502, error_class="upstream_5xx", queue_wait_ms=100, latency_ms=300,
                    warm_wait_verdict="unpriced", warm_wait_spared_server_id=server_a.id,
                    warm_wait_ms=1_000, warm_wait_cost_ms=None, warm_wait_drain_measured=False,
                ),
                "route_gap": _row(
                    user_id=stranger.id, key_id=stranger_key.id, server_id=server_b.id,
                    status=404, error_class=GAP_ENDPOINT, gap_reason="known", latency_ms=20,
                ),
                # Passed over by a machine that kept its own queue, with #397's answer recorded: the
                # preferred model was `loadable` there, so this is under-use, not an idle machine.
                "served_a_displaced": _row(
                    status=200, latency_ms=900, ttft_ms=100, queue_wait_ms=8_000, warm_gate_ms=0,
                    prompt_tokens=20, completion_tokens=5,
                    flip_verdict="displaced", flip_pinned_server_id=server_b.id, flip_cost_ms=3_000,
                    backlog_verdict="idle_fill", backlog_alt_rank=1, backlog_alt_wait_ms=6_500,
                    backlog_alt_model=MODEL, backlog_alt_count=4, backlog_alt_startable="loadable",
                    conversation_id=CONV_A, conv_turn_no=4,
                    shadow_conv_eligible=False, shadow_interrupt_id=CONV_B,
                    # #381: the shape the ceiling exists to break, and the one row in this dataset that
                    # shows the shadow writing on a *served* row. The machine was asked straight back to
                    # the model its last swap dropped 22 s ago — `age_ms` is that interval — so the lease
                    # rule would have kept it there and this caller waited 8 s behind the hold before it
                    # was admitted anyway. That is the interval #381's acting default has to sit above,
                    # and the reason `age_ms` is the one column the digest gets exact quantiles for.
                    shadow_lease_verdict="rotation", shadow_lease_owner=LEASE_RESIDENT,
                    shadow_lease_hold_ms=2_000, shadow_lease_wait_ms=8_000,
                    shadow_lease_waiters=1, shadow_lease_age_ms=22_000,
                ),
            }
            for row in rows.values():
                session.add(row)
            # The router's own work (#334): the biggest load in the dataset, and in no figure at all.
            session.add(RequestLog(
                ts=ts, model_requested=MODEL, model_resolved=MODEL, server_id=server_a.id,
                status=200, error_class=PREWARM_LOAD, latency_ms=30_000, warm_gate_ms=30_000,
            ))
            await session.commit()
            for name, row in rows.items():
                await session.refresh(row)
                info[f"{name}_id"] = row.id

            info.update(
                model=MODEL, starved=STARVED, admin_id=admin.id,
                owner_id=owner.id, stranger_id=stranger.id, outsider_id=outsider.id,
                server_a_id=server_a.id, server_b_id=server_b.id,
                owner_key_id=owner_key.id, stranger_key_id=stranger_key.id,
                since=ts - timedelta(minutes=5),
            )

    asyncio.run(_go())
    return info


_CACHED: dict = {}


def seed() -> dict:
    """The module's dataset, built once so every expected count stays a literal."""
    if not _CACHED:
        _CACHED.update(_seed())
    return _CACHED


_VIEWERS: dict = {}


def viewers() -> dict:
    """Two accounts with no servers and no traffic, for the page-gating tests.

    Cached the same way as `seed()`, because the suite runs files and tests in a random order and a
    gating test cannot assume the dataset test ran before it.
    """
    if not _VIEWERS:
        tag = uuid.uuid4().hex[:8]
        names = {"normal": f"digest-viewer-{tag}", "nobody": f"digest-nobody-{tag}"}

        async def _go() -> None:
            factory = get_session_factory()
            async with factory() as session:
                session.add_all([
                    User(username=name, password_hash=hash_password("passw0rd123"))
                    for name in names.values()
                ])
                await session.commit()

        asyncio.run(_go())
        _VIEWERS.update(names)
    return _VIEWERS


def _run(coro_fn):
    async def _go():
        factory = get_session_factory()
        async with factory() as session:
            return await coro_fn(session)

    return asyncio.run(_go())


def _digest(**kwargs) -> dict:
    info = seed()
    return _run(lambda s: analytics.routing_digest(
        s, since=info["since"], until=None, **kwargs))


def _login(client: TestClient, username: str, password: str) -> None:
    client.get("/login")
    r = client.post(
        "/login", data={"username": username, "password": password,
                        "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    )
    assert r.status_code == 303, r.text


# --------------------------------------------------------------------------- the classes
def test_digest_keeps_faults_refusals_gaps_and_departures_apart():
    """Four kinds of failure row, four figures, and none of them a slice of the wrong total.

    #234 pulled route gaps out of a server's error rate, #322 pulled callers who hung up out of it, and
    #334 pulled the router's own attempts out of the traffic count altogether. A digest that blended
    them would re-answer three settled questions, and the operator's first read of a container they
    cannot log into would be the blend.
    """
    info = seed()
    digest = _digest()
    totals = digest["totals"]

    # Ten rows in the window, all of them traffic: the pre-warm row is in the ledger and in no figure
    # here, which is the only reason this dataset has eleven rows and this number is ten (#334).
    assert totals["requests"] == 10
    assert totals["served"] == 4
    assert totals["failed"] == 6
    # Faults are the failed rows minus the gap and minus the departure.
    assert totals["faults"] == 4
    assert totals["unsupported"] == 1
    assert totals["abandoned"] == 1
    # A refusal is the row that named no server (#133). The `client_cancelled` row here is null-server,
    # so it is counted as a refusal as well as a departure: both are true of it, and the digest says so
    # in two places rather than choosing one.
    assert totals["refusals"] == 4
    assert totals["streamed"] == 1
    assert totals["prompt_tokens"] == 200
    assert totals["completion_tokens"] == 265
    assert totals["cached_tokens"] == 40
    # The window's own evidence: a digest that prints its first row says whether traffic arrived.
    assert totals["first_ts"] is not None and totals["last_ts"] is not None
    assert info["since"] <= totals["first_ts"]

    refusal_classes = {r["error_class"]: r for r in digest["refusals"]}
    assert set(refusal_classes) == {
        "queue_full", "queue_timeout", "model_unavailable", CLIENT_CANCELLED}
    assert refusal_classes["queue_full"]["statuses"] == "503"
    assert refusal_classes["queue_timeout"]["count"] == 1
    engine_classes = {r["error_class"]: r for r in digest["engine_errors"]}
    assert set(engine_classes) == {"upstream_5xx", GAP_ENDPOINT}
    # Each class appears in exactly one list: the router's admission decisions beside the router's own
    # decisions, an engine's answers beside an engine's answers.
    assert "upstream_5xx" not in refusal_classes and "queue_full" not in engine_classes
    assert refusal_classes["model_unavailable"]["models"] == 1


# --------------------------------------------------------------------------- the two windows
def test_digest_buckets_deep_waits_with_the_served_and_refused_share():
    """The wait histogram covers every row, and says inside each bucket whether waiting paid off.

    A depth bound is sized against how many rows waited how long (#393), and the same column means
    different things depending on whether the deep wait bought a slot or only postponed a refusal. So a
    bucket that cannot show the split cannot answer the question.
    """
    wait = _digest()["queue_wait"]

    # Seven rows waited; one of them sat at the ceiling #409 ships, so the deepest bucket is not empty.
    assert wait["all"]["rows"] == 7
    assert wait["all"]["max_ms"] == 600_000
    assert wait["served"]["rows"] == 3
    # Four rows were refusals, but only three of them waited: a name nothing can serve is answered at
    # once, with no wait to report. So this figure is the waits that exist, not the refusals that
    # happened, and the digest prints both numbers rather than one of them.
    assert wait["refused"]["rows"] == 3
    # Quantiles are over served rows only: a refusal's wait is the ceiling it was refused at, not a
    # distribution anyone could tune, and mixing them would let one timeout dominate p99.
    assert wait["served"]["p50_ms"] == 5_000
    assert wait["served"]["max_ms"] == 8_000
    assert "p50_ms" not in wait["refused"]
    assert wait["refused"]["max_ms"] == 600_000

    buckets = {b["bucket"]: b for b in wait["buckets"]}
    assert buckets["10-100ms"] == {"bucket": "10-100ms", "count": 1, "served": 1, "refused": 0}
    # The one row in this bucket waited 100 ms and then failed *on a machine* — an engine fault, not a
    # refusal — so it is counted and belongs to neither share. That is the asymmetry the two columns
    # exist for: a bucket's `count` sizes a depth bound, and its split says whether the wait paid off.
    assert buckets["100ms-1s"] == {"bucket": "100ms-1s", "count": 1, "served": 0, "refused": 0}
    assert buckets["1-10s"]["count"] == 3 and buckets["1-10s"]["served"] == 2
    assert buckets["1-10s"]["refused"] == 1
    assert buckets["10-60s"] == {"bucket": "10-60s", "count": 1, "served": 0, "refused": 1}
    assert buckets[">=10min"] == {"bucket": ">=10min", "count": 1, "served": 0, "refused": 1}
    assert buckets["<10ms"]["count"] == 0
    # The split is exhaustive: every waiting row is counted once, and is served or refused.
    assert sum(b["count"] for b in buckets.values()) == wait["all"]["rows"]
    assert sum(b["served"] for b in buckets.values()) == wait["served"]["rows"]
    assert sum(b["refused"] for b in buckets.values()) == wait["refused"]["rows"]


def test_digest_separates_a_gate_that_ran_from_a_load_that_was_paid():
    """`warm_gate_ms` 0 means "asked, already resident", so the quantiles have to be over the pays.

    Two of three gated rows here found their model loaded. Averaged across them the load window is a
    couple of seconds; the one swap in the window cost 6.5 s, and that number is what #411 calibrates
    against and what #381 needs before it can ship a lease ceiling.
    """
    load = _digest()["load_windows"]

    assert load["gated"]["rows"] == 3          # served rows that recorded a gate at all
    assert load["loads"]["rows"] == 1          # of those, the ones that paid
    assert load["loads"]["p50_ms"] == 6_500
    assert load["loads"]["max_ms"] == 6_500
    assert load["gated"]["avg_ms"] == round(6_500 / 3, 1)
    # A 30 s pre-warm load is the biggest load in the dataset and must not appear here: #334's row is
    # the router loading a model for a request nobody made.
    buckets = {b["bucket"]: b for b in load["buckets"]}
    assert buckets["5-15s"]["count"] == 1
    assert buckets["15-60s"]["count"] == 0
    assert buckets[">=60s"]["count"] == 0
    assert sum(b["count"] for b in buckets.values()) == load["loads"]["rows"]
    # No served/refused split on a population that is served by construction.
    assert "served" not in buckets["5-15s"]


# --------------------------------------------------------------------------- what the quantiles cost
def test_the_digest_quantiles_are_exact_because_they_sort_and_nothing_indexes_them():
    """#415: the digest's percentile reads sort the window, and this is the tripwire on the wording
    that used to claim otherwise.

    `_distribution` reaches a percentile by `ORDER BY <column> LIMIT 1 OFFSET n*q` because SQLite has no
    percentile function. Its docstring used to say the worst case is "a handful of index scans"; that was
    measured against the live ledger and is false — `requestlog`'s only three indexes are on `ts`
    (`(ts)`, `(key_id, ts)`, `(server_id, ts)`) and no millisecond column is indexed, so the planner
    satisfies `ORDER BY queue_wait_ms` with a sort and returns one row from it. That is the mechanism
    behind #415's 242 ms for a single percentile read and the digest's 8.95 s over a 30-day window,
    against `count(*)` on the same table in 3 ms.

    Both halves are asserted as *shape*, not duration: which columns are indexed, and what SQLite's own
    query plan says it must do to order the result. A duration here would be a benchmark on shared
    hardware and would fail for the wrong reason. If #603 rules for indexes on these columns, or for
    estimating from `_histogram` instead, the plan assertion is what forces the docstring, this digest's
    wording and #411's calibration input to move in the same commit as the ruling.
    """
    engine = get_engine()

    async def _go() -> tuple[list[str], list[str]]:
        async with engine.connect() as conn:
            def _sync(sync_conn) -> tuple[list[str], list[str]]:
                indexed = sorted(
                    column for row in sync_conn.exec_driver_sql("PRAGMA index_list('requestlog')")
                    for idx in sync_conn.exec_driver_sql(f"PRAGMA index_info('{row[1]}')")
                    for column in [idx[2]]
                )
                plan = [
                    row[3] for row in sync_conn.exec_driver_sql(
                        "EXPLAIN QUERY PLAN SELECT queue_wait_ms FROM requestlog "
                        "WHERE queue_wait_ms IS NOT NULL ORDER BY queue_wait_ms LIMIT 1 OFFSET 3"
                    )
                ]
                return indexed, plan

            return await conn.run_sync(_sync)

    indexed, plan = asyncio.run(_go())

    # Every index on the ledger's busiest table is a `ts` index. Nothing on `queue_wait_ms`,
    # `warm_gate_ms` or `latency_ms` — which is why the sort below is not an accident of this dataset.
    assert {"ts"} <= set(indexed)
    for column in ("queue_wait_ms", "warm_gate_ms", "latency_ms"):
        assert column not in indexed, f"#{column} gained an index: #603 was answered, update the wording"

    # SQLite says so itself: the window is sorted to reach one row.
    assert any("TEMP B-TREE FOR ORDER BY" in step for step in plan), plan
    assert any("SCAN requestlog" in step for step in plan), plan


# --------------------------------------------------------------------------- the shadows
def test_digest_reports_what_a_shadow_actually_judged():
    """`evaluated` is the line that turns a zero verdict into a measurement (#66)."""
    verdicts = _digest()["verdicts"]

    assert verdicts["flip"]["evaluated"] == 2
    assert verdicts["flip"]["verdicts"] == {
        "displaced": 1, "cooldown": 0, "load": 0, "no_alt": 1, "chain": 0}
    assert "unrecognised" not in verdicts["flip"]

    assert verdicts["evict"]["evaluated"] == 1
    assert verdicts["evict"]["verdicts"]["evict"] == 1

    # #381's lease: two rows carried a verdict, one on each side of the trade the ceiling has to be
    # priced from. The other four verdicts are printed as zeroes rather than omitted, because a reader
    # deciding whether a fleet ping-pongs wants the absence stated.
    lease = verdicts["lease"]
    assert lease["evaluated"] == 2
    assert lease["verdicts"] == {
        "burst": 0, "rotation": 1, "released": 0, "granted": 1, "cooldown": 0, "unknown": 0}

    backlog = verdicts["backlog"]
    assert backlog["evaluated"] == 2
    assert backlog["verdicts"]["same"] == 1
    assert backlog["verdicts"]["idle_fill"] == 1

    # #397's cross-tab: the two questions an `idle_fill` row answers, separated — a machine that *could*
    # have started the model it passed over, and one whose answer was never recorded at all.
    assert backlog["startability"] == {
        "same": {"not recorded": 1}, "idle_fill": {"loadable": 1}}
    # And #315's acceptance bar in one line: the passed-over row's wait beside the preferred waiter's.
    idle = backlog["idle_fill"]
    assert idle["rows"] == 1
    assert idle["avg_wait_ms"] == 8_000.0
    assert idle["avg_alt_wait_ms"] == 6_500.0
    assert idle["max_alt_count"] == 4 and idle["avg_alt_count"] == 4.0


def test_digest_prices_waiting_on_a_warm_box_against_paying_the_start():
    """#475: SPEC-Q2's blind spot gets a line a deployment with no shell can read out of a chat window.

    Three rows in this dataset passed a warm machine over: one where waiting cost more than the start
    did (measured drain, so a real projection), one where waiting would have been cheaper (the wait is
    #362's one-second floor, because nobody was queued ahead), and one where the engine then answered 5xx
    and there was no chain to price at all. The verdict counts are the number the ruling asked for; the
    split underneath is what stops it being read as a price — a `wait-cheaper` share taken mostly over
    floors is a share of comparisons against the shortest wait the estimate may claim.

    The means are each taken over the rows that carry that side, which is the point of the third row: an
    unpriced trade must not pull the rebuild mean toward zero, because "no price" and "a cheap start" are
    different facts (#66).
    """
    warm = _digest()["verdicts"]["warm_wait"]

    assert warm["evaluated"] == 3
    assert warm["verdicts"] == {"start-cheaper": 1, "wait-cheaper": 1, "unpriced": 1}
    assert warm["drain_measured"] == 1 and warm["drain_floor"] == 2
    assert warm["mean_wait_ms"] == 1_333
    assert warm["mean_wait_ms_measured_drain"] == 2_000, \
        "the projection on its own: averaging it with two floors would hide which figures were measured"
    assert warm["mean_cost_ms"] == 3_750, "over the two rows that carried a price, not over all three"

    text = _text()
    verdict_line = next(line for line in text.splitlines()
                        if "start now or wait (#475)" in line and "judged" in line)
    assert "judged 3 rows: start-cheaper 1, wait-cheaper 1, unpriced 1" in verdict_line
    figures = next(line for line in text.splitlines() if "waits read" in line)
    assert "1 projected at 2.0s" in figures and "2 at the 1 s floor" in figures
    assert "rebuild price 3.8s" in figures

    # And the absence, printed rather than counted as agreement: a switch off and a fleet that never
    # offered the trade leave the same line here and different ones everywhere else.
    blank = copy.deepcopy(_digest())
    blank["verdicts"]["warm_wait"] = {
        "evaluated": 0, "verdicts": dict.fromkeys(
            blank["verdicts"]["warm_wait"]["verdicts"], 0),
        "drain_measured": 0, "drain_floor": 0, "mean_wait_ms": None,
        "mean_wait_ms_measured_drain": None, "mean_cost_ms": None,
    }
    rendered = digest_text(blank, period="in the last 24 hours", switches={})
    blank_line = next(line for line in rendered.splitlines() if "start now or wait (#475)" in line)
    assert "not measured" in blank_line, "a window that judged nothing must not read as a clean bill"
    assert "waits read" not in rendered


def test_digest_prices_the_conversations_a_lease_would_hold():
    """#381's lease ceiling and #355's chain-yield trigger are both chosen from these figures."""
    conv = _digest()["verdicts"]["conversation"]

    assert conv["rows"] == 3                      # turns carrying an identity
    assert conv["conversations"] == 2             # over two conversations
    assert conv["chained_rows"] == 2              # and only two of them were a later turn
    assert conv["max_turn"] == 4
    assert conv["shadow_evaluated"] == 2          # asked, and answered true or false
    assert conv["shadow_eligible"] == 1
    assert conv["saved_ms"] == 1_234
    assert conv["avg_hold_ms"] == 60_000.0 and conv["max_hold_ms"] == 60_000
    assert conv["interrupts"] == 1


def test_digest_reports_the_registry_separately_from_the_window_it_sits_in():
    """#442: the registry's own state is a process figure, and it has to be legible as one.

    The block exists because the ledger cannot distinguish the two ways an identity disappears — an
    expiry (the right thing to forget, its engine cache went with it) and a ceiling eviction while the
    caller was still mid-chain (churn the fleet pays for). Both read as turn 1 with a deep known
    prefix. So the guard is not just that the numbers appear, but that the two endings are *different
    sentences*: an operator pasting this into a chat has to be able to tell a fleet problem from a
    caller that keeps rewriting its history, with nobody reading the code beside them.
    """
    registry = {"convs": 1204, "nodes": 90_112, "max_convs": 2048, "max_nodes": 131_072,
                "lookups": 61_002, "convs_expired": 412, "convs_capped": 0,
                "nodes_expired": 8_312, "nodes_capped": 0,
                "convs_held": 0, "convs_held_over_cap": 0, "recalls": 0, "convs_recalled": 0,
                "hold_wired": 1}
    kept = digest_text(_digest(), period="in the last 24 hours", switches={}, registry=registry)

    lines = [line for line in kept.splitlines()
             if "identity registry" in line or line.strip().endswith("at the cap")]
    assert len(lines) == 3, lines  # occupancy, conversations, nodes
    assert "1,204 of 2,048 conversations" in kept and "90,112 of 131,072 nodes" in kept
    assert "61,002 lookups" in kept
    assert "412 expired, 0 at the cap" in kept and "8,312 expired, 0 at the cap" in kept
    assert "nothing was taken at the cap" in kept
    assert "warm chains the ceiling took" not in kept

    # The other ending: the ceiling did take warm chains, and that is the fleet's fault, not the
    # caller's. The eviction count alone would not say which of the two the operator is looking at.
    capped = digest_text(_digest(), period="in the last 24 hours", switches={},
                         registry={**registry, "convs_capped": 17, "nodes_capped": 240})
    assert "17 at the cap" in capped and "240 at the cap" in capped
    assert "warm chains the ceiling took" in capped
    assert "nothing was taken at the cap" not in capped

    # A registry that has never been asked is not a registry that kept everything (#66): telemetry
    # off, or only keyless traffic, leaves the same zeros for a reason that is not a verdict.
    quiet = digest_text(_digest(), period="in the last 24 hours", switches={},
                        registry={**registry, "lookups": 0, "convs": 0, "nodes": 0,
                                  "convs_expired": 0, "convs_capped": 0,
                                  "nodes_expired": 0, "nodes_capped": 0})
    assert "not measured: this router process has never been asked" in quiet
    assert "at the cap" not in quiet

    # And a caller that supplies no registry at all prints no block: the section is the live router's
    # to add, and a caller without process state must not fabricate one from an empty dict.
    assert "identity registry" not in digest_text(_digest(), period="in the last 24 hours",
                                                  switches={})


def test_digest_prints_what_the_ceilings_are_not_allowed_to_forget():
    """#629: sparing a claimed conversation, and resuming a taken one, are both invisible in the ledger.

    The eviction counters above say how often an identity disappeared. They cannot say that a ceiling
    refused to take a conversation a residency claim is defending — which is the fleet paying less
    re-prefill and reading as nothing happening at all — nor how many chains came back at their own turn
    rather than restarting at turn 1, which is the fleet paying less and also reading as nothing. Both
    are therefore printed beside the counters, and a ceiling that was never asked who to spare prints
    that rather than a zero (#66).
    """
    registry = {"convs": 1204, "nodes": 90_112, "max_convs": 2048, "max_nodes": 131_072,
                "lookups": 61_002, "convs_expired": 412, "convs_capped": 17,
                "nodes_expired": 8_312, "nodes_capped": 0,
                "convs_held": 31, "convs_held_over_cap": 3, "recalls": 26, "convs_recalled": 9,
                "hold_wired": 1}
    kept = digest_text(_digest(), period="in the last 24 hours", switches={}, registry=registry)
    assert "residency spares" in kept
    assert "31 conversations the ceilings cannot take, 3 past the ceiling" in kept
    assert "9 chains resumed after a ceiling eviction (26 still recallable)" in kept

    # Nothing claimed and nothing recalled: no line, because a router with residency off has neither,
    # and printing "0 conversations the ceilings cannot take" would read as a verdict about the fleet.
    quiet = digest_text(_digest(), period="in the last 24 hours", switches={},
                        registry={**registry, "convs_held": 0, "convs_held_over_cap": 0,
                                  "recalls": 0, "convs_recalled": 0})
    assert "residency spares" not in quiet

    # Wired-but-idle is still a reading; unwired is a different one.
    unwired = digest_text(_digest(), period="in the last 24 hours", switches={},
                          registry={**registry, "convs_held": 0, "convs_held_over_cap": 0,
                                    "recalls": 4, "convs_recalled": 0, "hold_wired": 0})
    assert "not wired conversations the ceilings cannot take" in unwired


def test_digest_txt_reports_the_live_registry_not_a_synthetic_one():
    """The route, not just the renderer: forgetting to pass the snapshot loses #442's whole finding.

    A unit test on `digest_text` cannot catch `_read_digest` declining to supply `registry`, because
    the renderer's own contract is to print nothing when it is absent. This is the wiring test.
    """
    seed()
    with TestClient(app) as c:
        _login(c, ADMIN_USER, ADMIN_PASS)
        raw = c.get("/digest.txt?window=24")
        assert raw.status_code == 200
        assert "identity registry" in raw.text
        # Zero lookups is the honest line for a test instance that served no keyed chat here, and it
        # is still the registry block rather than its absence.
        assert "this router process has never been asked" in raw.text or "at the cap" in raw.text


def test_the_lease_block_shows_both_sides_of_the_trade_a_ceiling_would_make():
    """The verdict counts cannot answer the question #381 Phase 1 exists to answer.

    `rotation 1` says a machine was asked straight back to what its last swap dropped; it does not say
    *how long ago that swap was*, and the interval is the only population a ceiling can be chosen from —
    a ceiling below it breaks nothing, a ceiling above it holds machines the fleet does not want held.
    So the digest gets exact quantiles of that interval, and the two sums the ceiling has to be worth:
    what a hold costs the caller it delays, and what it saves the cohort it protects. Both sides are
    printed because a rule that holds every machine forever is as expensive as one that never holds, and
    the ledger cannot tell those fleets apart from its held count alone.
    """
    lease = _digest()["verdicts"]["lease"]

    # One `rotation` row, 22 s between the swap that dropped the wanted model and the swap asked for now.
    age = lease["rotation_age"]
    assert age["rows"] == 1 and age["max_ms"] == 22_000
    assert age["p50_ms"] == 22_000 and age["p90_ms"] == 22_000

    # The one held row: a caller with 2 s of quiet period still to run, in front of one waiter who had
    # already waited 8 s on this machine for the model the answer declined.
    assert lease["held_rows"] == 1
    assert lease["hold_left"]["rows"] == 1 and lease["hold_left"]["max_ms"] == 2_000
    assert lease["wait_spent"]["rows"] == 1 and lease["wait_spent"]["max_ms"] == 8_000
    assert lease["held_wait_ms"] == 8_000 and lease["held_waiters"] == 1
    assert lease["max_hold_left_ms"] == 2_000

    # And the hand-over side: the `granted` row spent 4 s of waiting belonging to the model it pushed
    # out, across two callers — read against the hold's 8 s, this is a window where holding cost more
    # than handing over did.
    assert lease["granted_rows"] == 1
    assert lease["granted_wait_ms"] == 4_000 and lease["granted_waiters"] == 2
    # The max is over every judged row, not per side, which is what makes it a fleet figure.
    assert lease["max_waiters"] == 2

    # A window with no `rotation` row must say the fleet did not ping-pong, and not print an empty
    # distribution — a reader of a container they cannot log into reads absence as a finding (#66).
    blank = copy.deepcopy(_digest())
    blank["verdicts"]["lease"]["rotation_age"] = {"rows": 0, "avg_ms": None, "max_ms": None,
                                                  "p50_ms": None, "p90_ms": None, "p99_ms": None}
    text = digest_text(blank, period="in the last 24 hours", switches={})
    assert "no machine was asked straight back to what its last swap dropped" in text


def test_a_window_with_no_traffic_reports_nothing_measured_not_zero():
    """An empty ledger and a quiet fleet are different sentences, and #397's acting commit is chosen
    from the difference between `judged 0` and `not measured`."""
    future = datetime.now(UTC) + timedelta(days=2)
    digest = _run(lambda s: analytics.routing_digest(s, since=future, until=None, user_id=None))

    totals = digest["totals"]
    assert totals["requests"] == 0 and totals["served"] == 0
    assert totals["first_ts"] is None and totals["last_ts"] is None
    for name in ("flip", "evict", "backlog", "lease", "warm_wait"):
        assert digest["verdicts"][name]["evaluated"] == 0
    assert digest["verdicts"]["conversation"]["rows"] == 0
    assert digest["queue_wait"]["all"]["rows"] == 0
    assert digest["queue_wait"]["all"]["p50_ms"] is None
    assert digest["load_windows"]["gated"]["rows"] == 0
    assert digest["per_server"] == [] and digest["per_model"] == []
    assert digest["refusals"] == [] and digest["engine_errors"] == []


def test_digest_groups_by_machine_and_by_name():
    """A fleet average hides the one machine doing all the swapping; a per-server table cannot see a
    refusal at all, since a refusal chose no server (#133)."""
    digest = _digest()

    by_server = {r["server_name"]: r for r in digest["per_server"]}
    assert set(by_server) == {SERVER_A, SERVER_B}

    a = by_server[SERVER_A]
    assert a["requests"] == 3 and a["served"] == 3 and a["faults"] == 0 and a["abandoned"] == 0
    assert a["swaps"] == 1 and a["swap_ms"] == 6_500 and a["max_swap_ms"] == 6_500
    assert a["avg_wait_ms"] == 6_500.0 and a["max_wait_ms"] == 8_000
    assert a["backlog_idle_fill"] == 1 and a["backlog_cross_server"] == 0
    assert a["pin_displaced"] == 1 and a["evict_worth_it"] == 1
    # #381: both of this machine's lease rows are on it, so the held and rotation counts and the worst
    # ping-pong interval are read per machine rather than off the fleet's average — a fleet where one
    # box thrashes between two models every turn looks mild in an aggregate and terrible here.
    assert a["lease_held"] == 1 and a["lease_rotation"] == 1
    assert a["max_rotation_age_ms"] == 22_000

    b = by_server[SERVER_B]
    assert b["requests"] == 3 and b["served"] == 1 and b["faults"] == 1
    # The gap row sits on B and is not a fault beside B's real 5xx (#234).
    assert b["swaps"] == 0 and b["max_swap_ms"] is None
    # B never had a hand-over decided on it, so both counts are zero and the interval is absent — a
    # machine that has not rotated, not a machine whose rotation went unmeasured (#66).
    assert b["lease_held"] == 0 and b["lease_rotation"] == 0
    assert b["max_rotation_age_ms"] is None

    by_model = {r["model"]: r for r in digest["per_model"]}
    # Nine of the ten rows asked this one name — the starved row asked the other — so a table grouped by
    # name still has to add up to the same total the window reported.
    assert by_model[MODEL]["requests"] == 9 and by_model[MODEL]["served"] == 4
    assert by_model[MODEL]["refusals"] == 3 and by_model[MODEL]["swaps"] == 1
    # The starved name has a row only in this table: it chose no server, so no machine can own it.
    starved = by_model[STARVED]
    assert (starved["requests"], starved["served"], starved["refusals"]) == (1, 0, 1)
    assert starved["avg_wait_ms"] is None and starved["max_wait_ms"] is None


def test_digest_scope_is_the_listings_scope():
    """A non-admin sees their own traffic plus traffic on servers they own, and no one else's."""
    info = seed()
    mine = _run(lambda s: analytics.routing_digest(
        s, since=info["since"], until=None, user_id=info["owner_id"]))

    # A's owner: everything they submitted (6 rows) plus the stranger's request that ran on A. B's rows
    # are not theirs.
    assert mine["totals"]["requests"] == 7
    assert mine["totals"]["served"] == 3
    assert mine["totals"]["refusals"] == 4
    assert {r["server_name"] for r in mine["per_server"]} == {SERVER_A}

    # Someone who owns nothing and submitted nothing reads an empty digest, not the fleet.
    theirs = _run(lambda s: analytics.routing_digest(
        s, since=info["since"], until=None, user_id=info["outsider_id"]))
    assert theirs["totals"]["requests"] == 0
    assert theirs["per_server"] == []


# --------------------------------------------------------------------------- the plain text
def _text() -> str:
    return digest_text(_digest(), period="in the last 24 hours",
                       switches={"shared backlog #315": True, "pin displacement #352": False,
                                 "eviction #344": True})


def test_digest_text_survives_a_terminal_a_phone_and_a_ticket():
    text = _text()

    # The block has to say which window it describes: a thing pasted into a chat three hours later is
    # worth nothing if the reader cannot tell what it counted.
    assert "ROUTING DIGEST - in the last 24 hours" in text
    # ASCII only, and no tab either: this block is copied through chat clients, ticket comments and
    # terminals, and the whole point of text over a dashboard is that nothing has to render it.
    assert all(ord(char) < 128 for char in text)
    assert "\t" not in text
    # Durations in the unit that reads without arithmetic: a 6.5 s swap, and a wait at the 10-minute
    # ceiling, both said the way a person would say them.
    assert "6.5s" in text
    assert "10.0m" in text
    # And the block says what it is not: counts, with no request content in them.
    assert "No prompt or completion text is stored" in text


def test_digest_text_distinguishes_a_quiet_fleet_from_a_switch_off():
    info = seed()
    assert info["model"] in _text() and SERVER_A in _text()

    # A window with no traffic says so, and says that everything below the line is therefore unknown
    # rather than clean.
    empty = _run(lambda s: analytics.routing_digest(
        s, since=datetime.now(UTC) + timedelta(days=2), until=None, user_id=None))
    quiet = digest_text(empty, period="in the last hour", switches={"eviction #344": False})
    assert "No requests in this window" in quiet
    assert "not 'nothing happened'" in quiet

    # A shadow that judged nothing but had traffic gets the other sentence, and the switch states are
    # printed beside it so "0" cannot be read as a verdict.
    blank = copy.deepcopy(_digest())
    blank["verdicts"]["evict"] = {"evaluated": 0, "verdicts": dict.fromkeys(blank["verdicts"]["evict"]["verdicts"], 0)}
    rendered = digest_text(blank, period="in the last 24 hours",
                           switches={"shared backlog #315": True, "pin displacement #352": False,
                                     "eviction #344": False})
    assert "not measured (switch off, or nothing in the window matched)" in rendered
    # The two shadows that did judge report their evidence, so the blank one cannot be read as "the
    # fleet is clean" by a reader who only skimmed the section.
    assert "judged 2 rows" in rendered
    # Every switch is printed, including the ones that are on: which shadows this router is running with
    # is part of the measurement, not a footnote.
    assert "pin displacement #352 off" in rendered and "shared backlog #315 on" in rendered
    assert "eviction #344 off" in rendered


# --------------------------------------------------------------------------- one request
def test_owner_sees_a_strangers_row_on_their_machine_without_the_identity():
    """The detail page masks exactly the way the listing does, because it builds its row with it (#206)."""
    info = seed()
    row_id = info["cold_a_stranger_id"]

    admin_view = _run(lambda s: analytics.request_detail(s, log_id=row_id, user_id=None))
    assert admin_view["masked"] is False
    assert admin_view["key_name"] == STRANGER_KEY_NAME

    mine = _run(lambda s: analytics.request_detail(s, log_id=row_id, user_id=info["owner_id"]))
    assert mine["masked"] is True
    assert mine["key_name"] == analytics.OTHER_KEY
    assert mine["username"] == analytics.OTHER_USER
    # The load is theirs: the timings, the tokens, and the verdict written about their machine stay.
    assert mine["warm_gate_ms"] == 6_500
    assert mine["prompt_tokens"] == 50
    assert mine["shadow_evict_verdict"] == "evict"
    # #381: the lease columns survive masking for the same reason #344's do — every one describes the
    # machine the request landed on, and that machine's owner is allowed to know what their own engine
    # was being kept on. What the stranger's key and name were is not in the same category.
    assert mine["shadow_lease_verdict"] == "granted"
    assert mine["shadow_lease_owner"] == LEASE_RESIDENT
    assert mine["shadow_lease_age_ms"] == 45_000
    assert mine["server_name"] == SERVER_A


def test_detail_page_refuses_a_row_that_is_not_yours_or_not_there():
    """One sentence for "no such row" and "not yours", mirroring REST's 404 (`tokens_revoke`)."""
    info = seed()
    hidden = _run(lambda s: analytics.request_detail(
        s, log_id=info["served_b_stranger_id"], user_id=info["owner_id"]))
    assert hidden is None
    assert _run(lambda s: analytics.request_detail(s, log_id=9_999_999, user_id=None)) is None


def test_detail_row_carries_the_conversation_and_shadow_columns_the_listing_added():
    info = seed()
    row_id = info["served_a_displaced_id"]

    view = _run(lambda s: analytics.request_detail(s, log_id=row_id, user_id=None))
    listed = next(
        row for row in _run(lambda s: analytics.recent_requests(
            s, since=info["since"], limit=100, user_id=None)) if row["id"] == row_id)
    assert view["backlog_verdict"] == "idle_fill"
    assert view["backlog_alt_startable"] == "loadable"
    assert view["conversation_id"] == CONV_A and view["conv_turn_no"] == 4
    assert view["shadow_interrupt_id"] == CONV_B
    # #439: the acting half rides the same dict for the same reason `_request_row` exists at all — a
    # detail page with its own row builder would be a second masking rule, and this is the assertion
    # that stops the two surfaces drifting apart again. Every row in this dataset was written by a
    # router with neither enforcement switch on, so all three read NULL: "never asked", which the
    # detail page must say out loud rather than render as a zero.
    for key in ("residency_wait_ms", "residency_saved_ms", "residency_declined_by"):
        assert key in view, key
        assert view[key] is None, key
    # The same row through the two surfaces is the same dict, which is the point of extracting
    # `_request_row`: a detail page with its own row builder would be a second masking rule.
    for key, value in view.items():
        if key in listed:
            assert listed[key] == value, key


def test_the_listing_publishes_the_trade_and_not_the_machine_the_router_declined_to_use():
    """#475's row-level surface, and the one field that deliberately does not ride with it.

    The four figures — verdict, projected wait, rebuild price, and which kind of figure that wait is —
    are facts about the router's own decision, the same kind `backlog_verdict` and
    `backlog_alt_startable` are, so they cross the masking line. The fifth column is not that kind of
    fact: `warm_wait_spared_server_id` names a machine the router chose **not** to use, a counterfactual
    box, and a second machine's identity is #206's ruling to decide about. So the listing says what the
    order cost and stays silent about which box it declined, and the count of machines left warm and
    idle stays a ledger number that only the guard can read.

    Both surfaces are checked because they share `_request_row`: a listing that dropped the spared id
    while the detail page leaked it would be the same bug #439's shared-builder test exists to catch.
    """
    info = seed()
    traded = _run(lambda s: analytics.recent_requests(
        s, since=info["since"], limit=100, user_id=None))
    row = next(r for r in traded if r["id"] == info["served_a_owner_id"])
    assert row["warm_wait_verdict"] == "start-cheaper"
    assert row["warm_wait_ms"] == 2_000 and row["warm_wait_cost_ms"] == 6_000
    assert row["warm_wait_drain_measured"] is True
    assert "warm_wait_spared_server_id" not in row, \
        "the listing publishes the decision, not the counterfactual machine"

    view = _run(lambda s: analytics.request_detail(
        s, log_id=info["served_a_owner_id"], user_id=None))
    assert view["warm_wait_verdict"] == "start-cheaper"
    assert "warm_wait_spared_server_id" not in view

    # A row where no trade happened reads NULL on all four, rather than as a zero wait and a won order
    # (#66): "the shape never occurred here" and "waiting was cheaper" must not be the same sentence.
    quiet = next(r for r in traded if r["id"] == info["cold_a_stranger_id"])
    assert quiet["warm_wait_verdict"] is None and quiet["warm_wait_ms"] is None
    assert quiet["warm_wait_cost_ms"] is None and quiet["warm_wait_drain_measured"] is None


# --------------------------------------------------------------------------- the surfaces
def test_digest_page_and_text_are_one_block_and_admin_only():
    seed()
    with TestClient(app) as c:
        _login(c, ADMIN_USER, ADMIN_PASS)
        page = c.get("/digest")
        assert page.status_code == 200
        assert 'id="digest-text"' in page.text
        assert "ROUTING DIGEST" in page.text
        assert SERVER_A in page.text and MODEL in page.text

        # The block a viewer reads, the block the copy button copies, and the block a script fetches are
        # one string. If they were two, a maintainer quoting the page and an agent quoting the URL would
        # be arguing about two measurements.
        pre = page.text.split('id="digest-text">', 1)[1].split("</pre>", 1)[0]
        raw = c.get("/digest.txt?window=24")
        assert raw.status_code == 200
        assert raw.headers["content-type"].startswith("text/plain")
        assert html.unescape(pre).strip() == raw.text.strip()

        # The nav offers the page to an administrator, and the plain-text route keeps its window.
        assert 'href="/digest"' in page.text
        assert "/digest.txt?" in page.text


def test_digest_page_is_closed_to_a_normal_user_and_a_visitor():
    seed()
    with TestClient(app) as c:
        _login(c, viewers()["normal"], "passw0rd123")
        for path in ("/digest", "/digest.txt"):
            denied = c.get(path, follow_redirects=False)
            assert denied.status_code == 303
            assert denied.headers["location"] == "/"
        # And the nav does not pretend otherwise.
        assert 'href="/digest"' not in c.get("/").text

    with TestClient(app) as anon:
        anonymous = anon.get("/digest", follow_redirects=False)
        assert anonymous.status_code == 303
        assert anonymous.headers["location"] == "/login"


def test_request_detail_is_linked_from_the_log_and_shows_the_verdicts():
    info = seed()
    row_id = info["served_a_displaced_id"]
    with TestClient(app) as c:
        _login(c, ADMIN_USER, ADMIN_PASS)
        listing = c.get("/requests?window=1")
        assert listing.status_code == 200
        assert f'href="/requests/{row_id}"' in listing.text

        detail = c.get(f"/requests/{row_id}")
        assert detail.status_code == 200
        assert f"Request #{row_id}" in detail.text
        # The counterfactuals, which the listing showed as one verdict cell and a title attribute.
        assert "idle_fill" in detail.text
        assert "loadable" in detail.text
        assert "Could it start there?" in detail.text
        # #381: the lease block, on the one row in this dataset whose verdict is `rotation`. The four
        # figures the digest prints as a window's distribution are printed here for one request, because
        # the question a reader brings to a single strange row is "which model was this machine being
        # kept on, and what did that cost me".
        assert "Rotation-lease shadow" in detail.text
        assert "rotation" in detail.text
        assert LEASE_RESIDENT in detail.text
        # #439: and the acting half states its own absence. Every row in this dataset was written by a
        # router with neither enforcement switch on, so the page says the rule was never asked rather
        # than showing a zero — the same discipline that makes the shadow block above say "did not
        # weigh this dispatch" instead of printing 0 ms (#66).
        assert "Residency enforcement was never asked about this dispatch" in detail.text

    # A row a normal user has no claim on answers the same sentence as a row that does not exist.
    with TestClient(app) as c:
        _login(c, viewers()["nobody"], "passw0rd123")
        denied = c.get(f"/requests/{row_id}", follow_redirects=False)
        assert denied.status_code == 303
        assert denied.headers["location"] == "/requests"
