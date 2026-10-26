"""Thrash analytics (#165 Phase 2a): mining the conversation-identity rows.

`thrash_report` turns Phase-1 telemetry into the numbers the residency scheduler's
cost-gating needs (§3) and the residency-floor calibration that must be measured rather
than guessed (§6). This suite seeds two servers with a hand-computed turn sequence:

- a *thrashing* server: a large conversation is repeatedly interrupted by a short one and
  returns with a cold-prefill spike, so the re-prefill waste dwarfs one drain turn of the
  protected conversation -> `enforce-candidate`, waste-evidenced interruptions, a large
  prompt band that stays mostly uncached, and a recommended floor at the ladder's bottom;
- a *benign* server: conversations interleave but resume warm (no spike, large prompts
  cache well) -> `do-not-enforce`, no evidenced waste, no thrash regime.

It also checks the exclusion rules (refusal and failed rows, rows with no conversation
identity), the scoping, the REST surface, and the mining CLI's rendering.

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

from llm_router.db import get_engine, get_session_factory  # noqa: E402
from llm_router.main import app  # noqa: E402
from llm_router.models import (  # noqa: E402
    ConnectMode,
    RequestLog,
    Server,
    ShareScope,
    User,
    utcnow,
)
from llm_router.monitor.thrash import thrash_report  # noqa: E402
from llm_router.security import hash_password  # noqa: E402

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
    assert hot["thrash_regime_seen"] is True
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
    assert calm["thrash_regime_seen"] is False
    mid = next(b for b in calm["size_bands"] if b["band"] == "4-16k")
    assert mid["rows"] == 6 and mid["cached_ratio"] == 0.656

    # The thrashing server ranks first by waste.
    assert [s["server_id"] for s in report["servers"]] == [seed["hot_id"], seed["calm_id"]]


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
