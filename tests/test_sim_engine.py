"""#370: a simulated engine that loads, swaps, evicts and refuses — the shape, not the wall clock.

`sim_engine` exists because #166's echo fixture answers every model instantly and holds them all at
once, so the timing that routing depends on (single-model swaps, prefill cost, KV pressure, a full
engine's refusal) could only be measured on hardware that is now final at 5 slots. What this suite
pins is that the fork *is* those shapes, since a simulator whose numbers are wrong is worse than no
simulator:

* a non-resident model costs its `load-ms` and a resident one costs nothing extra;
* `--resident 1` drops the previous model to take the new one, and `/engine/stats` says so rather
  than leaving the churn to be inferred from wall clock (#66: an unmeasured thing is not a zero);
* prefill scales with prompt tokens, a warm prefix pays `cache_hit_ms` instead, an expired cache
  costs the full prefill again, and going over `cache_mb` evicts a model whose next request pays the
  load time — with **swaps** (room for a load, #333's cooldown) counted apart from **evictions**
  (byte pressure, #344's trade), because #368 reports them separately;
* a saturated engine refuses with the router's own 503 `queue_full` envelope and a `Retry-After`
  drained from the hold it is carrying, which is what makes #312's backoff measurable at all;
* a cold load can fail instead of completing — and it must fail **slowly**, because #312 remembers a
  load failure only from a refusal that spent real time, so a fixture that refused instantly would
  populate `model_load_failed` with nothing while appearing to exercise the path (#384's A4);
* a stream holds its slot until the stream ends, and releases it then;
* the wire shape is still #166's echo (same content, same word-count usage), so a run that switches
  fixtures is measuring timing and not a different engine;
* a fleet spec is one file, and an unknown key in it is an error rather than an engine that starts
  with a silently different profile.

Every figure here is a bound on a shape, chosen so the assertion is about the *ratio* between cold
and warm rather than about how fast the test machine happens to be. Timing assertions, so the whole
module is in the slow half of #354's split.
"""
from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

import httpx
import pytest

pytestmark = pytest.mark.slow

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))  # repo root: `scripts` import

from scripts.loadtest import sim_engine as sim  # noqa: E402


def _app(**kw) -> sim.FastAPI:
    """Build one engine. Defaults to a plain, instantly-answering machine: every test turns on one
    property at a time, so a failure names the property rather than an interaction."""
    kw.setdefault("name", "sim-test")
    kw.setdefault("models", {"m-a": 0.0})
    return sim.build_app(sim.Profile(**kw))


def _client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://sim-engine")


def _prompt(words: int) -> str:
    """A prompt whose token count is `words`: #166 counts words, so this is the knob's unit."""
    return " ".join(f"w{i}" for i in range(words))


async def _ask(app, model: str, *, words: int = 3, **body) -> httpx.Response:
    """One chat request through a fresh client."""
    async with _client(app) as c:
        return await c.post("/v1/chat/completions", json={
            "model": model, "messages": [{"role": "user", "content": _prompt(words)}], **body})


async def _timed(app, model: str, *, words: int = 3) -> tuple[float, httpx.Response]:
    """Wall clock for one request, so a test compares a cold turn with a warm one."""
    t0 = time.monotonic()
    r = await _ask(app, model, words=words)
    return time.monotonic() - t0, r


async def _stats(app) -> dict:
    async with _client(app) as c:
        r = await c.get("/engine/stats")
        assert r.status_code == 200
        return r.json()


# --------------------------------------------------------------------------- residency
async def test_a_non_resident_model_pays_its_load_time_and_a_resident_one_does_not():
    app = _app(models={"m-a": 180.0}, resident=1)
    cold, r = await _timed(app, "m-a")
    assert r.status_code == 200
    assert cold >= 0.15, f"a cold load answered in {cold:.3f}s, under its own 180ms load-ms"

    warm, r = await _timed(app, "m-a")
    assert r.status_code == 200
    assert warm < 0.09, f"the resident model was charged a second load ({warm:.3f}s)"

    stats = await _stats(app)
    assert stats["resident"] == ["m-a"]
    assert stats["loads"] == 1 and stats["swaps"] == 0 and stats["requests"] == 2
    # Per-model detail, because "which model is resident" is the question #360/#361 ask.
    assert stats["models"]["m-a"] == {"resident": True, "load_ms": 180.0, "loads": 1,
                                      "uses": 2, "cache_bytes": 0}


async def test_one_resident_slot_swaps_models_and_says_so_on_stats():
    """`single_model_mode`'s shape: taking the second model spends the first (#363's churn)."""
    app = _app(models={"m-a": 120.0, "m-b": 60.0}, resident=1)
    await _ask(app, "m-a")
    cold_b, r = await _timed(app, "m-b")
    assert r.status_code == 200
    assert cold_b >= 0.05

    stats = await _stats(app)
    assert stats["resident"] == ["m-b"], "the second model did not take the only slot"
    assert stats["loads"] == 2 and stats["swaps"] == 1
    assert stats["models"]["m-a"]["resident"] is False
    # And the model that was dropped pays its load again when it comes back: that is the whole cost
    # #344 prices against the queueing an eviction would remove.
    back, _ = await _timed(app, "m-a")
    assert back >= 0.10, f"a reloaded model answered in {back:.3f}s, under its 120ms load-ms"
    assert (await _stats(app))["loads"] == 3


async def test_two_resident_slots_keep_both_and_never_swap():
    app = _app(models={"m-a": 120.0, "m-b": 120.0}, resident=2)
    await _ask(app, "m-a")
    await _ask(app, "m-b")
    stats = await _stats(app)
    assert sorted(stats["resident"]) == ["m-a", "m-b"]
    assert stats["loads"] == 2 and stats["swaps"] == 0
    again, _ = await _timed(app, "m-a")
    assert again < 0.06


async def test_a_failed_load_spends_its_window_and_leaves_the_model_cold():
    """`--load-fail-rate` (#384's A4): the machine tries, pays for the try, and has nothing to show."""
    app = _app(models={"m-a": 300.0}, load_fail_rate=1.0)
    slow, r = await _timed(app, "m-a")
    assert r.status_code == 500, f"a failed load answered {r.status_code}, not the engine's 5xx"

    stats = await _stats(app)
    assert stats["resident"] == [], "a load that failed left the model marked resident"
    assert stats["loads"] == 0, "a load that never completed was counted as a load"
    assert stats["load_failures"] == 1
    # The window is what makes #312 remember it at all, so the request must have taken it.
    assert slow >= 0.25, f"the failed load refused in {slow:.3f}s, under its own 300ms load-ms"


async def test_a_failed_load_books_no_load_no_swap_and_no_room():
    """The failure is decided before anything mutates: `resident=1` must not evict for a load
    that never happened, or #333's cooldown and #363's churn would count a switch that did not."""
    app = _app(models={"m-a": 120.0, "m-b": 120.0}, resident=1, load_fail_rate=1.0)
    await _ask(app, "m-b")
    stats = await _stats(app)
    assert stats["load_failures"] == 1
    assert stats["swaps"] == 0 and stats["loads"] == 0
    assert stats["resident"] == []


async def test_a_failed_load_never_refuses_faster_than_the_router_can_notice():
    """The floor, and the reason it exists. #312 reads a 5xx inside `warm_instant_failure_ms`
    (150 ms default) as an engine mid-swap (#181) and records no load failure at all, so a fixture
    with `--load-ms 0` would exercise the path while populating `model_load_failed` with nothing.
    """
    app = _app(models={"m-a": 0.0}, load_fail_rate=1.0)
    slow, r = await _timed(app, "m-a")
    assert r.status_code == 500
    assert slow * 1000 >= sim.MIN_LOAD_FAIL_MS * 0.9, (
        f"the refusal took {slow * 1000:.0f}ms, under the router's instant-failure signature; "
        "warmth would not have recorded a load failure from it"
    )


# --------------------------------------------------------------------------- prefill
async def test_prefill_scales_with_the_prompt_so_a_long_one_is_slower():
    app = _app(models={"m-a": 0.0}, prefill_ms_per_1k=60.0)
    short, _ = await _timed(app, "m-a", words=100)      # 100 tokens -> 6 ms
    long_, _ = await _timed(app, "m-a", words=1_000)    # 1_000 tokens -> 60 ms
    assert short < 0.03
    assert long_ >= 0.05
    # The claim is the ratio, not the absolute: a machine twice as fast must still show it.
    assert long_ > short * 2


async def test_a_warm_prefix_pays_the_cache_hit_instead_of_its_prefill():
    app = _app(models={"m-a": 0.0}, prefill_ms_per_1k=120.0, cache_hit_ms=8.0, cache_ttl_s=600.0)
    cold, _ = await _timed(app, "m-a", words=1_000)     # 120 ms of prefill
    warm, _ = await _timed(app, "m-a", words=1_000)     # 8 ms, because the prefix is still there
    assert cold >= 0.10
    assert warm <= cold / 4, f"a warm turn cost {warm:.3f}s against a cold {cold:.3f}s"
    assert (await _stats(app))["cache_mb_used"] > 0


async def test_an_expired_cache_costs_the_full_prefill_again_and_is_counted():
    app = _app(models={"m-a": 0.0}, prefill_ms_per_1k=140.0, cache_hit_ms=5.0, cache_ttl_s=0.08)
    await _ask(app, "m-a", words=1_000)
    await asyncio.sleep(0.12)
    cold_again, _ = await _timed(app, "m-a", words=1_000)
    assert cold_again >= 0.10, "an expired cache was still priced as a hit"
    stats = await _stats(app)
    assert stats["cache_expiries"] == 1
    # An expiry is not an eviction: the model stayed loaded, only its KV went cold (#66's separate
    # answers to two different questions).
    assert stats["evictions"] == 0 and stats["resident"] == ["m-a"]


async def test_cache_pressure_evicts_a_model_whose_next_request_pays_the_load_again():
    app = _app(models={"m-a": 160.0, "m-b": 0.0}, resident=2, cache_mb=2.0,
               prefill_ms_per_1k=0.0)
    await _ask(app, "m-a", words=500)                   # leaves ~250 KB
    await _ask(app, "m-b", words=4_000)                 # ~2 MB: the pair is over the 2 MB budget
    stats = await _stats(app)
    assert stats["evictions"] == 1 and stats["swaps"] == 0
    assert stats["resident"] == ["m-b"], "byte pressure did not push the older model out"
    assert stats["cache_mb_used"] <= 2.0

    reloaded, _ = await _timed(app, "m-a", words=500)
    assert reloaded >= 0.13, f"the evicted model answered in {reloaded:.3f}s without reloading"
    assert (await _stats(app))["loads"] == 3


async def test_a_model_too_large_for_the_budget_is_kept_rather_than_evicted_into_nothing():
    """A box configured smaller than one conversation is a measurement, not a crash."""
    app = _app(models={"m-a": 0.0}, resident=1, cache_mb=0.05, cache_ttl_s=600.0)
    await _ask(app, "m-a", words=4_000)                 # ~2 MB against a 50 KB budget
    stats = await _stats(app)
    assert stats["resident"] == ["m-a"] and stats["evictions"] == 0


# --------------------------------------------------------------------------- capacity
async def test_a_saturated_engine_refuses_in_the_routers_own_queue_full_shape():
    app = _app(models={"m-a": 0.0}, latency_ms=250.0, max_concurrent=1)

    async def slow() -> httpx.Response:
        return await _ask(app, "m-a", words=10)

    task = asyncio.create_task(slow())
    await asyncio.sleep(0.05)  # the first request is holding the only slot
    refused = await _ask(app, "m-a", words=10)

    assert refused.status_code == 503
    err = refused.json()["error"]
    assert err["type"] == "rate_limit_error" and err["code"] == "queue_full"
    # The load client's retry rules read this header, which is the point of the shape (#312, #32).
    hint = int(refused.headers["retry-after"])
    assert hint >= 1

    assert (await task).status_code == 200
    stats = await _stats(app)
    assert stats["refusals"] == 1 and stats["requests"] == 1
    assert stats["in_flight"] == 0 and stats["max_concurrent"] == 1


async def test_the_refusal_hint_says_when_a_slot_may_actually_open():
    """#362's rule on the engine's side: a 1-second hint into a 1.5-second hold is a lie."""
    app = _app(models={"m-a": 0.0}, latency_ms=1_400.0, max_concurrent=1)
    task = asyncio.create_task(_ask(app, "m-a", words=10))
    await asyncio.sleep(0.05)
    refused = await _ask(app, "m-a", words=10)
    hint = int(refused.headers["retry-after"])
    assert hint >= 2, f"a {hint}s hint while a 1.4s hold is running"
    assert (await task).status_code == 200


async def test_the_hint_is_capped_so_it_is_a_wait_and_not_an_instruction_to_give_up():
    app = _app(models={"m-a": 0.0}, latency_ms=30_000.0, max_concurrent=1, retry_after_cap_s=3)
    task = asyncio.create_task(_ask(app, "m-a", words=10))
    await asyncio.sleep(0.05)
    refused = await _ask(app, "m-a", words=10)
    assert int(refused.headers["retry-after"]) == 3
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


# --------------------------------------------------------------------------- the stream holds
async def test_a_stream_holds_its_slot_until_the_stream_ends_and_then_releases_it():
    """Driven at the ASGI boundary, because the slot is what capacity and every `Retry-After` are
    computed from: a stream that released it when the handler returned would make a busy machine look
    idle for the whole length of its own turn (#166 added `--stream-chunk-ms` for the same reason).

    Two things make this a measurement rather than a race. The queue is bounded to one message, so
    the engine advances only as fast as this test reads it; and `receive` parks instead of reporting
    a disconnect, which is what a server with an open connection does — answering `http.disconnect`
    here would cancel the generator and measure the cancellation instead of the hold. Every read is
    timed, so a broken generator fails in seconds rather than hanging the run.
    """
    app = _app(models={"m-a": 0.0}, max_concurrent=1, stream_chunk_ms=40.0)
    body = json.dumps({"model": "m-a", "stream": True,
                       "messages": [{"role": "user", "content": _prompt(40)}]}).encode()
    sent: asyncio.Queue[dict] = asyncio.Queue(maxsize=1)
    closed = asyncio.Event()
    given = False

    async def receive() -> dict:
        nonlocal given
        if given:
            await closed.wait()
            return {"type": "http.disconnect"}
        given = True
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message: dict) -> None:
        await sent.put(message)

    scope = {"type": "http", "http_version": "1.1", "method": "POST",
             "path": "/v1/chat/completions", "raw_path": b"/v1/chat/completions",
             "query_string": b"", "headers": [(b"content-type", b"application/json")],
             "client": ("127.0.0.1", 54321), "server": ("127.0.0.1", 80), "scheme": "http",
             "root_path": ""}
    task = asyncio.create_task(app(scope, receive, send))

    async def read() -> dict:
        return await asyncio.wait_for(sent.get(), timeout=10)

    try:
        start = await read()
        assert start["status"] == 200 and start["type"] == "http.response.start"
        chunk = await read()
        assert chunk["body"].startswith(b"data:")
        assert (await _stats(app))["in_flight"] == 1, "the stream stopped holding its slot"

        chunks = 1
        while chunk.get("more_body", False):
            chunk = await read()
            chunks += 1
        assert chunks >= 3, "the echo streamed in one piece, so there was no pacing to hold through"
        await asyncio.wait_for(task, timeout=10)
    finally:
        closed.set()
        if not task.done():
            task.cancel()
    stats = await _stats(app)
    assert stats["in_flight"] == 0, "the slot outlived the stream"
    assert stats["requests"] == 1


# --------------------------------------------------------------------------- embeddings (#655)
async def _embed(app, model: str, items, **body) -> httpx.Response:
    """One embedding request through a fresh client. `items` is the wire's `input`, as given."""
    async with _client(app) as c:
        return await c.post("/v1/embeddings", json={"model": model, "input": items, **body})


async def test_the_embedding_door_answers_one_vector_per_input_item():
    """#655's shape contract, and the reason the door exists at all.

    `client._extract_embeddings` refuses a payload with one vector per request, ragged dimensions,
    or a count that disagrees with the `input` list — so this is what a soak of batch affinity
    (#113's two-item input) needs the fixture to be able to answer. A 200 with anything else would
    make the client report an engine fault that the engine never made.
    """
    app = _app(models={"m-embed": 0.0})
    r = await _embed(app, "m-embed", ["alpha beta", "gamma delta epsilon"])
    assert r.status_code == 200, r.text
    payload = r.json()
    assert payload["object"] == "list"
    assert len(payload["data"]) == 2, "one request answered one vector, not one per input item"
    dims = {len(entry["embedding"]) for entry in payload["data"]}
    assert dims == {sim.EMBEDDING_DIM}, f"ragged dimensions {dims}"
    assert all(
        isinstance(x, float) and -1.0 <= x < 1.0
        for entry in payload["data"] for x in entry["embedding"]
    )
    # Two words and three: the request's own token count, with nothing generated.
    assert payload["usage"] == {"prompt_tokens": 5, "completion_tokens": 0, "total_tokens": 5}
    assert [e["index"] for e in payload["data"]] == [0, 1]

    stats = await _stats(app)
    assert stats["requests"] == 1, "two vectors are still one turn on this machine"


async def test_an_embedding_and_a_chat_turn_share_one_residency_on_a_single_model_machine():
    """The property #384's `affinity` verdict actually measures.

    `_model_family` labels a turn by its request path, and the scheduler's drain-point preference
    (#154) arms only when the head of the queue is a different family from the one the machine just
    served. With one door there is one family and the branch cannot be entered — which is why every
    simulated fleet so far reported `affinity: 0` while the rule was live. What this asserts is the
    prerequisite: two families reaching **one** `resident=1` machine, whose swap cost is exactly the
    thing the preference trades against.
    """
    app = _app(models={"m-chat": 200.0, "m-embed": 200.0}, resident=1)
    t0 = time.monotonic()
    assert (await _embed(app, "m-embed", ["warm me up"])).status_code == 200
    cold = time.monotonic() - t0
    assert cold >= 0.15, f"a cold embedding answered in {cold:.3f}s, under its own 200ms load-ms"

    stats = await _stats(app)
    assert stats["resident"] == ["m-embed"] and stats["loads"] == 1

    # The chat family now costs the swap: same machine, one resident slot, other family.
    t1 = time.monotonic()
    assert (await _ask(app, "m-chat")).status_code == 200
    switched = time.monotonic() - t1
    assert switched >= 0.15, f"the other family skipped its load ({switched:.3f}s)"

    stats = await _stats(app)
    assert stats["resident"] == ["m-chat"] and stats["loads"] == 2 and stats["swaps"] == 1


async def test_the_embedding_door_refuses_at_the_machines_own_cap():
    """The same slot, so the same refusal: an embedding pick must be able to drive a full engine
    into the router's `queue_full` shape or a soak mixing families would under-report pressure."""
    app = _app(models={"m-embed": 0.0}, latency_ms=250.0, max_concurrent=1)
    task = asyncio.create_task(_embed(app, "m-embed", ["hold the slot"]))
    await asyncio.sleep(0.05)
    refused = await _embed(app, "m-embed", ["second in line"])

    assert refused.status_code == 503
    err = refused.json()["error"]
    assert err["type"] == "rate_limit_error" and err["code"] == "queue_full"
    assert int(refused.headers["retry-after"]) >= 1
    assert (await task).status_code == 200

    stats = await _stats(app)
    assert stats["refusals"] == 1 and stats["requests"] == 1 and stats["in_flight"] == 0


async def test_the_embedding_door_refuses_the_requests_that_have_no_embedding_answer():
    """Errors are answers too: a malformed `input` or a stream asked of a door with no SSE form has
    to say so, or a run measures a fixture that silently swallows the client's mistake (#66)."""
    app = _app(models={"m-chat": 0.0, "m-embed": 0.0})

    assert (await _embed(app, "m-embed", [])).status_code == 400
    assert (await _embed(app, "no-such-model", ["x"])).status_code == 404
    streamed = await _embed(app, "m-embed", ["x"], stream=True)
    assert streamed.status_code == 400
    # A request refused before admission books nothing: the machine never began it.
    stats = await _stats(app)
    assert stats["requests"] == 0 and stats["refusals"] == 0


# --------------------------------------------------------------------------- the wire is unchanged
async def test_the_sim_engine_is_still_the_echo_fixture_on_the_wire():
    """Timing is what this fork adds; the response shape must stay #166's or a run silently changes
    from one fixture to the other mid-measurement."""
    app = _app(models={"m-a": 0.0})
    r = await _ask(app, "m-a", words=4)
    d = r.json()
    assert d["object"] == "chat.completion" and d["model"] == "m-a"
    assert d["choices"][0]["message"]["content"] == "[m-a] w0 w1 w2 w3"
    assert d["usage"] == {"prompt_tokens": 4, "completion_tokens": 5, "total_tokens": 9}

    async with _client(app) as c:
        models = (await c.get("/v1/models")).json()
        assert [m["id"] for m in models["data"]] == ["m-a"]
        unknown = await c.post("/v1/chat/completions", json={
            "model": "nope", "messages": [{"role": "user", "content": "hi"}]})
        assert unknown.status_code == 404 and unknown.json()["error"]["type"] == "model_not_found"
        no_stream = _app(models={"m-a": 0.0}, streaming=False)
        async with _client(no_stream) as c2:
            r = await c2.post("/v1/chat/completions", json={
                "model": "m-a", "messages": [{"role": "user", "content": "hi"}], "stream": True})
            assert r.status_code == 400


# --------------------------------------------------------------------------- model spec + fleet
def test_a_model_entry_carries_its_own_load_time():
    assert sim.parse_models("llama-7b:load-ms=4000,qwen:load-ms=1500") == {
        "llama-7b": 4000.0, "qwen": 1500.0}
    assert sim.parse_models("a,b", 250.0) == {"a": 250.0, "b": 250.0}
    assert sim.parse_models("a:load-ms=100,b", 250.0) == {"a": 100.0, "b": 250.0}
    # A typo must not load instantly: `load-ms` misspelled is an error, not a zero.
    for bad in ("a:loadms=100", ""):
        with pytest.raises(ValueError):
            sim.parse_models(bad)


def test_a_fleet_spec_is_one_file_with_defaults_and_one_table_per_machine(tmp_path: Path) -> None:
    path = tmp_path / "fleet.toml"
    path.write_text(
        """
[defaults]
latency_ms = 50
max_concurrent = 4

[[engine]]
name = "fast"
port = 8101
models = "fake-fast"

[[engine]]
name = "swap"
port = 8102
models = ["llama-7b:load-ms=4000", "qwen-3b:load-ms=1500"]
resident = 1
prefill_ms_per_1k = 120
cache_mb = 1024
cache_ttl_s = 300
load_fail_rate = 0.25
""",
        encoding="utf-8",
    )
    fleet = sim.parse_fleet(path)
    assert [(p.name, port) for p, port in fleet] == [("fast", 8101), ("swap", 8102)]
    assert fleet[0][0].latency_ms == 50.0 and fleet[1][0].latency_ms == 50.0  # [defaults] applies
    assert fleet[0][0].max_concurrent == 4
    assert fleet[1][0].models == {"llama-7b": 4000.0, "qwen-3b": 1500.0}
    assert fleet[1][0].resident == 1 and fleet[1][0].cache_mb == 1024.0
    assert fleet[1][0].load_fail_rate == 0.25 and fleet[0][0].load_fail_rate == 0.0
    assert fleet[0][0].cache_mb == 0.0  # and an engine that wants no cache still has none

    # Each engine gets its own state: two apps must not share a resident model (#370.5).
    a = sim.build_app(fleet[0][0])
    b = sim.build_app(fleet[1][0])
    assert a.state.engine is not b.state.engine


def test_a_fleet_spec_with_a_typo_or_a_missing_port_is_an_error(tmp_path: Path) -> None:
    typo = tmp_path / "typo.toml"
    typo.write_text('[[engine]]\nport = 8101\nmodels = "a"\nlatency-ms = 10\n', encoding="utf-8")
    with pytest.raises(ValueError, match="unknown engine keys"):
        sim.parse_fleet(typo)

    no_port = tmp_path / "noport.toml"
    no_port.write_text('[[engine]]\nname = "x"\nmodels = "a"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="needs a `port`"):
        sim.parse_fleet(no_port)

    empty = tmp_path / "empty.toml"
    empty.write_text('[defaults]\nlatency_ms = 1\n', encoding="utf-8")
    with pytest.raises(ValueError, match=r"no \[\[engine\]\] entries"):
        sim.parse_fleet(empty)
