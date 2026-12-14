"""Speed analytics (#86): tokens/sec at three granularities, exposed to agents.

`speed_report` groups served requests by model, by server, and by (server, model_resolved), and
computes prefill / decode / output tokens-per-second — each gated on a minimum sample count so a
lone request never ranks a model. The same numbers ride on the model catalog (and therefore the MCP
`list_models` tool) and on `GET /admin/api/v1/analytics/speed`. This suite checks the arithmetic,
the sample gate, the per-(server,model) breakdown, and both API surfaces.

The second gate is on the *content* of a sample (#216): a reply that generated almost nothing —
the shape a probe or a load-test request answers with — measures scheduling rather than generation,
so it is excluded from the decode and output rates and from their sample counts. That is what lets
a surface distinguish "not enough traffic yet" from "traffic that never generated anything".

The third rule is about the numerator of prefill (#486): a prompt the engine served mostly from its
own prefix cache contained few tokens to compute, so the rate counts only the uncached part and says
so when an engine reports no cached count at all.

The fourth is about its denominator (#436): only a streaming request has a first token for the router
to time, and a non-streamed ledger row carries `ttft_ms` equal to its `latency_ms`. The rate therefore
averages two different windows, and `prefill_streamed_samples` is the count that makes the mixture
visible. Which samples may enter the rate is still open; counting them is not.
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta

from fastapi.testclient import TestClient
from sqlmodel import SQLModel

from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import (
    ConnectMode,
    ModelStatus,
    RequestLog,
    Server,
    ServerModel,
    ShareScope,
    User,
    utcnow,
)
from buncha_ai.monitor import analytics
from buncha_ai.security import hash_password

DEAD_ENGINE = "http://127.0.0.1:59995"


async def _ensure_tables() -> None:
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)


def _login(client: TestClient, username: str, password: str) -> None:
    client.get("/login")
    csrf = client.cookies.get("lr_csrf")
    r = client.post(
        "/login", data={"username": username, "password": password, "csrf_token": csrf},
        follow_redirects=False,
    )
    assert r.status_code == 303


async def _seed() -> dict:
    """An admin-owned server with two models and a controlled set of request logs.

    "fast" has three served streamed requests (identical primitives) → clean rates; "single" has one
    served request → every rate is gated away; a 500 on "fast" is not served and must not count.
    """
    await _ensure_tables()
    suffix = uuid.uuid4().hex[:8]
    admin_name, admin_pass = f"speed-admin-{suffix}", "speedpass123"
    fast = f"fast-{suffix}"
    single = f"single-{suffix}"
    factory = get_session_factory()
    async with factory() as s:
        admin = User(username=admin_name, password_hash=hash_password(admin_pass), is_admin=True, is_active=True)
        s.add(admin)
        await s.commit()
        await s.refresh(admin)
        srv = Server(owner_id=admin.id, name=f"speed-{suffix}", connect_mode=ConnectMode.direct,
                     engine_url=DEAD_ENGINE, share_scope=ShareScope.owner)
        s.add(srv)
        await s.commit()
        await s.refresh(srv)
        s.add_all([
            ServerModel(server_id=srv.id, model_id=fast, status=ModelStatus.ready),
            ServerModel(server_id=srv.id, model_id=single, status=ModelStatus.ready),
        ])

        def log(model, *, status=200, prompt=None, ttft=None, completion=None, latency=None):
            return RequestLog(
                user_id=admin.id, server_id=srv.id, model_requested=model, model_resolved=model,
                status=status, prompt_tokens=prompt, ttft_ms=ttft, completion_tokens=completion,
                latency_ms=latency, streamed=True,
            )

        # "fast": 3 served requests, each prompt 1000 / ttft 1000ms / completion 500 / latency 2000ms
        #   → prefill 1000 tok/s, decode 500 tok/s (window 1000ms), output 250 tok/s.
        for _ in range(3):
            s.add(log(fast, prompt=1000, ttft=1000, completion=500, latency=2000))
        # "single": exactly one served request → below the sample gate → all rates None.
        s.add(log(single, prompt=1000, ttft=1000, completion=500, latency=2000))
        # A failed request on "fast" is not served and must not enter any sample count.
        s.add(log(fast, status=500, prompt=1000, ttft=1000, completion=500, latency=2000))

        await s.commit()
        sid = srv.id

    return {"admin_name": admin_name, "admin_pass": admin_pass, "server_id": sid, "fast": fast, "single": single}


def test_speed_report_groups_and_gates():
    seed = asyncio.run(_seed())

    async def _go():
        await _ensure_tables()
        async with get_session_factory()() as s:
            # limit=None → every (server, model) group, not just the top-50-by-samples board
            # cut. This test seeds 1-3 sample groups; a full-suite run accumulates enough
            # other groups that a seeded low-rank row would otherwise fall off the cut —
            # the same silent-zero pitfall #86 flagged for the catalog.
            return await analytics.speed_report(
                s, since=utcnow() - timedelta(hours=24), user_id=None, min_samples=3,
                limit=None,
            )

    report = asyncio.run(_go())

    models = {m["model"]: m for m in report["models"]}
    fast = models[seed["fast"]]
    assert fast["samples"] == 3
    assert fast["prefill_tps"] == 1000.0
    assert fast["decode_tps"] == 500.0
    assert fast["output_tps"] == 250.0

    # "single" has one served request → below the gate → no rate, but the sample count is reported.
    single = models[seed["single"]]
    assert single["samples"] == 1
    assert single["prefill_tps"] is None and single["decode_tps"] is None and single["output_tps"] is None

    # Per-(server, model) breakdown exists for both models on the server.
    sm = {(e["server_id"], e["model"]): e for e in report["server_models"]}
    assert (seed["server_id"], seed["fast"]) in sm
    assert sm[(seed["server_id"], seed["fast"])]["decode_tps"] == 500.0

    # Per-server aggregates the served requests across both models (the 500 is excluded).
    server = next(e for e in report["servers"] if e["server_id"] == seed["server_id"])
    assert server["samples"] == 4  # 3 fast + 1 single, failed request excluded
    assert server["prefill_tps"] == 1000.0


def test_analytics_speed_endpoint():
    seed = asyncio.run(_seed())
    with TestClient(app) as c:
        _login(c, seed["admin_name"], seed["admin_pass"])
        r = c.get("/admin/api/v1/analytics/speed?window=24h")
        assert r.status_code == 200
        body = r.json()
        assert {"models", "servers", "server_models", "window_start", "min_samples"} <= set(body)
        fast = next((m for m in body["models"] if m["model"] == seed["fast"]), None)
        assert fast is not None and fast["decode_tps"] == 500.0 and fast["samples"] == 3


def test_model_catalog_surfaces_speed():
    seed = asyncio.run(_seed())
    with TestClient(app) as c:
        _login(c, seed["admin_name"], seed["admin_pass"])
        catalog = c.get("/admin/api/v1/model-catalog?window=24h").json()
        by_model = {row["model_id"]: row for row in catalog}

        fast = by_model[seed["fast"]]
        assert fast["prefill_tps"] == 1000.0
        assert fast["decode_tps"] == 500.0
        assert fast["output_tps"] == 250.0
        assert fast["samples"] == 3 and fast["decode_samples"] == 3
        assert fast["window"] == "24h"

        # A model with too few samples is present but has no rate (the gate holds on the catalog too).
        single = by_model[seed["single"]]
        assert single["samples"] == 1
        assert single["decode_tps"] is None


# --------------------------------------------------------------------------- content gate (#216)
async def _seed_generated(*, short: int, long_: int) -> dict:
    """A server with two models whose served requests differ only in how much they generated.

    Both groups clear the *request* gate of three, so only the content gate can explain a missing
    generation rate — the distinction #216 asks the surfaces to make. "probe" answers one token
    three times (the shape a load-test or warm-up probe sends); "mixed" answers two short replies
    and three real ones, which is what proves a short sample is excluded rather than poisoning the
    group's other samples.

    Long replies reuse the primitives above: 1,000 prompt tokens in 1 s TTFT → 1,000 prefill tok/s,
    500 completion tokens in the 1 s after it → 500 decode, 250 output. A short reply is a 1-token
    answer in a 10 ms decode window, which would read as 100 tok/s if it counted.
    """
    await _ensure_tables()
    suffix = uuid.uuid4().hex[:8]
    admin_name, admin_pass = f"gated-admin-{suffix}", "gatepass123"
    probe, mixed = f"probe-{suffix}", f"mixed-{suffix}"
    factory = get_session_factory()
    async with factory() as s:
        admin = User(username=admin_name, password_hash=hash_password(admin_pass),
                     is_admin=True, is_active=True)
        s.add(admin)
        await s.commit()
        await s.refresh(admin)
        srv = Server(owner_id=admin.id, name=f"gated-{suffix}", connect_mode=ConnectMode.direct,
                     engine_url=DEAD_ENGINE, share_scope=ShareScope.owner)
        s.add(srv)
        await s.commit()
        await s.refresh(srv)
        s.add_all([
            ServerModel(server_id=srv.id, model_id=probe, status=ModelStatus.ready),
            ServerModel(server_id=srv.id, model_id=mixed, status=ModelStatus.ready),
        ])

        def log(model, *, completion, latency):
            return RequestLog(
                user_id=admin.id, server_id=srv.id, model_requested=model, model_resolved=model,
                status=200, prompt_tokens=1000, ttft_ms=1000, completion_tokens=completion,
                latency_ms=latency, streamed=True,
            )

        for _ in range(short):
            s.add(log(probe, completion=1, latency=1010))
        for _ in range(short):
            s.add(log(mixed, completion=1, latency=1010))
        for _ in range(long_):
            s.add(log(mixed, completion=500, latency=2000))
        await s.commit()
        sid = srv.id
    return {"admin_name": admin_name, "admin_pass": admin_pass, "server_id": sid,
            "probe": probe, "mixed": mixed}


def _report(**over) -> dict:
    async def _go() -> dict:
        await _ensure_tables()
        async with get_session_factory()() as s:
            return await analytics.speed_report(
                s, since=utcnow() - timedelta(hours=24), user_id=None, min_samples=3,
                limit=None, **over,
            )

    return asyncio.run(_go())


def test_a_reply_that_generated_nothing_is_not_a_generation_sample():
    """#216: three probe-shaped 1-token answers clear the request gate and still measure nothing."""
    seed = asyncio.run(_seed_generated(short=3, long_=0))
    entry = {m["model"]: m for m in _report()["models"]}[seed["probe"]]

    # Served requests are counted — the model did answer three times — and prefill is real, because
    # a probe sends its whole prompt: excluding short replies from prefill would erase a valid rate.
    assert entry["samples"] == 3
    assert entry["prefill_tps"] == 1000.0
    # The generation rates have no samples at all, so they are not reported.
    assert entry["decode_tps"] is None and entry["output_tps"] is None
    assert entry["decode_samples"] == 0 and entry["output_samples"] == 0


def test_a_short_sample_is_excluded_without_distorting_the_group():
    """Mixed traffic: the short replies drop out, the measured ones still produce the rate."""
    seed = asyncio.run(_seed_generated(short=2, long_=3))
    entry = {m["model"]: m for m in _report()["models"]}[seed["mixed"]]

    assert entry["samples"] == 5                      # every served request counts
    assert entry["decode_samples"] == 3 and entry["output_samples"] == 3
    assert (entry["prefill_tps"], entry["decode_tps"], entry["output_tps"]) == (1000.0, 500.0, 250.0)


def test_the_text_floor_is_a_parameter_not_a_hardcoded_state():
    """Lowering the gate to 1 token brings the probe-only model's rates back, so the floor is a
    measurement choice the caller can inspect — and the report states it either way."""
    seed = asyncio.run(_seed_generated(short=3, long_=0))
    default = {m["model"]: m for m in _report()["models"]}[seed["probe"]]
    assert default["decode_tps"] is None

    relaxed = {m["model"]: m for m in _report(min_text_tokens=1)["models"]}[seed["probe"]]
    assert relaxed["decode_samples"] == 3 and relaxed["decode_tps"] == 100.0
    assert relaxed["output_tps"] == 1.0


def test_speed_endpoint_reports_and_accepts_both_gates():
    seed = asyncio.run(_seed_generated(short=3, long_=0))
    with TestClient(app) as c:
        _login(c, seed["admin_name"], seed["admin_pass"])
        body = c.get("/admin/api/v1/analytics/speed?window=24h").json()
        assert {"min_samples", "min_text_tokens"} <= set(body)
        assert body["min_samples"] == 3
        assert body["min_text_tokens"] == analytics.SPEED_MIN_TEXT_TOKENS
        probe = next(m for m in body["models"] if m["model"] == seed["probe"])
        assert probe["samples"] == 3 and probe["decode_tps"] is None
        assert probe["decode_samples"] == 0

        lowered = c.get("/admin/api/v1/analytics/speed?window=24h&min_text_tokens=1&"
                        "min_samples=3").json()
        again = next(m for m in lowered["models"] if m["model"] == seed["probe"])
        assert again["decode_tps"] == 100.0


# --------------------------------------------------------------------------- uncached prefill (#486)
async def _seed_cached() -> dict:
    """One server, five models whose traffic differs only in what the engine had to compute.

    Every request shares a first-token clock, so a prefill rate here is a pure statement about the
    numerator — which is the defect #486 found. Dividing the reported prompt by TTFT counted tokens
    the engine served from its own prefix cache, and on a fleet that repeats a long system prompt
    that prints a speed the hardware never had.

      * `mostly-cached` — 10,000 prompt tokens, 9,500 of them cached, 250 ms to first token: 500
        tokens computed in a quarter of a second → **2,000** tok/s, where the old formula said 40,000.
      * `no-hit` — the same prompt with `cached_tokens = 0`: nothing to subtract.
      * `silent` — `cached_tokens = NULL`, the shape an engine that reports no cached count leaves
        every row in (LM Studio, #437): the whole prompt is the best estimate available, and
        `prefill_cached_reported = 0` is what keeps that from being read as a comparable figure.
      * `full-cache` — the prompt entirely cached, so there was no prefill to measure at all: the
        first byte is a cache lookup, and the sample is skipped rather than averaging in a 0.
      * `over-reported` — `cached_tokens` above `prompt_tokens` from a broken engine count, clamped
        instead of producing a negative rate.
    """
    await _ensure_tables()
    suffix = uuid.uuid4().hex[:8]
    admin_name, admin_pass = f"cached-admin-{suffix}", "cachedpass123"
    names = {k: f"{k}-{suffix}" for k in
             ("mostly-cached", "no-hit", "silent", "full-cache", "over-reported")}
    factory = get_session_factory()
    async with factory() as s:
        admin = User(username=admin_name, password_hash=hash_password(admin_pass),
                     is_admin=True, is_active=True)
        s.add(admin)
        await s.commit()
        await s.refresh(admin)
        srv = Server(owner_id=admin.id, name=f"cached-{suffix}", connect_mode=ConnectMode.direct,
                     engine_url=DEAD_ENGINE, share_scope=ShareScope.owner)
        s.add(srv)
        await s.commit()
        await s.refresh(srv)
        s.add_all([ServerModel(server_id=srv.id, model_id=m, status=ModelStatus.ready)
                   for m in names.values()])

        def log(model, *, prompt, ttft, cached, completion=500, latency=1200):
            return RequestLog(
                user_id=admin.id, server_id=srv.id, model_requested=model, model_resolved=model,
                status=200, prompt_tokens=prompt, ttft_ms=ttft, cached_tokens=cached,
                completion_tokens=completion, latency_ms=latency, streamed=True,
            )

        for _ in range(3):
            s.add(log(names["mostly-cached"], prompt=10_000, ttft=250, cached=9_500))
            # Same clock, nothing cached: the rate the machine really has for a cold prompt.
            s.add(log(names["no-hit"], prompt=1_000, ttft=250, cached=0))
            # Same numbers, and the engine says nothing about its cache.
            s.add(log(names["silent"], prompt=1_000, ttft=250, cached=None))
            # Nothing to compute in either case, so neither has a prefill rate.
            s.add(log(names["full-cache"], prompt=1_000, ttft=250, cached=1_000))
            s.add(log(names["over-reported"], prompt=1_000, ttft=250, cached=1_200))
        await s.commit()
        sid = srv.id
    return {"admin_name": admin_name, "admin_pass": admin_pass, "server_id": sid, **names}


def _cached_models() -> dict:
    return {m["model"]: m for m in _report()["models"]}


def test_a_cached_prompt_is_not_prefilled_but_is_still_counted_as_one():
    """The rate the maintainer's figure called absurd: 10,000 named tokens, 500 of them computed."""
    seed = asyncio.run(_seed_cached())
    models = _cached_models()

    entry = models[seed["mostly-cached"]]
    assert entry["prefill_tps"] == 2000.0, (
        "uncached 500 tokens over 250 ms; the whole-prompt figure would be 40,000"
    )
    assert entry["prefill_samples"] == 3 and entry["prefill_measured"] == 3
    assert entry["prefill_cached_reported"] == 3
    # The generation rates are untouched by any of this: same clock, same floor.
    assert entry["decode_samples"] == 3 and entry["output_samples"] == 3


def test_an_engine_that_reports_no_cached_count_is_measured_on_the_whole_prompt():
    """#437's case kept honest: no cached count exists, so the estimate is the prompt itself."""
    seed = asyncio.run(_seed_cached())
    models = _cached_models()

    silent = models[seed["silent"]]
    assert silent["prefill_tps"] == 4000.0          # 1,000 tokens / 250 ms
    assert silent["prefill_measured"] == 3
    assert silent["prefill_cached_reported"] == 0, "the page must be able to say this rate is not comparable"

    hit = models[seed["no-hit"]]
    assert hit["prefill_tps"] == 4000.0 and hit["prefill_cached_reported"] == 3


def test_a_request_with_nothing_to_prefill_has_no_prefill_rate():
    """A fully-cached prompt and a broken cached count are skipped, not averaged in as 0 or below."""
    seed = asyncio.run(_seed_cached())
    models = _cached_models()

    for name in (seed["full-cache"], seed["over-reported"]):
        entry = models[name]
        assert entry["samples"] == 3, "the requests were served — they simply measured nothing"
        assert entry["prefill_measured"] == 3 and entry["prefill_samples"] == 0
        assert entry["prefill_tps"] is None

    # No speed figure on any row of this seed is negative, whatever an engine reported.
    for entry in models.values():
        for key in ("prefill_tps", "decode_tps", "output_tps"):
            assert entry[key] is None or entry[key] >= 0.0, (entry["model"], key, entry[key])


def test_speed_payload_carries_the_prefill_basis():
    """An agent ranking models must be able to tell a computed-token rate from a whole-prompt one."""
    seed = asyncio.run(_seed_cached())
    with TestClient(app) as c:
        _login(c, seed["admin_name"], seed["admin_pass"])
        body = c.get("/admin/api/v1/analytics/speed?window=24h").json()
        by_model = {m["model"]: m for m in body["models"]}
        assert {"prefill_samples", "prefill_measured", "prefill_cached_reported"} <= set(
            by_model[seed["mostly-cached"]]
        )
        assert by_model[seed["mostly-cached"]]["prefill_tps"] == 2000.0
        assert by_model[seed["silent"]]["prefill_cached_reported"] == 0


def test_the_uncached_prompt_is_one_rule_for_every_prefill_figure():
    """The helper behind the rate, on its own: the three report shapes, and the clamp."""
    assert analytics._uncached_prompt(10_000, 9_500) == 500
    assert analytics._uncached_prompt(1_000, 0) == 1_000
    assert analytics._uncached_prompt(1_000, None) == 1_000, "not reported is not the same as zero cached"
    assert analytics._uncached_prompt(1_000, 1_200) == 0, "clamped: a broken count never goes negative"
    assert analytics._uncached_prompt(None, 10) is None
    assert analytics._uncached_prompt(0, 0) is None

    def derived(**over):
        base = {"latency_ms": 1200, "ttft_ms": 250, "queue_wait_ms": 0,
                "prompt_tokens": 10_000, "completion_tokens": 500}
        return analytics._derived(**{**base, **over})

    assert derived(cached_tokens=9_500)["prefill_tps"] == 2000.0
    assert derived(cached_tokens=None)["prefill_tps"] == 40_000.0
    assert derived(cached_tokens=10_000)["prefill_tps"] is None
    # decode and output keep their own denominators (#216), unaffected by the numerator's basis.
    assert derived(cached_tokens=9_500)["decode_tps"] == 526.3
    assert derived(cached_tokens=9_500)["output_tps"] == 416.7


# --------------------------------------------------------------------------- prefill's denominator (#436)
async def _seed_streamed() -> dict:
    """One server, three models whose traffic differs only in how the answer came back.

    Every row here has the same prompt and the same engine work; what differs is the window the ledger
    was able to time. #436 measured this on the live fleet: 1,000 tokens arriving over a 28 ms first
    token is a rate, and the same 1,000 tokens over a 1,200 ms one-piece answer is the prompt divided
    by the whole request — generation included. The router writes both into `ttft_ms`, and the second
    one is not a time to first token at all: the non-streamed completion handler sets
    `ttft_ms = latency_ms`, because there was no first chunk to stamp.

      * `streamed` — three requests answered as a stream: 250 ms to the first token, 1,200 ms total.
        Prefill 4,000 tok/s, and all three samples had a first token.
      * `one-piece` — the same prompt answered in one piece, 1,200 ms, with the ledger's own shape on
        the row (`ttft_ms = latency_ms`). Prefill 833.3 tok/s **from the same machine**, and zero
        samples had a first token. Its decode rate stays unmeasured by #216's `latency > ttft` guard;
        its prefill rate has no such guard, which is the asymmetry #436 reports.
      * `mixed` — one streamed sample and two one-piece ones, the shape a real window has: the reported
        rate is the mean of three numbers that are not the same measurement.
    """
    await _ensure_tables()
    suffix = uuid.uuid4().hex[:8]
    admin_name, admin_pass = f"streamed-admin-{suffix}", "streamedpass123"
    names = {k: f"{k}-{suffix}" for k in ("streamed", "one-piece", "mixed")}
    factory = get_session_factory()
    async with factory() as s:
        admin = User(username=admin_name, password_hash=hash_password(admin_pass),
                     is_admin=True, is_active=True)
        s.add(admin)
        await s.commit()
        await s.refresh(admin)
        srv = Server(owner_id=admin.id, name=f"streamed-{suffix}", connect_mode=ConnectMode.direct,
                     engine_url=DEAD_ENGINE, share_scope=ShareScope.owner)
        s.add(srv)
        await s.commit()
        await s.refresh(srv)
        s.add_all([ServerModel(server_id=srv.id, model_id=m, status=ModelStatus.ready)
                   for m in names.values()])

        def log(model, *, ttft, latency, streamed: bool):
            return RequestLog(
                user_id=admin.id, server_id=srv.id, model_requested=model, model_resolved=model,
                status=200, prompt_tokens=1_000, completion_tokens=500, cached_tokens=0,
                ttft_ms=ttft, latency_ms=latency, streamed=streamed,
            )

        for _ in range(3):
            s.add(log(names["streamed"], ttft=250, latency=1_200, streamed=True))
            s.add(log(names["one-piece"], ttft=1_200, latency=1_200, streamed=False))
        s.add(log(names["mixed"], ttft=250, latency=1_200, streamed=True))
        for _ in range(2):
            s.add(log(names["mixed"], ttft=1_200, latency=1_200, streamed=False))
        await s.commit()
        sid = srv.id
    return {"admin_name": admin_name, "admin_pass": admin_pass, "server_id": sid, **names}


def _streamed_models() -> dict:
    return {m["model"]: m for m in _report()["models"]}


def test_a_one_piece_answer_is_refused_from_the_prefill_rate():
    """#620's ruling 23071, question 1: a request answered in one piece has no prefill window."""
    seed = asyncio.run(_seed_streamed())
    models = _streamed_models()

    streamed = models[seed["streamed"]]
    assert streamed["prefill_tps"] == 4000.0 and streamed["prefill_samples"] == 3
    assert streamed["prefill_streamed_samples"] == 3 and streamed["prefill_refused_non_streamed"] == 0

    one_piece = models[seed["one-piece"]]
    assert one_piece["prefill_tps"] is None, "no first token, so no prefill rate to publish"
    assert one_piece["prefill_samples"] == 0 and one_piece["prefill_streamed_samples"] == 0
    assert one_piece["prefill_refused_non_streamed"] == 3, (
        "the refusals are counted: a dash must not read as a slow machine"
    )
    # What a one-piece row *can* say: it was measured (it had a prompt and a first-token stamp, the
    # ledger just wrote that stamp as the whole attempt), it generated nothing measurable, and its
    # end-to-end rate is the one figure whose denominator the shape does not corrupt.
    assert one_piece["prefill_measured"] == 3
    assert one_piece["decode_samples"] == 0 and one_piece["decode_tps"] is None
    assert one_piece["output_tps"] == 416.7

    # `_derived` is where the figure is built, so the same shape is visible on one row: the duration
    # goes with the rate, because `ms` is the same claim in milliseconds, and `ttft_ms` is untouched.
    row = analytics._derived(latency_ms=1_200, ttft_ms=1_200, queue_wait_ms=0,
                             prompt_tokens=1_000, completion_tokens=500, cached_tokens=0,
                             streamed=False)
    assert row["prefill_ms"] is None and row["prefill_tps"] is None
    assert row["decode_ms"] is None and row["output_tps"] == 416.7
    # A caller that does not say which shape the request was keeps the figures (#620 refuses a measured
    # shape, not an unknown one), which is what a hand-built call without the column gets.
    unknown = analytics._derived(latency_ms=1_200, ttft_ms=1_200, queue_wait_ms=0,
                                 prompt_tokens=1_000, completion_tokens=500, cached_tokens=0)
    assert unknown["prefill_ms"] == 1_200 and unknown["prefill_tps"] == 833.3


def test_refusing_one_piece_rows_can_take_a_rate_below_its_sample_gate():
    """The cost of the ruling, stated as a number rather than left to be discovered on the page.

    A model with one streamed row and two one-piece rows used to report a prefill rate of 1,888.9 tok/s
    — the mean of 4,000 and 833.3 twice, two different windows averaged as one measurement. It now
    reports nothing, because one honest sample is below `min_samples`. This is the ruling working: the
    refusal counts are what tell the reader that the traffic was there and the *measurement* was not.
    """
    seed = asyncio.run(_seed_streamed())
    entry = _streamed_models()[seed["mixed"]]

    assert entry["prefill_samples"] == 1 and entry["prefill_refused_non_streamed"] == 2
    assert entry["prefill_tps"] is None, "1 sample against the `min_samples` gate of 3"
    assert entry["prefill_measured"] == 3, "the traffic was real; only the window is missing"


def test_the_streamed_split_rides_every_speed_surface():
    """Agents read the speed payload; a field the API hides is a field no caller can act on."""
    seed = asyncio.run(_seed_streamed())
    with TestClient(app) as c:
        _login(c, seed["admin_name"], seed["admin_pass"])
        body = c.get("/admin/api/v1/analytics/speed?window=24h").json()
        for group in ("models", "servers", "server_models"):
            for entry in body[group]:
                assert "prefill_streamed_samples" in entry, (group, entry)
                assert entry["prefill_streamed_samples"] <= entry["prefill_samples"]
        by_model = {m["model"]: m for m in body["models"]}
        assert by_model[seed["one-piece"]]["prefill_streamed_samples"] == 0
        assert by_model[seed["streamed"]]["prefill_streamed_samples"] == 3
        # The same rate, reported per server, carries the same basis.
        server = next(s for s in body["servers"] if s["server_id"] == seed["server_id"])
        assert server["prefill_streamed_samples"] == 4, "three streamed rows and one mixed streamed row"
