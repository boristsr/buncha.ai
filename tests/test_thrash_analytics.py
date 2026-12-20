"""Thrash analytics (#165 Phase 2a): mining the conversation-identity rows.

`thrash_report` turns Phase-1 telemetry into the numbers the residency scheduler's
cost-gating needs (§3) and the residency-floor calibration that must be measured rather
than guessed (§6). This suite seeds two servers with a hand-computed turn sequence:

- a *thrashing* server: a large conversation is repeatedly interrupted by a short one and
  returns with a cold-prefill spike, so the re-prefill waste dwarfs one drain turn of the
  protected conversation -> `enforce-candidate`, waste-evidenced interruptions, a large
  prompt band that stays mostly uncached, and a recommended floor at the ladder's bottom;
- a *benign* server: conversations interleave but resume warm (no spike, large prompts
  cache well) -> `do-not-enforce`, no evidenced waste, `not-seen` regime;
- a *blind* server: the same contention and large prompts with every `cached_tokens` left NULL, the
  shape LM Studio's Chat Completions door produces (#210). No engine field says anything, so the
  router's own telemetry decides: a residency-sized prefix that grows and is repeatedly rebuilt
  -> `seen`, with `prefix-growth` named as the source. Beside it, three more blind-side cases:
  growth with nothing interleaved -> `not-seen`; a server whose telemetry says collapse while its
  engine reports an 82%-cached band -> `not-seen` from the engine's number, because the cached ratio
  outranks the inference; and a server with neither cached counts nor continuations -> `unmeasured`.

It also checks the exclusion rules (refusal and failed rows, rows with no conversation
identity), the scoping, the REST surface, and the mining CLI's rendering — and the
model-swap term #211 added to the cost side: on a single-model server an interruption costs
the returning row's measured `warm_gate_ms` as well as its re-prefill, so the same turn
sequence must price higher on a JIT engine than on a multi-model one.

Design record: #165 consolidated body (§3 cost-gating, §6 calibration, §8 Phase-2 acceptance).
"""
from __future__ import annotations

import asyncio
import sys
import uuid
from datetime import timedelta
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))  # repo root: `scripts` import (the mining CLI)

from fastapi.testclient import TestClient  # noqa: E402
from scripts import thrash_report as cli  # noqa: E402
from sqlmodel import SQLModel  # noqa: E402

from buncha_ai.db import get_engine, get_session_factory  # noqa: E402
from buncha_ai.main import app  # noqa: E402
from buncha_ai.models import (  # noqa: E402
    ConnectMode,
    RequestLog,
    Server,
    ShareScope,
    User,
    utcnow,
)
from buncha_ai.monitor.thrash import (  # noqa: E402
    EVIDENCE_CACHED,
    EVIDENCE_PREFIX,
    REGIME_NOT_SEEN,
    REGIME_SEEN,
    REGIME_UNMEASURED,
    thrash_report,
)
from buncha_ai.routing.residency import (  # noqa: E402
    HOLD_DECLINED_CAPACITY,
    HOLD_DECLINED_PRICE,
    HOLD_DECLINED_RESIDENT_BELOW_FLOOR,
)
from buncha_ai.routing.warm_wait import observe  # noqa: E402
from buncha_ai.security import hash_password  # noqa: E402

DEAD_ENGINE = "http://127.0.0.1:59996"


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
    """Two admin-owned servers whose rows produce hand-computable thrash economics.

    Rows are inserted in report order (`RequestLog.id` is the chronological key), so the
    cold/warm classification below is exactly what the analyser will reconstruct.
    """
    await _ensure_tables()
    suffix = uuid.uuid4().hex[:8]
    factory = get_session_factory()
    async with factory() as s:
        admin = User(username=f"thrash-admin-{suffix}", password_hash=hash_password("thrashpass123"),
                     is_admin=True, is_active=True)
        other = User(username=f"other-user-{suffix}", password_hash=hash_password("otherpass123"),
                     is_admin=False, is_active=True)
        s.add_all([admin, other])
        await s.commit()
        await s.refresh(admin)
        await s.refresh(other)

        hot = Server(owner_id=admin.id, name=f"hot-{suffix}", connect_mode=ConnectMode.direct,
                     engine_url=DEAD_ENGINE, share_scope=ShareScope.owner)
        calm = Server(owner_id=admin.id, name=f"calm-{suffix}", connect_mode=ConnectMode.direct,
                      engine_url=DEAD_ENGINE, share_scope=ShareScope.owner)
        s.add_all([hot, calm])
        await s.commit()
        await s.refresh(hot)
        await s.refresh(calm)

        def log(server: Server, conv: str | None, *, chars: int | None, prompt: int | None,
               cached: int | None, ttft: int, latency: int, turn: int = 1,
               status: int = 200, user_id: int | None = None) -> RequestLog:
            return RequestLog(
                user_id=user_id if user_id is not None else admin.id, server_id=server.id,
                model_requested="big", model_resolved="big", status=status,
                conversation_id=conv, conv_turn_no=turn, conv_chain_chars=chars,
                prompt_tokens=prompt, cached_tokens=cached, ttft_ms=ttft, latency_ms=latency,
                streamed=True,
            )

        # --- server `hot`: conversation BIG repeatedly interrupted by conversation SHORT.
        # turn 1 is cold (5000ms prefill); turns 2-3 are warm (200/210ms); then a short
        # conversation runs and BIG returns cold (4900ms) -> ~4695ms wasted re-prefill.
        s.add(log(hot, "big", chars=40_000, prompt=20_000, cached=0, ttft=5_000, latency=6_000, turn=1))
        s.add(log(hot, "big", chars=41_000, prompt=20_500, cached=19_000, ttft=200, latency=1_200, turn=2))
        s.add(log(hot, "big", chars=42_000, prompt=21_000, cached=20_000, ttft=210, latency=1_300, turn=3))
        s.add(log(hot, "short", chars=500, prompt=300, cached=0, ttft=100, latency=900))
        s.add(log(hot, "big", chars=43_000, prompt=21_500, cached=0, ttft=4_900, latency=5_500, turn=4))
        s.add(log(hot, "short", chars=600, prompt=400, cached=0, ttft=110, latency=950, turn=2))
        s.add(log(hot, "big", chars=44_000, prompt=22_000, cached=0, ttft=4_800, latency=5_400, turn=5))

        # Noise that must not enter the economics: a row the instrument never identified
        # (non-chat body), a failed turn of the same conversation, an out-of-queue refusal
        # (server_id NULL) carrying identity but no pair to contend on (#133).
        s.add(log(hot, None, chars=None, prompt=1_000, cached=0, ttft=50, latency=700))
        s.add(log(hot, "big", chars=44_500, prompt=22_500, cached=0, ttft=4_700, latency=5_300,
                  turn=6, status=500))
        s.add(RequestLog(
            user_id=admin.id, server_id=None, model_requested="big", model_resolved="big",
            status=503, error_class="queue_full", conversation_id="refused", conv_turn_no=1,
            conv_chain_chars=9_000, prompt_tokens=9_000, cached_tokens=0, ttft_ms=None,
            latency_ms=None,
        ))
        # Traffic belonging to a different account on a server they do not own: used to
        # prove a non-admin's scope excludes it. Kept identity-free so it cannot disturb
        # the hand-computed economics of the pairs above.
        s.add(log(hot, None, chars=None, prompt=6_000, cached=0, ttft=900, latency=1_600,
                  user_id=other.id))

        # --- server `calm`: interleaving that costs nothing. Both conversations resume at
        # their warm baseline (no spike -> no waste evidence) and large prompts cache well.
        s.add(log(calm, "c", chars=30_000, prompt=15_000, cached=0, ttft=300, latency=2_000))
        s.add(log(calm, "d", chars=30_000, prompt=15_000, cached=0, ttft=300, latency=2_000))
        s.add(log(calm, "c", chars=31_000, prompt=15_500, cached=15_000, ttft=100, latency=1_500, turn=2))
        s.add(log(calm, "d", chars=31_000, prompt=15_500, cached=15_000, ttft=100, latency=1_500, turn=2))
        s.add(log(calm, "c", chars=32_000, prompt=16_000, cached=15_500, ttft=95, latency=1_500, turn=3))
        s.add(log(calm, "d", chars=32_000, prompt=16_000, cached=15_500, ttft=95, latency=1_500, turn=3))

        await s.commit()
        return {
            "admin_name": admin.username, "admin_pass": "thrashpass123",
            "other_id": other.id, "hot_id": hot.id, "calm_id": calm.id, "suffix": suffix,
        }


async def _seed_gates() -> dict:
    """Two servers with the same conversation shape, differing only in whether the warm gate ran.

    `jit` is single-model mode with `warm_gate_ms` stamped on the rows as #211 records it; `multi` has
    the identical turn sequence with the column NULL, which is what a multi-model server writes. The
    arithmetic below is hand-computed so the swap term cannot drift unnoticed:

    - big's first return interrupts it after a warm turn: re-prefill 4900-200 = 4700 ms, and the row
      also waited 4200 ms for the engine to load its model back — that swap is real cost a hold would
      have avoided, and it was invisible before #211;
    - big's second return waited 0 ms: the gate ran and the model was still resident, so the event
      records a genuine 0, not a missing measurement (#66);
    - the loads on the interrupters' own rows (3000 + 2500) and on big's first cold turn (5200) belong
      to `gate_ms` but not to any interruption, because holding big would not have prevented them.
    """
    await _ensure_tables()
    suffix = uuid.uuid4().hex[:8]
    factory = get_session_factory()
    async with factory() as s:
        admin = User(username=f"gate-admin-{suffix}", password_hash=hash_password("gatepass123"),
                     is_admin=True, is_active=True)
        s.add(admin)
        await s.commit()
        await s.refresh(admin)

        jit = Server(owner_id=admin.id, name=f"jit-{suffix}", connect_mode=ConnectMode.direct,
                     engine_url=DEAD_ENGINE, share_scope=ShareScope.owner, single_model_mode=True)
        multi = Server(owner_id=admin.id, name=f"multi-{suffix}", connect_mode=ConnectMode.direct,
                       engine_url=DEAD_ENGINE, share_scope=ShareScope.owner, single_model_mode=False)
        s.add_all([jit, multi])
        await s.commit()
        await s.refresh(jit)
        await s.refresh(multi)

        def log(server: Server, conv: str, *, chars: int, prompt: int, cached: int, ttft: int,
                latency: int, turn: int = 1, gate: int | None) -> RequestLog:
            return RequestLog(
                user_id=admin.id, server_id=server.id, model_requested="big",
                model_resolved="big", status=200, conversation_id=conv, conv_turn_no=turn,
                conv_chain_chars=chars, prompt_tokens=prompt, cached_tokens=cached,
                ttft_ms=ttft, latency_ms=latency, streamed=True, warm_gate_ms=gate,
            )

        sequence = [
            ("big", 1, 40_000, 20_000, 0, 5_000, 6_000, 5_200),
            ("big", 2, 41_000, 20_500, 19_000, 200, 1_200, 0),
            ("short", 1, 500, 300, 0, 100, 900, 3_000),
            ("big", 3, 42_000, 21_000, 0, 4_900, 5_500, 4_200),
            ("other", 1, 600, 400, 0, 120, 800, 2_500),
            ("big", 4, 43_000, 21_500, 0, 4_800, 5_400, 0),
        ]
        for conv, turn, chars, prompt, cached, ttft, latency, gate in sequence:
            s.add(log(jit, conv, turn=turn, chars=chars, prompt=prompt, cached=cached,
                      ttft=ttft, latency=latency, gate=gate))
            s.add(log(multi, conv, turn=turn, chars=chars, prompt=prompt, cached=cached,
                      ttft=ttft, latency=latency, gate=None))
        await s.commit()
        return {"jit_id": jit.id, "multi_id": multi.id, "suffix": suffix}


async def _seed_engine(name: str, engine_type: str,
                       sequence: list[tuple[str, int, int, int, int | None, int | None, int]]) -> dict:
    """One admin-owned server whose rows are given exactly as they were logged.

    `sequence` entries are `(conversation, turn, chain_chars, prompt_tokens, cached_tokens, ttft_ms,
    latency_ms)` in report order. `cached_tokens=None` is the #210 shape: the door this traffic
    arrived on answers no cache field, so every row's cached count is NULL rather than 0. `ttft_ms=None`
    is a row whose first token was never stamped, which the rebuild *rate* has to skip and the rebuild
    *count* cannot.
    """
    await _ensure_tables()
    suffix = uuid.uuid4().hex[:8]
    factory = get_session_factory()
    async with factory() as s:
        admin = User(username=f"{name}-admin-{suffix}", password_hash=hash_password("seedpass123"),
                     is_admin=True, is_active=True)
        s.add(admin)
        await s.commit()
        await s.refresh(admin)

        server = Server(owner_id=admin.id, name=f"{name}-{suffix}", connect_mode=ConnectMode.direct,
                        engine_url=DEAD_ENGINE, share_scope=ShareScope.owner, single_model_mode=True,
                        engine_type=engine_type)
        s.add(server)
        await s.commit()
        await s.refresh(server)

        for conv, turn, chars, prompt, cached, ttft, latency in sequence:
            s.add(RequestLog(
                user_id=admin.id, server_id=server.id, model_requested="big", model_resolved="big",
                status=200, conversation_id=conv, conv_turn_no=turn, conv_chain_chars=chars,
                prompt_tokens=prompt, cached_tokens=cached, ttft_ms=ttft, latency_ms=latency,
                streamed=True,
            ))
        await s.commit()
        return {"server_id": server.id, "suffix": suffix}


# The #210 shape: LM Studio answering the Chat Completions door — `prompt_tokens` and
# `completion_tokens`, nothing about its cache. `big` grows on every turn and is interrupted on each
# of its returns, so the router can see a residency-sized prefix rebuilt three times (+1k canonical
# characters each) with no engine-reported cached count anywhere.
_BLIND_SEQUENCE = [
    ("big", 1, 40_000, 40_000, None, 20_000, 5_000),
    ("big", 2, 41_000, 41_000, None, 200, 1_200),
    ("short", 1, 500, 500, None, 300, 900),
    ("big", 3, 42_000, 42_000, None, 4_900, 5_500),
    ("short", 2, 600, 600, None, 110, 950),
    ("big", 4, 43_000, 43_000, None, 4_800, 5_400),
    ("short", 3, 700, 700, None, 120, 980),
    ("big", 5, 44_000, 44_000, None, 4_950, 5_600),
]


async def _seed_blind() -> dict:
    """The ticket's case: real contention, a prefix that keeps being rebuilt, and no cached field.

    The turn economics still say `enforce-candidate` — 4700 + 4600 + 10 + 4750 ms of re-prefill waste
    against one drain turn of the interrupted conversation each — so what the cached ratio cannot say
    is the only thing the regime line is missing, and prefix growth is what says it.
    """
    return await _seed_engine("blind", "lmstudio", _BLIND_SEQUENCE)


async def _seed_blind_calm() -> dict:
    """The same absence of a cached field on traffic that never contends: growth, no rebuild.

    One conversation growing turn after turn with nothing interleaved between them. The router sees
    six residency-sized continuations, all growing, none interrupted — the cache held, so §3's
    collapse signature is absent even though no engine field ever said so.
    """
    return await _seed_engine("calm-lms", "lmstudio", [
        ("solo", turn, 39_000 + 1_000 * turn, 39_000 + 1_000 * turn, None,
         20_000 if turn == 1 else 200 + 10 * turn, 5_000 if turn == 1 else 1_200 + 100 * turn)
        for turn in range(1, 8)
    ])


async def _seed_reported() -> dict:
    """A server that *describes* collapse in the router's telemetry and *reports* a warm cache.

    `big` is interrupted twice and keeps growing, so prefix growth alone would call this collapse.
    But every row carries an engine-reported cached count, and the 16-64k band sits at 82% cached —
    and the maintainer's ordering says the engine's number outranks the router's inference (#210).
    """
    return await _seed_engine("reported", "omlx", [
        ("big", 1, 40_000, 40_000, 0, 20_000, 5_000),
        ("big", 2, 41_000, 41_000, 40_000, 300, 1_200),
        ("short", 1, 500, 500, 0, 100, 900),
        ("big", 3, 42_000, 42_000, 41_000, 4_900, 5_500),
        ("big", 4, 43_000, 43_000, 42_000, 320, 1_300),
        ("short", 2, 600, 600, 0, 110, 950),
        ("big", 5, 44_000, 44_000, 43_000, 4_800, 5_400),
        ("big", 6, 45_000, 45_000, 44_000, 330, 1_400),
    ])


async def _seed_solo() -> dict:
    """Neither evidence path has anything to read: no row reports a cached count and no turn
    continues a conversation, so the answer is `unmeasured`, not a verdict either way.
    """
    return await _seed_engine("solo", "unknown", [
        ("a", 1, 40_000, 40_000, None, 20_000, 5_000),
        ("b", 1, 41_000, 41_000, None, 20_500, 5_100),
        ("c", 1, 42_000, 42_000, None, 21_000, 5_200),
    ])


def _report(server_ids: list[int] | None = None, user_id: int | None = None) -> dict:
    async def _go() -> dict:
        await _ensure_tables()
        async with get_session_factory()() as s:
            return await thrash_report(
                s, since=utcnow() - timedelta(hours=24), user_id=user_id, server_ids=server_ids
            )

    return asyncio.run(_go())


def _server(report: dict, server_id: int) -> dict:
    return next(e for e in report["servers"] if e["server_id"] == server_id)


def _pair(report: dict, server_id: int) -> dict:
    return next(e for e in report["pairs"] if e["server_id"] == server_id)


def test_cold_warm_economics_and_interruptions():
    seed = asyncio.run(_seed())
    report = _report(server_ids=[seed["hot_id"], seed["calm_id"]])

    pair = _pair(report, seed["hot_id"])
    # 7 identified served turns. Alternating conversations make every turn a cold one except
    # BIG's two consecutive continuations: interleaving is exactly what evicts the prefix.
    assert pair["served_identity"] == 7
    assert pair["cold_rows"] == 5 and pair["warm_rows"] == 2
    assert pair["cold_avg_latency_ms"] == 3750.0
    assert pair["warm_avg_latency_ms"] == 1250.0
    assert pair["thrash_multiplier"] == 3.0
    # Observed cold prefill rate over the residency-sized cold turns: 5000ms/40k = 125 ms/kchar,
    # 4900ms/43k and 4800ms/44k -> median 114. Short turns are excluded (overhead-dominated).
    assert pair["cold_prefill_ms_per_kchar"] == 114.0
    # Warm turns on the same chain: 200ms/41k and 210ms/42k -> ~5 ms/kchar, i.e. the cache
    # is doing a 20x+ discount, which is what the multiplier measures.
    assert pair["warm_prefill_ms_per_kchar"] == 4.9

    # Three interruption events, each attributed to the conversation that lost its cache and
    # measured against its own warm baseline. The short conversation's return shows a 10ms
    # spike: real, but far too small to justify holding it — the size gate discards it.
    events = pair["interruptions"]
    assert [e["interrupted_id"] for e in events] == ["big", "short", "big"]
    assert [e["caused_by"] for e in events] == ["short", "big", "short"]
    assert [e["wasted_ms"] for e in events] == [4695, 10, 4595]
    assert [e["interrupted_chars"] for e in events] == [42_000, 500, 43_000]
    # The drain cost of keeping BIG resident is one of its warm turns (median 1200/1300),
    # never one of its cold ones.
    assert [e["turn_cost_ms"] for e in events] == [1250, 900, 1250]


def test_interleaving_without_waste_is_not_evidence():
    seed = asyncio.run(_seed())
    report = _report(server_ids=[seed["hot_id"], seed["calm_id"]])

    calm = _pair(report, seed["calm_id"])
    assert calm["served_identity"] == 6
    assert calm["cold_rows"] == 6 and calm["warm_rows"] == 0
    assert len(calm["interruptions"]) == 4
    # Alternating chains never get a warm turn, yet each return lands on its own cold
    # baseline: the engine is keeping both prefixes. No spike -> no waste evidence -> the
    # floor arithmetic cannot claim a saving the data never showed.
    assert [e["wasted_ms"] for e in calm["interruptions"]] == [0, 0, 0, 0]
    assert calm["cold_avg_latency_ms"] == 1666.7
    assert calm["warm_avg_latency_ms"] is None
    assert calm["thrash_multiplier"] is None


def test_per_server_verdicts_and_regime_gate():
    seed = asyncio.run(_seed())
    report = _report(server_ids=[seed["hot_id"], seed["calm_id"]])

    hot = _server(report, seed["hot_id"])
    assert hot["verdict"] == "enforce-candidate"
    assert hot["interruptions"] == 3 and hot["evidenced_events"] == 3
    assert hot["avoided_ms"] == 9300 and hot["added_wait_ms"] == 3400
    assert hot["avoided_over_added"] == 2.74
    assert hot["thrash_regime"] == REGIME_SEEN
    large = next(b for b in hot["size_bands"] if b["band"] == "16-64k")
    assert large["rows"] == 5
    # 39k of 105k prompt tokens served from cache: the large band stays mostly uncached,
    # which is the collapse signature that lets windows activate at all (§3).
    assert large["cached_ratio"] == 0.371 and large["uncached_share"] == 0.629

    calm = _server(report, seed["calm_id"])
    assert calm["verdict"] == "do-not-enforce"
    assert calm["evidenced_events"] == 0 and calm["avoided_ms"] == 0 and calm["added_wait_ms"] == 0
    assert calm["avoided_over_added"] is None
    # Large prompts mostly cached: the collapse signature is absent, so windows would stay off.
    assert calm["thrash_regime"] == REGIME_NOT_SEEN
    mid = next(b for b in calm["size_bands"] if b["band"] == "4-16k")
    assert mid["rows"] == 6 and mid["cached_ratio"] == 0.656

    # The thrashing server ranks first by waste.
    assert [s["server_id"] for s in report["servers"]] == [seed["hot_id"], seed["calm_id"]]


def test_a_blind_server_is_decided_by_prefix_growth_where_the_engine_says_nothing():
    """#210's whole point: LM Studio on Chat Completions reports no cache field, and the router does
    not need it to — its own turn telemetry shows a residency-sized prefix being rebuilt.

    The cached-ratio bands stay empty (a row with no cached count cannot evidence a ratio), so the
    fallback decides, and the payload says which path decided it.
    """
    seed = asyncio.run(_seed_blind())
    report = _report(server_ids=[seed["server_id"]])
    blind = _server(report, seed["server_id"])

    assert blind["engine_type"] == "lmstudio"
    assert all(b["rows"] == 0 and b["cached_ratio"] is None for b in blind["size_bands"]), \
        "a row with no cached count must not appear as a zero-ratio row"
    assert blind["thrash_regime"] == REGIME_SEEN
    assert blind["thrash_regime_evidence"] == EVIDENCE_PREFIX

    # Hand-computed from the fixture: six continuation turns (big t2-t5, short t2-t3); four of them
    # grew at residency size — short's two chains are below the floor, so they count as continuations
    # only; three of those four arrived after something else had run, so all three are rebuilds and each
    # re-paid for its whole prefix (42k + 43k + 44k characters, #621). The TTFT pair is the supporting
    # number: an interrupted turn of a residency-sized chain cost ~112 ms per kchar, an uninterrupted one
    # ~5. Every interrupted return here also grew, so this fixture cannot show #621's case at all -- the
    # same-size test below is the one that can.
    pg = blind["prefix_growth"]
    assert pg == {
        "continuations": 6, "grown_turns": 4, "rebuilt_turns": 3, "rebuilt_chars": 129_000,
        "growth_share": 0.667, "interrupted_turns": 3, "interrupted_same_size_turns": 0,
        "rebuild_ttft_ms_per_kchar": 112.5,
        "continue_ttft_ms_per_kchar": 4.9, "rebuild_over_continue": 22.96,
    }
    # The economics are untouched by the evidence path: 4700 + 4600 + 10 + 4750 ms of re-prefill.
    assert blind["verdict"] == "enforce-candidate" and blind["avoided_ms"] == 14_060

    text = cli.render_text(report)
    assert "[lmstudio]" in text, "the engine family is printed as a label, not a grouping"
    assert "thrash regime: seen | evidence: router-derived prefix growth" in text
    assert "3 rebuilt (0 of them at the size they left, 129000 chars of prefix re-paid)" in text
    assert "TTFT per kchar on rebuilt returns 112.5 ms vs continued 4.9 ms = 22.96x" in text
    assert "this decided the regime" in text


def test_a_blind_server_whose_prefix_kept_holding_is_not_seen():
    """Under the fallback, growth alone is not collapse: a prefix that gets longer with nothing
    interleaved between its turns means the cache held, which is §3's benign regime read from the
    router's own telemetry instead of from the engine.
    """
    seed = asyncio.run(_seed_blind_calm())
    report = _report(server_ids=[seed["server_id"]])
    calm = _server(report, seed["server_id"])

    assert calm["thrash_regime"] == REGIME_NOT_SEEN
    assert calm["thrash_regime_evidence"] == EVIDENCE_PREFIX
    pg = calm["prefix_growth"]
    assert pg["continuations"] == 6 and pg["grown_turns"] == 6 and pg["rebuilt_turns"] == 0
    assert pg["rebuilt_chars"] == 0
    assert pg["interrupted_turns"] == 0 and pg["interrupted_same_size_turns"] == 0
    # No interrupted residency-sized turn exists, so there is no rebuild rate to print. NULL is not a
    # rate of zero (#66), and the CLI prints it as an em dash.
    assert pg["rebuild_ttft_ms_per_kchar"] is None and pg["rebuild_over_continue"] is None
    assert pg["continue_ttft_ms_per_kchar"] == 5.6
    assert calm["verdict"] == "no-contention"

    text = cli.render_text(report)
    assert "thrash regime: not-seen | evidence: router-derived prefix growth" in text
    assert "TTFT per kchar on rebuilt returns — vs continued 5.6 ms" in text


async def _seed_same_size() -> dict:
    """The live `box-anon` shape (#437): a blind engine, and interrupted returns that re-send the same
    chain instead of a longer one.

    `fixed` is a 55,000-character chain whose client keeps a sliding window, so every turn arrives at the
    size the previous one left. Between its turns runs `short`, which is what interrupts it. A client that
    trims as it appends is ordinary traffic -- but the chain never grows, which is exactly why the old
    growth test read no rebuilds here while the same rows priced an interrupted return at ~100x what an
    uninterrupted one costs. #621 ruled that these returns are rebuilds; the fixture is the ruling's
    witness, and the two tests under it are its two halves.
    """
    return await _seed_engine("resend", "lmstudio", [
        ("fixed", 1, 55_000, 55_000, None, 22_000, 6_000),
        ("short", 1, 500, 500, None, 300, 900),
        ("fixed", 2, 55_000, 55_000, None, 21_000, 6_000),   # back, same size
        ("short", 2, 600, 600, None, 110, 950),
        ("fixed", 3, 55_000, 55_000, None, 20_500, 5_900),   # back, same size again
        ("fixed", 4, 56_000, 56_000, None, 210, 1_300),      # uninterrupted, grew
        ("fixed", 5, 57_000, 57_000, None, 220, 1_350),
    ])


def test_a_return_at_the_size_it_left_is_counted_as_a_rebuild():
    """#621's ruling on #437's witness rows: a residency-sized return that had an interrupter is a
    rebuilt prefix, grown or not.

    The live witness is `box-anon` in the 7 days to 2026-12-09: every band empty (no row on that server
    reports a cached count), regime decided by prefix growth, `rebuilt_turns: 0`, and beside it
    `rebuild_ttft_ms_per_kchar: 2926.8` against `continue_ttft_ms_per_kchar: 1.7` -- a 1,721x price printed
    on a server whose own count said no prefix was ever rebuilt. The rows behind that are the same-size
    returns seeded here: interrupted, residency-sized, and never growing, so the growth test could not see
    them. They are now counted, which is what makes the count and the price one population and makes that
    contradiction impossible to print.
    """
    seed = asyncio.run(_seed_same_size())
    report = _report(server_ids=[seed["server_id"]])
    srv = _server(report, seed["server_id"])
    pg = srv["prefix_growth"]

    # The count the gate tests and the population the price is drawn from are these same two rows.
    assert pg["rebuilt_turns"] == 2 and pg["interrupted_turns"] == 2
    assert pg["interrupted_same_size_turns"] == 2
    # Each re-paid for the whole 55,000-character chain it came back to: `rebuilt_chars` counts prefixes,
    # not growth, because an evicted chain is re-run in full. What the window grew is `grown_turns`.
    assert pg["rebuilt_chars"] == 110_000
    assert pg["continuations"] == 5 and pg["grown_turns"] == 2 and pg["growth_share"] == 0.4

    # The price is exactly what it was before the ruling -- it always priced these returns. It is what
    # re-entering this conversation costs (2,926.8 ms/kchar live on a single-model box, i.e. a model load)
    # rather than the cost of re-running a bigger prefix.
    assert pg["rebuild_ttft_ms_per_kchar"] == 377.3
    assert pg["continue_ttft_ms_per_kchar"] == 3.8
    assert pg["rebuild_over_continue"] == 99.29

    # And the gate still asks both of its halves (#210's test, unchanged by the ruling): two rebuilds
    # satisfy the first, but only 0.4 of continuations were growing, so §3's collapse signature is still
    # not evidenced on this traffic. Redefining the count did not make the gate read a verdict alone.
    assert all(b["rows"] == 0 for b in srv["size_bands"]), "no row on this server reports a cached count"
    assert srv["thrash_regime"] == REGIME_NOT_SEEN
    assert srv["thrash_regime_evidence"] == EVIDENCE_PREFIX

    text = cli.render_text(report)
    assert "2 rebuilt (2 of them at the size they left, 110000 chars of prefix re-paid)" in text
    assert "TTFT per kchar on rebuilt returns 377.3 ms vs continued 3.8 ms = 99.29x" in text


async def _seed_same_size_while_growing() -> dict:
    """The live `box-anon` reading in miniature: mostly-growing conversations, and same-size returns.

    `fixed` is interrupted twice and comes back at 55,000 characters both times, so nothing it does looks
    like growth to the old test. Around it `build` runs four growing turns, which is the fleet's ordinary
    shape: the live read counted 4,369 continuations and 4,294 of them growing (growth_share 0.983) while
    all 7 of its interrupted residency-sized returns came back the same size. Under the old count that
    server's rebuild half was 0, and under the ruling it is 7.
    """
    return await _seed_engine("resend-growing", "lmstudio", [
        ("fixed", 1, 55_000, 55_000, None, 22_000, 6_000),
        ("short", 1, 500, 500, None, 300, 900),
        ("fixed", 2, 55_000, 55_000, None, 21_000, 6_000),   # rebuild 1, same size
        ("short", 2, 600, 600, None, 110, 950),
        ("fixed", 3, 55_000, 55_000, None, 20_500, 5_900),   # rebuild 2, same size
        ("fixed", 4, 56_000, 56_000, None, 210, 1_300),
        ("fixed", 5, 57_000, 57_000, None, 220, 1_350),
        ("fixed", 6, 58_000, 58_000, None, 230, 1_400),
        ("fixed", 7, 59_000, 59_000, None, 240, 1_450),
    ])


def test_same_size_rebuilds_on_a_growing_fleet_are_read_as_collapse():
    """#621's consequence, not just its arithmetic: on the traffic shape the ruling was written for, the
    regime verdict changes.

    This is the live `box-anon` pair of halves -- repeated interrupted returns at residency size, and most
    continuations growing. The count redefinition is what lets the gate see the first half at all, so the
    server that printed "not-seen" beside a 1,721x rebuild price now prints the verdict its own numbers
    were describing. The engine-reported path is untouched: had any row carried a cached count, that
    number would still outrank all of this (#210's ordering).
    """
    seed = asyncio.run(_seed_same_size_while_growing())
    report = _report(server_ids=[seed["server_id"]])
    srv = _server(report, seed["server_id"])
    pg = srv["prefix_growth"]

    assert pg["rebuilt_turns"] == 2 and pg["interrupted_same_size_turns"] == 2
    assert pg["continuations"] == 7 and pg["grown_turns"] == 4 and pg["growth_share"] == 0.571
    assert srv["thrash_regime"] == REGIME_SEEN
    assert srv["thrash_regime_evidence"] == EVIDENCE_PREFIX

    text = cli.render_text(report)
    assert "4 grew to residency size (0.571 of continuations), 2 rebuilt" in text
    assert "this decided the regime" in text


def test_a_rebuild_without_a_stamped_first_token_is_counted_and_unpriced():
    """The one asymmetry #621 leaves, pinned because it is the direction a reader can be misled by.

    Counting and pricing are the same *rows*; the price still needs a clock. A row whose `ttft_ms` was
    never stamped has no milliseconds per kilochar to contribute, so it enters `rebuilt_turns` and not the
    rate — a count with no price is possible, and it is honest. The reverse is what the ruling made
    impossible: a rebuild price with no rebuild behind it, which is what #437 caught on the live box.
    """
    seed = asyncio.run(_seed_engine("resend-unstamped", "lmstudio", [
        ("fixed", 1, 55_000, 55_000, None, 22_000, 6_000),
        ("short", 1, 500, 500, None, 300, 900),
        ("fixed", 2, 55_000, 55_000, None, None, 6_000),   # back, same size, no first token
    ]))
    report = _report(server_ids=[seed["server_id"]])
    pg = _server(report, seed["server_id"])["prefix_growth"]

    assert pg["rebuilt_turns"] == 1 and pg["interrupted_same_size_turns"] == 1
    assert pg["rebuilt_chars"] == 55_000, "the characters it re-paid for do not need the clock"
    assert pg["rebuild_ttft_ms_per_kchar"] is None, "NULL is no evidence, not a rate of zero (#66)"


def test_the_engine_reported_cached_ratio_outranks_prefix_growth():
    """The maintainer's ordering (#210): where an engine reports reuse, its number is the better
    evidence and the router's inference never overrides it.

    This server's telemetry describes collapse — five growing continuations, two of them rebuilt — and
    its engine says the 16-64k band is 82% cached. The verdict follows the engine, and the report names
    that source rather than leaving a reader to guess which fact was read.
    """
    seed = asyncio.run(_seed_reported())
    report = _report(server_ids=[seed["server_id"]])
    rank = _server(report, seed["server_id"])

    assert rank["engine_type"] == "omlx"
    assert rank["prefix_growth"]["rebuilt_turns"] == 2
    assert rank["prefix_growth"]["growth_share"] == 0.833
    large = next(b for b in rank["size_bands"] if b["band"] == "16-64k")
    assert large["rows"] == 6 and large["cached_ratio"] == 0.824
    assert rank["thrash_regime"] == REGIME_NOT_SEEN
    assert rank["thrash_regime_evidence"] == EVIDENCE_CACHED
    # The waste economics still say this server was expensive; it is the *regime* that the engine's
    # own number keeps out of collapse, which is exactly why the two are separate columns.
    assert rank["verdict"] == "enforce-candidate"

    text = cli.render_text(report)
    assert "thrash regime: not-seen | evidence: engine-reported cached ratio" in text
    assert "this decided the regime" not in text, "only the fallback claims the regime line"


def test_a_server_neither_path_can_read_is_unmeasured():
    """`unmeasured` now means *both* paths came up empty, which is a stronger claim than the old
    boolean's `no` ever made: no row carried a cached count and no turn continued a conversation.
    """
    seed = asyncio.run(_seed_solo())
    report = _report(server_ids=[seed["server_id"]])
    solo = _server(report, seed["server_id"])

    assert solo["thrash_regime"] == REGIME_UNMEASURED
    assert solo["thrash_regime_evidence"] is None
    assert solo["prefix_growth"]["continuations"] == 0, "three first-turn conversations continue nothing"
    assert solo["verdict"] == "no-contention"

    text = cli.render_text(report)
    assert "thrash regime: unmeasured | evidence: neither path had evidence" in text
    assert "prefix growth:" not in text, "a server with no continuations has no growth line to print"
    assert "not as a healthy cache" in text


def test_floor_calibration_is_measured_not_preset():
    seed = asyncio.run(_seed())
    report = _report(server_ids=[seed["hot_id"], seed["calm_id"]])

    calib = report["floor_calibration"]
    # Ladder truncated at the largest conversation in the window (44k chars).
    assert [c["floor_chars"] for c in calib] == [4_096, 8_192, 16_384, 32_768]
    assert all(c["protected_events"] == 2 for c in calib)  # both events interrupted a 42-43k chain
    assert all(c["avoided_ms"] == 9290 and c["added_wait_ms"] == 2500 for c in calib)
    assert all(c["ratio"] == 3.72 for c in calib)
    # Eligibility shrinks as the floor rises toward the big conversation's size: 11 of the
    # 13 identified turns are at least 4k chars, only the 5 big ones reach 32k.
    assert calib[0]["eligible_share"] == 0.846 and calib[-1]["eligible_share"] == 0.385

    # Cost-gating (§3): the smallest floor whose avoided re-prefill beats the added hold wait
    # by the enforce ratio is the recommendation — calibrated, never a blind preset.
    assert report["recommended_floor_chars"] == 4_096
    assert report["enforce_ratio"] == 2.0
    assert "4096" in report["verdict"]
    assert "131072" not in [str(c["floor_chars"]) for c in calib]


def test_a_model_swap_is_priced_on_the_side_it_was_avoided_on():
    """#211: the load window the returning row measured is part of what a hold saves.

    Both servers get the identical turn sequence, so every difference below comes from the
    `warm_gate_ms` column alone. The swap is booked as *avoided*, never as *added wait*: a hold
    does not buy the interrupter's load, it defers it, so counting the interrupter's own seconds
    as a saving would book a benefit enforcement cannot deliver.
    """
    seed = asyncio.run(_seed_gates())
    report = _report(server_ids=[seed["jit_id"], seed["multi_id"]])

    jit = _pair(report, seed["jit_id"])
    events = jit["interruptions"]
    assert [e["caused_by"] for e in events] == ["short", "other"]
    assert [e["wasted_ms"] for e in events] == [4700, 4600]  # against big's own warm baseline (200 ms)
    assert [e["interrupted_chars"] for e in events] == [41_000, 42_000]
    assert [e["turn_cost_ms"] for e in events] == [1200, 1200]
    # The load each returning row paid to get its model back: 4200 ms on one, a measured 0 on the
    # other (the gate ran and found the model resident) — 0 and absent stay distinct (#66).
    assert [e["swap_ms"] for e in events] == [4200, 0]
    assert jit["swap_ms"] == 4200
    assert jit["single_model_mode"] is True

    # The multi-model twin: same economics, no gate ever ran, so its swap is NULL per event and 0
    # per pair with `single_model_mode` False — "no swap to price", not "swaps are cheap".
    multi = _pair(report, seed["multi_id"])
    assert [e["wasted_ms"] for e in multi["interruptions"]] == [4700, 4600]
    assert [e["swap_ms"] for e in multi["interruptions"]] == [None, None]
    assert multi["swap_ms"] == 0
    assert multi["single_model_mode"] is False
    # The cold/warm turn economics are untouched by the swap term.
    for pair in (jit, multi):
        assert (pair["cold_rows"], pair["warm_rows"]) == (5, 1)
        assert pair["cold_avg_latency_ms"] == 3720.0
        assert pair["warm_avg_latency_ms"] == 1200.0
        assert pair["thrash_multiplier"] == 3.1

    srv = _server(report, seed["jit_id"])
    assert srv["evidenced_events"] == 2
    assert srv["avoided_ms"] == 13_500  # 9300 re-prefill + 4200 swap
    assert srv["reprefill_ms"] == 9300 and srv["swap_ms"] == 4200
    assert srv["added_wait_ms"] == 2400  # two drain turns, with no load time in it
    # Every load this server paid in the window, interrupted conversation or not: the seconds
    # B13 could not reach from the ledger at all (5200 + 3000 + 4200 + 2500).
    assert srv["gate_ms"] == 14_900
    assert srv["single_model_mode"] is True
    assert abs(srv["avoided_over_added"] - 5.625) < 0.01

    calm_srv = _server(report, seed["multi_id"])
    assert calm_srv["avoided_ms"] == 9300 and calm_srv["reprefill_ms"] == 9300
    assert calm_srv["swap_ms"] == 0 and calm_srv["gate_ms"] == 0
    assert calm_srv["single_model_mode"] is False
    # The same traffic looks more compelling to enforce on the JIT engine, because the swap is
    # real cost that only that engine pays.
    assert srv["avoided_over_added"] > calm_srv["avoided_over_added"]

    calib = report["floor_calibration"]
    assert [c["floor_chars"] for c in calib] == [4_096, 8_192, 16_384, 32_768]
    assert all(c["protected_events"] == 4 for c in calib)  # both events on both servers
    # Fleet-wide calibration carries the swap, and only the JIT server contributes any: the
    # re-prefill is identical across the two servers, so the whole 4200 ms gap is the swap term.
    assert all(c["reprefill_ms"] == 18_600 and c["swap_ms"] == 4200 for c in calib)
    assert all(c["avoided_ms"] == 22_800 and c["added_wait_ms"] == 4800 for c in calib)
    assert all(c["ratio"] == 4.75 for c in calib)
    # 8 of the 12 identified turns are residency-sized, and all 8 are above the top floor here, so
    # eligibility does not shrink as the ladder rises — the fixture's small conversations (500 and
    # 600 chars) are the only rows below it.
    assert all(c["eligible_share"] == 0.667 for c in calib)
    assert report["recommended_floor_chars"] == 4_096
    assert "re-prefill and model-swap waste" in report["verdict"]

    ov = report["overview"]
    assert ov["warm_gate_ms"] == 14_900
    assert ov["swap_ms_on_interruptions"] == 4200


def test_the_cli_shows_which_half_of_the_waste_is_the_swap():
    seed = asyncio.run(_seed_gates())
    text = cli.render_text(_report(server_ids=[seed["jit_id"], seed["multi_id"]]))

    assert f"jit-{seed['suffix']}" in text and f"multi-{seed['suffix']}" in text
    assert "engine load windows 14900 ms (4200 ms of them on interruptions)" in text
    assert "re-prefill 9300 ms + model swap 4200 ms" in text
    assert "load windows 14900 ms" in text
    # The multi-model server's zeros are labelled as the absence of a swap, not as cheap swaps.
    assert "not single-model: no swaps to price" in text
    assert "Reading the swap column" in text


def test_rows_without_identity_and_refusals_are_excluded():
    seed = asyncio.run(_seed())
    report = _report(server_ids=[seed["hot_id"], seed["calm_id"]])

    ov = report["overview"]
    # 13 identified served turns + a row the instrument never identified (admin) + a failed
    # turn of the same conversation + another account's unidentified request on this owned
    # server. The out-of-queue refusal row (server_id NULL) is excluded by the server filter.
    assert ov["rows"] == 16
    assert ov["served_identity_rows"] == 13  # the 500 is not served
    assert ov["identity_rows"] == 14
    assert ov["conversations"] == 4  # big, short, c, d (the failed turn reuses "big")
    assert ov["servers"] == 2

    # The instrument-off row still feeds the prompt-size view (the §5 fallback path).
    hot = _server(report, seed["hot_id"])
    small = next(b for b in hot["size_bands"] if b["band"] == "<1k")
    assert small["rows"] == 3 and small["cached_ratio"] == 0.0  # short turns: nothing cached
    assert hot["identity_rows"] == 7  # only the identified served turns of this pair


async def _seed_unanswered() -> dict:
    """One server whose conversation is interrupted only by rows no engine answered (#614).

    The six `keep` turns are one conversation running normally: one cold turn, then a warm baseline
    around 200 ms. Between them sit the two shapes #614 was filed about, both written with a
    conversation id and a large fingerprinted chain, and neither of them an answer:

      * `ghost` — `status = 0`, `error_class = transport_error`: the router could not reach the engine
        at all, so nothing ran on this pair. It carries a 419,409-character chain, which is what the
        ledger records for a request it built and never delivered (#437 measured exactly this shape on
        a live host, 56 rows in four days).
      * `gap` — `status = 200` with `error_class = unsupported_error_body`: #231's row, an engine that
        answered a body the router read as "no such route". Ruled not-served in `e5e9d9d`.

    Under `status < 400` alone both rows are turns: each one changes which conversation ran last, so
    `keep`'s next turn reads as resuming after an interruption, and the ghost's 419,409 characters
    raise the ceiling `_calibrate` draws the size ladder from. Under the ruled predicate neither is a
    turn, and this conversation never contended with anything.
    """
    await _ensure_tables()
    suffix = uuid.uuid4().hex[:8]
    factory = get_session_factory()
    async with factory() as s:
        admin = User(username=f"unanswered-admin-{suffix}", password_hash=hash_password("seedpass123"),
                     is_admin=True, is_active=True)
        s.add(admin)
        await s.commit()
        await s.refresh(admin)
        server = Server(owner_id=admin.id, name=f"unanswered-{suffix}", connect_mode=ConnectMode.direct,
                        engine_url=DEAD_ENGINE, share_scope=ShareScope.owner, engine_type="strata")
        s.add(server)
        await s.commit()
        await s.refresh(server)

        def log(conv: str, turn: int, chars: int, prompt: int, cached: int, ttft: int,
                latency: int) -> RequestLog:
            return RequestLog(
                user_id=admin.id, server_id=server.id, model_requested="big", model_resolved="big",
                status=200, conversation_id=conv, conv_turn_no=turn, conv_chain_chars=chars,
                prompt_tokens=prompt, cached_tokens=cached, ttft_ms=ttft, latency_ms=latency,
                streamed=True,
            )

        rows: list[RequestLog] = [
            log("keep", 1, 40_000, 20_000, 0, 5_000, 6_000),
            log("keep", 2, 41_000, 20_500, 19_500, 200, 1_200),
            RequestLog(  # the live shape: no answer, no usage, a fingerprinted chain
                user_id=admin.id, server_id=server.id, model_requested="big", model_resolved="big",
                status=0, error_class="transport_error", conversation_id="ghost", conv_turn_no=1,
                conv_chain_chars=419_409, prompt_tokens=None, cached_tokens=None, ttft_ms=None,
                latency_ms=142,
            ),
            log("keep", 3, 42_000, 21_000, 20_000, 210, 1_300),
            RequestLog(  # #231's gap row: a real 200, a body the router refused
                user_id=admin.id, server_id=server.id, model_requested="big", model_resolved="big",
                status=200, error_class="unsupported_error_body", conversation_id="gap",
                conv_turn_no=1, conv_chain_chars=60_000, prompt_tokens=30_000, cached_tokens=0,
                ttft_ms=900, latency_ms=1_500, streamed=True,
            ),
            log("keep", 4, 43_000, 21_500, 20_500, 205, 1_250),
            log("keep", 5, 44_000, 22_000, 21_000, 215, 1_300),
            log("keep", 6, 45_000, 22_500, 21_500, 220, 1_350),
        ]
        s.add_all(rows)
        await s.commit()
        return {"server_id": server.id, "suffix": suffix}


def test_a_row_no_engine_answered_is_not_a_turn_in_the_thrash_sequence():
    """#614's predicate, in the reader the commit missed: `monitor/thrash.py` filtered `status < 400`,
    and the ledger writes a failed attempt with `status = 0` — so `0 < 400` made it a turn.

    What that cost is not cosmetic. A row that never reached an engine still sits between two turns of
    another conversation, and this module decides cold-versus-warm by *which conversation ran last*:
    the failed attempt became an interrupter, and the returning turn became a re-prefill worth its whole
    TTFT. Its fingerprinted chain also raised the ceiling the residency-floor sweep is drawn over, so
    the sweep priced rungs for a size no served request on that server reached.
    """
    seed = asyncio.run(_seed_unanswered())
    report = _report(server_ids=[seed["server_id"]])
    srv = _server(report, seed["server_id"])

    # The exclusion is visible as a pair of counts, because the rows are in the window and are not turns.
    ov = report["overview"]
    assert ov["rows"] == 8 and ov["identity_rows"] == 8, "all eight carry a conversation id"
    assert ov["served_identity_rows"] == 6, "the transport failure and the gap row are not served"
    assert ov["conversations"] == 3, "keep, ghost, gap: what the ledger saw, served or not"
    assert srv["identity_rows"] == 6 and srv["conversations"] == 1

    # Nothing contended: `keep` ran alone, so there is no interruption to price and no waste to book.
    assert srv["interruptions"] == 0 and srv["evidenced_events"] == 0
    assert srv["avoided_ms"] == 0 and srv["added_wait_ms"] == 0
    assert srv["verdict"] == "no-contention"

    # The cold/warm reading is the six served turns only: one cold, five warm at the ~1.3 s baseline.
    assert srv["cold_avg_latency_ms"] == 6000.0 and srv["warm_avg_latency_ms"] == 1280.0
    assert srv["thrash_multiplier"] == 4.69
    pair = _pair(report, seed["server_id"])
    assert pair["served_identity"] == 6 and pair["cold_rows"] == 1 and pair["warm_rows"] == 5

    # The router's own prefix telemetry agrees: five continuations, all grown, none rebuilt — the
    # ghost row would otherwise have made three of them look rebuilt.
    pg = srv["prefix_growth"]
    assert pg["continuations"] == 5 and pg["grown_turns"] == 5 and pg["rebuilt_turns"] == 0
    assert pg["growth_share"] == 1.0 and pg["rebuild_ttft_ms_per_kchar"] is None
    assert pg["continue_ttft_ms_per_kchar"] == 4.9

    # The gap row's 30,000 prompt tokens are not band evidence either: the 16-64k band is the six
    # served turns, and its ratio is over 127,500 prompt tokens, not 157,500.
    band = next(b for b in srv["size_bands"] if b["band"] == "16-64k")
    assert band["rows"] == 6 and band["cached_ratio"] == 0.804
    assert srv["thrash_regime"] == REGIME_NOT_SEEN and srv["thrash_regime_evidence"] == EVIDENCE_CACHED

    # And the floor sweep stops at the largest *served* chain (45,000), not at the 419,409 characters
    # a request that never arrived was fingerprinted at.
    assert [c["floor_chars"] for c in report["floor_calibration"]] == [4_096, 8_192, 16_384, 32_768]
    assert all(c["protected_events"] == 0 for c in report["floor_calibration"])
    assert report["recommended_floor_chars"] is None


def test_scope_hides_other_accounts_on_servers_the_viewer_does_not_own():
    seed = asyncio.run(_seed())
    report = _report(server_ids=[seed["hot_id"], seed["calm_id"]], user_id=seed["other_id"])

    # The other account owns neither server, so only its own single request is in scope —
    # the admin-owned server's whole conversation history stays hidden from it.
    assert report["overview"]["rows"] == 1
    assert report["overview"]["served_identity_rows"] == 0
    assert report["recommended_floor_chars"] is None
    assert "Nothing to decide" in report["verdict"]
    # The per-server view still lists the server (it saw the request), but with no
    # identified conversation turns there is nothing to contend: `no-contention`.
    assert all(s["identity_rows"] == 0 and s["verdict"] == "no-contention" for s in report["servers"])


def test_analytics_thrash_endpoint():
    seed = asyncio.run(_seed())
    with TestClient(app) as c:
        _login(c, seed["admin_name"], seed["admin_pass"])
        r = c.get("/admin/api/v1/analytics/thrash?window=24h")
        assert r.status_code == 200
        body = r.json()
        assert {
            "window_start", "verdict", "recommended_floor_chars", "enforce_ratio",
            "floor_calibration", "servers", "pairs", "overview",
        } <= set(body)
        hot = next((s for s in body["servers"] if s["server_id"] == seed["hot_id"]), None)
        assert hot is not None and hot["verdict"] == "enforce-candidate"
        calm = next((s for s in body["servers"] if s["server_id"] == seed["calm_id"]), None)
        assert calm is not None and calm["verdict"] == "do-not-enforce"


def test_mining_cli_renders_the_decision():
    seed = asyncio.run(_seed())
    report = asyncio.run(cli.run("24h", [seed["hot_id"], seed["calm_id"]]))
    text = cli.render_text(report)
    assert f"hot-{seed['suffix']}" in text and f"calm-{seed['suffix']}" in text
    assert "enforce-candidate" in text and "do-not-enforce" in text
    assert "Recommended residency floor: 4096" in text
    assert "cold prefill 114.0 ms/kchar" in text


# --------------------------------------------------------------------------- #
# The enforcement half (#439): what the acting path did, beside what the shadow predicted.


async def _seed_enforced() -> dict:
    """One machine enforcement was switched on, one it was never asked about (#439).

    `held` carries exactly what the acting path stamps: `residency_wait_ms` on every dispatch the
    gate considered — a real wait on the two rows it held, and 0 with the rule's name on the four
    it refused — plus the re-prefill each hold was buying, and the figure the price gate weighed and
    refused to pay for. `quiet` has the same shape with every
    residency column NULL, which is the state every un-enforced server is in today. The arithmetic
    is hand-computed below so a change in what the acting path writes shows up here rather than in
    someone's reading of a report.
    """
    await _ensure_tables()
    suffix = uuid.uuid4().hex[:8]
    factory = get_session_factory()
    async with factory() as s:
        admin = User(username=f"enf-admin-{suffix}", password_hash=hash_password("enfpass123"),
                     is_admin=True, is_active=True)
        s.add(admin)
        await s.commit()
        await s.refresh(admin)

        held = Server(owner_id=admin.id, name=f"held-{suffix}", connect_mode=ConnectMode.direct,
                      engine_url=DEAD_ENGINE, share_scope=ShareScope.owner, residency_enabled=True)
        quiet = Server(owner_id=admin.id, name=f"quiet-{suffix}", connect_mode=ConnectMode.direct,
                       engine_url=DEAD_ENGINE, share_scope=ShareScope.owner)
        s.add_all([held, quiet])
        await s.commit()
        await s.refresh(held)
        await s.refresh(quiet)

        def row(server: Server, conv: str, turn: int, *, wait: int | None,
                saved: int | None = None, declined: str | None = None) -> RequestLog:
            return RequestLog(
                user_id=admin.id, server_id=server.id, model_requested="big", model_resolved="big",
                status=200, conversation_id=conv, conv_turn_no=turn, conv_chain_chars=40_000,
                prompt_tokens=20_000, cached_tokens=0, ttft_ms=4_000, latency_ms=5_000,
                streamed=True, residency_wait_ms=wait, residency_saved_ms=saved,
                residency_declined_by=declined,
            )

        # Two holds that paid: 1800 ms and 900 ms of real waiting, buying 4700 and 2300 ms of
        # re-prefill. Then four arrivals the gate looked at and let through: two whose pair had a
        # resident below the size floor, one over the context window the engine reported, and one the
        # price gate refused — the last carrying the figure it weighed, which must not be counted as a
        # saving.
        held_row = row(held, "big", 1, wait=1_800, saved=4_700)
        declined_row = row(held, "priced", 1, wait=0, saved=1_200, declined=HOLD_DECLINED_PRICE)
        s.add(held_row)
        s.add(row(held, "big", 2, wait=900, saved=2_300))
        s.add(row(held, "small", 1, wait=0, declined=HOLD_DECLINED_RESIDENT_BELOW_FLOOR))
        s.add(row(held, "small", 2, wait=0, declined=HOLD_DECLINED_RESIDENT_BELOW_FLOOR))
        s.add(row(held, "huge", 1, wait=0, declined=HOLD_DECLINED_CAPACITY))
        s.add(declined_row)
        # The un-enforced machine: identical traffic, and the acting path never asked.
        s.add(row(quiet, "solo", 1, wait=None))
        s.add(row(quiet, "solo", 2, wait=None))

        await s.commit()
        await s.refresh(held_row)
        await s.refresh(declined_row)
        return {"held_id": held.id, "quiet_id": quiet.id, "suffix": suffix,
                "admin_name": admin.username, "admin_pass": "enfpass123",
                "held_row_id": held_row.id, "declined_row_id": declined_row.id}


def test_the_report_separates_what_enforcement_paid_from_what_the_shadow_predicted():
    seed = asyncio.run(_seed_enforced())
    report = _report([seed["held_id"], seed["quiet_id"]])
    enf = report["enforcement"]
    assert enf["evaluated_dispatches"] == 6, "only stamped rows are 'asked'"
    assert enf["holds"] == 2
    assert enf["wait_ms"] == 2_700 and enf["wait_max_ms"] == 1_800
    assert enf["wait_p50_ms"] == 1_350
    # Only the two holds that happened count as bought. The price gate's 1200 ms is reported
    # separately: it is what the rule declined to spend for, not a saving.
    assert enf["saved_ms"] == 7_000
    assert enf["saved_declined_ms"] == 1_200
    assert enf["declines"] == {HOLD_DECLINED_RESIDENT_BELOW_FLOOR: 2, HOLD_DECLINED_CAPACITY: 1,
                               HOLD_DECLINED_PRICE: 1}
    # Which machine this came from, so a fleet report is never a blended average (#439: the
    # economics differ by box, so the report has to name the box that was enforced).
    assert enf["servers"] == [f"held-{seed['suffix']}"]
    quiet = _server(report, seed["quiet_id"])
    assert quiet["enforcement"]["evaluated_dispatches"] == 0, "NULL means never asked, not declined"


def test_the_cli_prints_the_measured_half_only_where_it_ran():
    seed = asyncio.run(_seed_enforced())
    text = cli.render_text(_report([seed["held_id"], seed["quiet_id"]]))
    assert "Enforced residency (measured)" in text
    assert "waited 2700 ms (median 1350 ms, max 1800 ms) buying 7000 ms of warm prefix" in text
    assert "resident-below-floor (2)" in text and "over-capacity (1)" in text and "price (1)" in text
    assert "left 1200 ms of prefix unprotected" in text
    # Per server, so the fleet line can be traced to the one machine that paid it.
    assert "enforced residency: consulted on 6 dispatches" in text
    # The un-enforced machine contributes no line of its own — it is the control, not a zero.
    enf_lines = [ln for ln in text.splitlines() if ln.strip().startswith("enforced residency:")]
    assert len(enf_lines) == 1

    # And the whole block vanishes from an un-enforced fleet, which is what every deployment's
    # report looks like today: absence, not a misleading line of zeros.
    plain = asyncio.run(_seed())
    quiet_text = cli.render_text(_report([plain["hot_id"], plain["calm_id"]]))
    assert "enforced residency" not in quiet_text.lower()


async def _seed_split_waits() -> dict:
    """One machine whose rows carry #532's two wait columns in every shape the split allows.

    `held-again` is the dispatch the fleet award moved: 300 s imposed by the box it queued on, then 20 s
    more imposed by the box that gave it the slot. `granted` is the shape the old single column could not
    write — held once, by the box that granted, after a first hop that ran no residency and was therefore
    never asked, so its first term is NULL rather than 0. `free` was asked and owed nothing. This report's
    figure has always been what the caller really waited, so the report has to add the two, and a reader
    comparing the same machine before and after the split has to see the same seconds.
    """
    await _ensure_tables()
    suffix = uuid.uuid4().hex[:8]
    factory = get_session_factory()
    async with factory() as s:
        admin = User(username=f"split-admin-{suffix}", password_hash=hash_password("splitpass123"),
                     is_admin=True, is_active=True)
        s.add(admin)
        await s.commit()
        await s.refresh(admin)
        box = Server(owner_id=admin.id, name=f"split-box-{suffix}", connect_mode=ConnectMode.direct,
                     engine_url=DEAD_ENGINE, share_scope=ShareScope.owner, residency_enabled=True)
        s.add(box)
        await s.commit()
        await s.refresh(box)

        def row(conv: str, turn: int, *, first: int | None, reask: int | None,
                saved: int | None = None) -> RequestLog:
            return RequestLog(
                user_id=admin.id, server_id=box.id, model_requested="big", model_resolved="big",
                status=200, conversation_id=conv, conv_turn_no=turn, conv_chain_chars=40_000,
                prompt_tokens=20_000, cached_tokens=0, ttft_ms=4_000, latency_ms=5_000, streamed=True,
                residency_wait_ms=first, residency_reask_wait_ms=reask, residency_saved_ms=saved,
            )

        s.add(row("held-again", 1, first=300_000, reask=20_000, saved=6_000))
        s.add(row("granted", 1, first=None, reask=40_000, saved=1_500))
        s.add(row("free", 1, first=0, reask=None, saved=900))
        await s.commit()
        return {"box_id": box.id, "suffix": suffix}


def test_a_hold_split_across_two_asks_is_reported_as_the_wait_the_caller_paid():
    """#532: the split is the ledger's gain and this report's hazard — half-reported seconds look cheaper.

    `wait_ms` is the sum this report has always printed, so three rows that paid 320 s, 40 s and nothing
    have to come out at 360 s whatever column each term arrived in. A rollup that read only the first
    column would call the moved dispatch cheaper than it is and hide the re-priced half entirely, which is
    the reading this ticket exists to prevent.
    """
    seed = asyncio.run(_seed_split_waits())
    enf = _report([seed["box_id"]])["enforcement"]
    assert enf["evaluated_dispatches"] == 3, (
        f"{enf['evaluated_dispatches']} dispatches read as asked: a row whose only term is the re-ask is "
        "asked, not un-asked")
    assert enf["holds"] == 2
    assert enf["wait_ms"] == 360_000, (
        f"the fleet waited {enf['wait_ms']} ms according to this report, not the 360,000 ms its callers "
        "waited: one wait column read alone")
    assert enf["wait_max_ms"] == 320_000, (
        f"the longest hold reads {enf['wait_max_ms']} ms, which is one ask of a row that paid two")
    assert enf["saved_ms"] == 7_500


async def _seed_start_or_wait() -> dict:
    """#475's five columns, on a fleet whose trades are hand-countable.

    `starter` is the machine admissions chose — the one that could begin the request now — and it carries
    every trade row, because that is where the router writes them. `warmer` and `warmer2` are the warm
    boxes that were passed over: they have rows of their own, but no verdict on them, so a per-machine
    report can say "this machine was the one left idle-filling past" separately from "this machine paid a
    rebuild". `few` and `blind` exist to make the report's two refusals reachable: a share drawn from too
    few priced trades, and trades that were never priced at all.

    Every figure asserted below is computed by hand from the rows, so a change in what the instrument
    writes, or in which side of the trade the rollup reads, moves a number here rather than silently
    changing what an operator reads.
    """
    await _ensure_tables()
    suffix = uuid.uuid4().hex[:8]
    factory = get_session_factory()
    async with factory() as s:
        admin = User(username=f"sow-admin-{suffix}", password_hash=hash_password("sowpass12345"),
                     is_admin=True, is_active=True)
        s.add(admin)
        await s.commit()
        await s.refresh(admin)

        boxes = {}
        for name in ("starter", "warmer", "warmer2", "few", "blind"):
            srv = Server(owner_id=admin.id, name=f"{name}-{suffix}", connect_mode=ConnectMode.direct,
                         engine_url=DEAD_ENGINE, share_scope=ShareScope.owner)
            s.add(srv)
            await s.commit()
            await s.refresh(srv)
            boxes[name] = srv

        def trade(server: Server, spared: Server | None, *, wait: int | None, cost: int | None,
                  measured: bool | None, conv: str) -> RequestLog:
            """One admission, in the shape the acting path writes it.

            `verdict` is not hand-written here: `routing/warm_wait.observe` derives it from the two
            figures, which is what keeps this seed honest — a rollup test should not be able to pass
            against a ledger combination the router itself could never have produced.
            """
            obs = observe(spared_server_id=spared.id, wait_ms=wait, cost_ms=cost,
                          drain_measured=measured)
            return RequestLog(
                user_id=admin.id, server_id=server.id, model_requested="big", model_resolved="big",
                status=200, conversation_id=conv, conv_turn_no=1, conv_chain_chars=8_000,
                prompt_tokens=4_000, cached_tokens=0, ttft_ms=900, latency_ms=2_000, streamed=True,
                warm_wait_verdict=obs.verdict,
                warm_wait_spared_server_id=spared.id,
                warm_wait_ms=wait, warm_wait_cost_ms=cost, warm_wait_drain_measured=measured,
            )

        def plain(server: Server, conv: str) -> RequestLog:
            return RequestLog(
                user_id=admin.id, server_id=server.id, model_requested="big", model_resolved="big",
                status=200, conversation_id=conv, conv_turn_no=1, conv_chain_chars=8_000,
                prompt_tokens=4_000, cached_tokens=0, ttft_ms=900, latency_ms=2_000, streamed=True,
            )

        # `starter`: five priced trades (the minimum the share may be drawn from) and one unpriced.
        # waits 2,000 / 1,000 / 1,000 / 1,000 / 4,000 / 2,000 against rebuild prices 6,000 / 1,500 /
        # 900 / 500 / 3,000 / none → 2 wait-cheaper, 3 start-cheaper, 1 unpriced, and 3 of the six
        # waits are projections while 3 are #362's one-second floor.
        s.add_all([
            trade(boxes["starter"], boxes["warmer"], wait=2_000, cost=6_000, measured=True, conv="a"),
            trade(boxes["starter"], boxes["warmer"], wait=1_000, cost=1_500, measured=False, conv="b"),
            trade(boxes["starter"], boxes["warmer"], wait=1_000, cost=900, measured=False, conv="c"),
            trade(boxes["starter"], boxes["warmer"], wait=1_000, cost=500, measured=False, conv="d"),
            trade(boxes["starter"], boxes["warmer"], wait=4_000, cost=3_000, measured=True, conv="e"),
            trade(boxes["starter"], boxes["warmer2"], wait=2_000, cost=None, measured=True, conv="f"),
        ])
        # The warm boxes serve too — and none of their own rows carry a verdict, because on them the
        # order did not have to choose.
        s.add_all([plain(boxes["warmer"], "g"), plain(boxes["warmer"], "h"),
                   plain(boxes["warmer2"], "i")])
        # `few`: two priced trades only. The share is computable (0.5) and still must not be read. Each
        # conversation is unique here and everywhere above: a pair carrying two turns would start
        # contending, and a row counted as an interruption would change the thrash economics this seed is
        # also used beside.
        s.add_all([
            trade(boxes["few"], boxes["warmer"], wait=1_000, cost=1_500, measured=False, conv="j1"),
            trade(boxes["few"], boxes["warmer"], wait=1_000, cost=500, measured=False, conv="k1"),
        ])
        # `blind`: a trade with nothing to compare the wait against — and deliberately **no conversation
        # identity**, the shape a non-chat dispatch leaves. The instrument cannot price what it never
        # identified, and keeping this row outside the identity set is what proves the miner's fleet
        # figure is taken over every row rather than over the conversation subset: a rollup that quietly
        # narrowed itself to chat traffic would report a trade population the router never saw.
        s.add(trade(boxes["blind"], boxes["warmer"], wait=1_000, cost=None, measured=False, conv=None))
        await s.commit()
        return {"suffix": suffix, **{k: v.id for k, v in boxes.items()}}


def test_the_start_or_wait_share_is_drawn_over_priced_trades_only():
    """#475's ratio, and the two populations a share would otherwise silently merge.

    The headline claim is "waiting would have been cheaper on N of M trades". M is not the number of
    trades: an `unpriced` row is one where the rebuild had no price at all, so counting it as a trade
    the order won would be counting a question nobody answered. And the waits themselves are two kinds
    of figure — a projection from the spared box's own queue, and #362's one-second floor — which the
    rollup keeps split rather than averaged, because a majority taken mostly over floors is a majority
    against the shortest wait the estimate may claim.
    """
    seed = asyncio.run(_seed_start_or_wait())
    report = _report(server_ids=[seed["starter"], seed["warmer"]])
    sow = report["start_or_wait"]

    assert sow["trades"] == 6
    assert sow["verdicts"] == {"start-cheaper": 3, "wait-cheaper": 2, "unpriced": 1}
    assert sow["priced"] == 5 and sow["unpriced"] == 1
    # 2 of 5 *priced*, not 2 of 6: the unpriced trade is reported, not folded in.
    assert sow["wait_cheaper_share"] == 0.4
    assert sow["reading"] == "starting-cheaper-on-most"
    assert sow["drain_measured"] == 3 and sow["drain_floor"] == 3
    # Both wait populations, printed apart so a reader can see which kind a comparison was made against.
    assert sow["mean_wait_ms"] == 1_833        # 11,000 ms over all 6 trades, to whole milliseconds
    assert sow["mean_wait_ms_measured_drain"] == 2_666  # 8,000 ms over the 3 projections only
    assert sow["mean_cost_ms"] == 2_380        # 11,900 ms over the 5 priced rows

    # Fewer priced trades than the floor, and the reading refuses to name a majority even though the
    # share is a clean 0.5 — two rows are not a finding about a machine.
    few_blind = _report(server_ids=[seed["few"], seed["blind"]])
    few = _server(few_blind, seed["few"])
    assert few["start_or_wait"]["priced"] == 2
    assert few["start_or_wait"]["wait_cheaper_share"] == 0.5
    assert few["start_or_wait"]["reading"] == "too-few-trades", "a 2-row ratio must not read as a verdict"
    # A machine whose every trade was unpriced says so, rather than reporting a 0 % majority.
    blind = _server(few_blind, seed["blind"])
    assert blind["start_or_wait"]["trades"] == 1 and blind["start_or_wait"]["priced"] == 0
    assert blind["start_or_wait"]["reading"] == "no-priced-trade"


def test_a_machine_can_be_busy_and_still_be_the_one_left_warm():
    """The same columns read from the spared box's side (#475).

    Grouping rows by `server_id` puts every trade on the machine that was *chosen*, so per-machine
    numbers alone can never answer the question #475's balance half has to be argued from: how often
    was this box — the one holding the model — the box the fleet did not use. `passed_over` answers it,
    and splits the same way again by whether that box was passed over while someone was queued ahead of
    it (the case the rule was never priced for) or with nobody ahead (where passing it over is the
    order working as intended).
    """
    seed = asyncio.run(_seed_start_or_wait())
    report = _report(server_ids=[seed["starter"], seed["warmer"], seed["warmer2"]])

    warmer = _server(report, seed["warmer"])
    # None of this box's own rows carry a trade ...
    assert warmer["start_or_wait"]["trades"] == 0
    assert warmer["start_or_wait"]["reading"] == "not-measured"
    # ... and yet it is the box five of the six trades in scope were made against, one of them by
    # `few` and one by `blind`: the spared rows live on other machines' rows, which is exactly why this
    # half cannot be read off the per-machine rollup above.
    po = warmer["passed_over"]
    assert po["times"] == 5
    assert po["drain_measured"] == 2 and po["drain_floor"] == 3
    assert po["mean_wait_ms"] == 1_800          # 9,000 ms over 5
    assert po["mean_wait_ms_measured_drain"] == 3_000  # 2 projections: 2,000 and 4,000
    # The other warm box was passed over once, on the unpriced trade.
    warmer2 = _server(report, seed["warmer2"])
    assert warmer2["passed_over"] == {"times": 1, "drain_measured": 1, "drain_floor": 0,
                                      "mean_wait_ms": 2_000, "mean_wait_ms_measured_drain": 2_000}


def test_the_cli_prints_the_trade_even_where_it_was_never_offered():
    """Absence has to be printed, not left out: a fleet that never had to choose and a build predating
    the instrument are different facts, and a missing line cannot tell them apart (#66)."""
    seed = asyncio.run(_seed_start_or_wait())
    text = cli.render_text(_report(server_ids=[seed["starter"], seed["warmer"], seed["warmer2"],
                                               seed["few"], seed["blind"]]))
    assert "Start now or wait (#475):" in text
    # 9 trades fleet-wide (6 + 2 + 1), 7 of them priced: wait-cheaper on 3.
    assert "9 admissions passed a warm box over" in text
    assert "7 priced: waiting would have been cheaper on 0.429" in text
    assert "waits read 3 projected" in text and "6 at the 1 s floor" in text
    assert "rebuild price mean 1,985 ms" in text or "rebuild price mean 1985 ms" in text
    # Per machine, both sides: what this box paid to be chosen, and how often it was the warmth unused.
    assert "start now or wait: starting-cheaper-on-most" in text
    assert "left warm and unused: passed over 8 time(s)" in text
    assert "(2 while someone was queued ahead, mean 3000 ms; 6 with nobody ahead, at the 1 s floor)" in text

    quiet = cli.render_text(_report(server_ids=[seed["warmer"], seed["warmer2"]]))
    assert "Start now or wait (#475): not-measured | 0 admissions passed a warm box over" in quiet
    # The two refusals get their own sentences, because a bare `too-few-trades` reads like a fault.
    few_text = cli.render_text(_report(server_ids=[seed["few"]]))
    assert "Start now or wait (#475): too-few-trades" in few_text
    assert "the share needs 5 before it says anything" in few_text


def test_a_request_page_says_what_a_hold_cost_and_what_refused_one():
    """The row-level half of #439, on the page someone opens when a request was slow.

    The aggregate report answers "is this machine worth enforcing". This answers the question a
    reader brings to one strange request: *did the router hold me, and for what*. Both answers come
    from the same three columns, and the page has to distinguish the held row from the row the rule
    looked at and refused — otherwise "residency is on" and "residency held nothing" are the same
    sentence to whoever has to decide whether to leave it on.
    """
    seed = asyncio.run(_seed_enforced())
    with TestClient(app) as c:
        _login(c, seed["admin_name"], seed["admin_pass"])

        held = c.get(f"/requests/{seed['held_row_id']}")
        assert held.status_code == 200
        assert "Held for residency" in held.text
        assert "1,800" in held.text  # nsep-separated, the same reader every other figure uses
        assert "buying about 4.7 s" in held.text

        refused = c.get(f"/requests/{seed['declined_row_id']}")
        assert refused.status_code == 200
        assert "Hold declined by" in refused.text
        assert HOLD_DECLINED_PRICE in refused.text
