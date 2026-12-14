"""#620's ruling 23071: which rows, and which machines, may be read as a prefill measurement.

Every prefill figure the router publishes is built from one clock — the ledger's `ttft_ms`. The ticket
measured that this clock answers a different question on different engines, and that on a request answered
in one piece there is no such clock at all. Its ruling decided both halves, and this file is the arithmetic
of those two decisions:

1. **A non-streamed row is refused from the rate**, as decode has always refused it. Its `ttft_ms` is its
   `latency_ms`, so its "prefill window" contains the reply and the reply's length sits in the denominator
   (#436 measured those rows at a fleet mean of 302.3 tok/s against 17,726.3 for streamed rows of the same
   prompts — three orders of magnitude, averaged into one number).
2. **A first token is not a prefill clock on a family that stamps it before prefill completes**, and on
   those engines `prefill_tps` is unavailable rather than published with a caveat. Strata is that family on
   #620's measurement; nothing else has been measured to fail, and an unmeasured engine is not a failed one,
   so `engine_type=None` — every hosted OpenAI-compatible endpoint — keeps its figures.

What survives both rulings is worth as much as what does not: `ttft_ms` is a real first-token time on every
engine, and an end-to-end rate is a real end-to-end rate. The refusals are therefore *counted*, because a
rate that quietly loses coverage reads as a sound measurement of less traffic.

The speed-report arithmetic that these rulings changed on rows they do not touch lives in
`tests/test_speed_analytics.py`; the residency calibration that reads the same clock is here too, since
#620's question 2 is a claim about that price as much as about a page.
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta

from sqlmodel import SQLModel

from buncha_ai.db import get_engine, get_session_factory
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
from buncha_ai.monitor import analytics, thrash
from buncha_ai.proxy.engines import (
    adapter_for,
    first_token_is_prefill_clock,
    prefill_clock_for,
    prefill_clockless_engines,
)
from buncha_ai.security import hash_password

DEAD_ENGINE = "http://127.0.0.1:59995"

# Every row in this file is the same engine work: 1,000 prompt tokens, first token at 250 ms, the answer
# finished at 1,200 ms. 4,000 tok/s of prefill, 555.6 tok/s of decode, 416.7 tok/s end to end. Keeping one
# variable means a dash can only have one cause.
PROMPT, COMPLETION, TTFT, LATENCY = 1_000, 500, 250, 1_200


async def _ensure_tables() -> None:
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)


async def _seed_clocks() -> dict:
    """Two servers whose traffic is identical and whose engine families are not.

    Both serve the model `shared`, because a per-model rate is built from rows on *different* machines and
    that is where a family rule is easiest to get wrong: refusing the whole group would hide the machine
    that does have a clock, and keeping every row would let the family that has none back into the same
    number. The third server has no `engine_type` at all — the hosted-endpoint case, where nobody has
    measured anything and the ruling's reason ("an instrument that answers a different question says so")
    does not apply.
    """
    await _ensure_tables()
    suffix = uuid.uuid4().hex[:8]
    model = f"shared-{suffix}"
    factory = get_session_factory()
    async with factory() as s:
        admin = User(username=f"clock-admin-{suffix}", password_hash=hash_password("seedpass123"),
                     is_admin=True, is_active=True)
        s.add(admin)
        await s.commit()
        await s.refresh(admin)

        ids: dict[str, int] = {}
        for family, engine_type in (("strata", "strata"), ("llamacpp", "llamacpp"), ("unknown", None)):
            srv = Server(owner_id=admin.id, name=f"clock-{family}-{suffix}",
                         connect_mode=ConnectMode.direct, engine_url=DEAD_ENGINE,
                         share_scope=ShareScope.owner, engine_type=engine_type)
            s.add(srv)
            await s.commit()
            await s.refresh(srv)
            s.add(ServerModel(server_id=srv.id, model_id=model, status=ModelStatus.ready))
            ids[family] = srv.id
            for _ in range(3):
                s.add(RequestLog(
                    user_id=admin.id, server_id=srv.id, model_requested=model,
                    model_resolved=model, status=200, prompt_tokens=PROMPT,
                    completion_tokens=COMPLETION, cached_tokens=0, ttft_ms=TTFT, latency_ms=LATENCY,
                    streamed=True,
                ))
        # And one served non-streamed row on the machine that *does* have a clock, so the two refusals are
        # distinguishable on one server rather than proved in separate fixtures.
        s.add(RequestLog(
            user_id=admin.id, server_id=ids["llamacpp"], model_requested=model,
            model_resolved=model, status=200, prompt_tokens=PROMPT, completion_tokens=COMPLETION,
            cached_tokens=0, ttft_ms=LATENCY, latency_ms=LATENCY, streamed=False,
        ))
        await s.commit()
        return {"suffix": suffix, "model": model, **{f"server_{k}": v for k, v in ids.items()}}


_CLOCKS: dict | None = None


def _clocks() -> dict:
    """The seed for this file, built once.

    conftest gives each *module* a fresh database, not each test, so a fixture that seeded per test
    would leave the fleet-wide totals in the last test counting every earlier copy. Everything here
    reads the same ten rows.
    """
    global _CLOCKS
    if _CLOCKS is None:
        _CLOCKS = asyncio.run(_seed_clocks())
    return _CLOCKS


def _speed(**over) -> dict:
    async def _go() -> dict:
        await _ensure_tables()
        async with get_session_factory()() as s:
            return await analytics.speed_report(
                s, since=utcnow() - timedelta(hours=24), user_id=None, min_samples=3, limit=None,
                **over,
            )
    return asyncio.run(_go())


def _routing(fn=analytics.routing_report, **over) -> dict | list:
    async def _go():
        await _ensure_tables()
        async with get_session_factory()() as s:
            return await fn(s, since=utcnow() - timedelta(hours=24), user_id=None, **over)
    return asyncio.run(_go())


def _by_server(report: dict) -> dict[int, dict]:
    return {e["server_id"]: e for e in report["servers"]}


def test_only_the_measured_family_gives_up_its_clock():
    """The capability is a stated position, and exactly one family has stated it."""
    assert prefill_clockless_engines() == {"strata"}
    assert prefill_clock_for("strata") is False, "the family #620 measured"
    for family in ("llamacpp", "lmstudio", "ollama", "omlx", "vllm", "kokoro", "parakeet"):
        assert prefill_clock_for(family) is True, (family, "nobody has measured this family's clock")
    # An unmeasured engine is not a failed one. This is the branch that decides whether hosted endpoints —
    # no adapter, so no flag to read — keep their prefill figures at all, and they do.
    assert prefill_clock_for(None) is True
    assert prefill_clock_for("not-a-family") is True
    assert first_token_is_prefill_clock(adapter_for("llamacpp")) is True
    assert first_token_is_prefill_clock(adapter_for("strata")) is False


def test_a_server_with_no_clock_reports_no_prefill_rate_and_says_why():
    """Question 2 as a page change: a dash, and the count that explains it."""
    seed = _clocks()
    entry = _by_server(_speed())[seed["server_strata"]]

    assert entry["prefill_tps"] is None and entry["prefill_samples"] == 0
    assert entry["prefill_refused_no_clock"] == 3, "three rows, all refused for the family, none for the shape"
    assert entry["prefill_refused_non_streamed"] == 0
    # What the ruling does not touch: a first token is still a first token, and an end-to-end rate never
    # needed the prefill window.
    assert entry["decode_tps"] == 526.3 and entry["output_tps"] == 416.7
    assert entry["samples"] == 3

    other = _by_server(_speed())[seed["server_llamacpp"]]
    assert other["prefill_tps"] == 4000.0 and other["prefill_samples"] == 3
    # The one-piece row on that same machine is refused under question 1, not question 2 — the two
    # refusals stay separate, or a reader cannot tell a shape problem from an engine problem.
    assert other["prefill_refused_non_streamed"] == 1 and other["prefill_refused_no_clock"] == 0
    assert other["prefill_streamed_samples"] == other["prefill_samples"], (
        "#436's field is now the invariant: every sample in the rate had a first token"
    )

    # And the unfingerprinted machine keeps its number: refusing on absence would take `prefill_tps` from
    # every hosted endpoint on a statement the ruling does not make.
    unknown = _by_server(_speed())[seed["server_unknown"]]
    assert unknown["prefill_tps"] == 4000.0 and unknown["prefill_refused_no_clock"] == 0


def test_a_model_on_two_families_is_measured_on_the_rows_that_have_a_clock():
    """A per-model rate spans machines, so the rule has to be per row and not per group."""
    seed = _clocks()
    model = {m["model"]: m for m in _speed()["models"]}[seed["model"]]

    # Three strata rows, one one-piece llama.cpp row, and six honest rows (three llama.cpp, three on
    # the unfingerprinted machine). The rate is the mean of the honest six — 4,000 tok/s, every one of
    # them the same engine work — and the four refusals are named rather than averaged in.
    assert model["prefill_tps"] == 4000.0 and model["prefill_samples"] == 6
    assert model["prefill_refused_no_clock"] == 3
    assert model["prefill_refused_non_streamed"] == 1
    assert model["samples"] == 10, "the traffic is real on every row; only the measurement is missing"


def test_the_routing_reports_refuse_the_same_rows_and_count_them():
    """The Analytics page's *Prefill tok/s* had no basis count at all before this ticket."""
    seed = _clocks()
    per_server = {r["server_id"]: r for r in _routing(analytics.routing_by_server, limit=None)}

    strata = per_server[seed["server_strata"]]
    assert strata["avg_prefill_tps"] is None and strata["prefill_samples"] == 0
    assert strata["prefill_refused_no_clock"] == 3
    assert strata["avg_ttft_ms"] == 250.0, "the first-token average is not a prefill claim"

    llamacpp = per_server[seed["server_llamacpp"]]
    assert llamacpp["avg_prefill_tps"] == 4000.0 and llamacpp["prefill_samples"] == 3
    assert llamacpp["prefill_refused_non_streamed"] == 1

    fleet = _routing()
    assert fleet["avg_prefill_tps"] == 4000.0
    assert fleet["prefill_samples"] == 6, "the two machines with a clock, three streamed rows each"
    assert fleet["prefill_refused_no_clock"] == 3 and fleet["prefill_refused_non_streamed"] == 1

    per_model = {r["model"]: r for r in _routing(analytics.routing_by_model, limit=50)}[seed["model"]]
    assert per_model["prefill_samples"] == 6 and per_model["prefill_refused_no_clock"] == 3


def test_a_row_surface_keeps_its_first_token_and_loses_its_prefill_window():
    """`_request_row` is where the ruling is most visible, so the join has to carry the family."""
    seed = _clocks()

    async def _rows(server_id: int) -> list[dict]:
        await _ensure_tables()
        async with get_session_factory()() as s:
            return await analytics.recent_requests(
                s, since=utcnow() - timedelta(hours=24), user_id=None, limit=50,
                server_ids=[server_id],
            )

    strata_rows = asyncio.run(_rows(seed["server_strata"]))
    assert strata_rows, "the fixture wrote nothing"
    for row in strata_rows:
        assert row["ttft_ms"] == TTFT, "a first token is a real first token on any engine"
        assert row["prefill_ms"] is None and row["prefill_tps"] is None
        assert row["decode_ms"] == 950 and row["decode_tps"] == 526.3

    llamacpp_rows = asyncio.run(_rows(seed["server_llamacpp"]))
    honest = [r for r in llamacpp_rows if r["streamed"]]
    assert honest and all(
        r["prefill_ms"] == TTFT and r["prefill_tps"] == 4000.0 for r in honest
    )
    one_piece = next(r for r in llamacpp_rows if not r["streamed"])
    assert one_piece["prefill_ms"] is None
    assert one_piece["output_tps"] == 416.7


async def _seed_conversations(engine_type: str | None) -> dict:
    """One conversation that comes back after something else ran, on one machine.

    `big`'s second turn is cold by construction (another conversation answered between its turns), so its
    first token is the module's calibration material for what a residency-sized prefix costs per kilochars.
    """
    await _ensure_tables()
    suffix = uuid.uuid4().hex[:8]
    factory = get_session_factory()
    async with factory() as s:
        admin = User(username=f"cal-admin-{suffix}", password_hash=hash_password("seedpass123"),
                     is_admin=True, is_active=True)
        s.add(admin)
        await s.commit()
        await s.refresh(admin)
        srv = Server(owner_id=admin.id, name=f"cal-{suffix}", connect_mode=ConnectMode.direct,
                     engine_url=DEAD_ENGINE, share_scope=ShareScope.owner, engine_type=engine_type)
        s.add(srv)
        await s.commit()
        await s.refresh(srv)
        s.add(ServerModel(server_id=srv.id, model_id="big", status=ModelStatus.ready))
        for conv, turn, chars, ttft, latency in (
            ("big", 1, 10_000, 5_000, 8_000),
            ("short", 1, 500, 200, 900),
            ("big", 2, 10_000, 5_200, 8_200),   # cold: 5,200 ms over 10k chars = 520 ms/kchar
        ):
            s.add(RequestLog(
                user_id=admin.id, server_id=srv.id, model_requested="big", model_resolved="big",
                status=200, conversation_id=conv, conv_turn_no=turn, conv_chain_chars=chars,
                prompt_tokens=chars, cached_tokens=0, ttft_ms=ttft, latency_ms=latency, streamed=True,
            ))
        await s.commit()
        return {"server_id": srv.id}


def test_the_observed_prefill_calibration_skips_a_family_with_no_clock():
    """#620's ruling standing in front of a residency price, which is where it does most damage.

    `cold_prefill_ms_per_kchar` is TTFT per 1k canonical characters: the calibration material behind
    `conv_prefill_ms_per_kchar`, the constant the residency saving is estimated with. On the family #620
    measured, the first token does not move with the prompt at all, so the calibration would price a prefix
    the engine never finished computing. It reports nothing instead, and the measured route (#417's
    benchmark, whose `prefill_ms_per_kchar` comes from a press that says the model was resident) is the
    figure those engines have.
    """
    def _server(engine_type: str | None) -> dict:
        seed = asyncio.run(_seed_conversations(engine_type))

        async def _go() -> dict:
            await _ensure_tables()
            async with get_session_factory()() as s:
                report = await thrash.thrash_report(
                    s, since=utcnow() - timedelta(hours=24), user_id=None,
                    server_ids=[seed["server_id"]],
                )
            return report["servers"][0]
        return asyncio.run(_go())

    measured = _server("llamacpp")
    assert measured["cold_prefill_ms_per_kchar"] is not None
    assert _server(None)["cold_prefill_ms_per_kchar"] is not None, "an unmeasured family is not a failed one"

    blind = _server("strata")
    assert blind["cold_prefill_ms_per_kchar"] is None
    # The rest of the same row pair is untouched: this is a refusal to call a first token a prefill clock,
    # not a loss of the traffic. The cold/warm latency pair is in milliseconds and says nothing about
    # prefill, and the conversation count is what the window held.
    assert blind["cold_avg_latency_ms"] is not None and blind["conversations"] == measured["conversations"]
