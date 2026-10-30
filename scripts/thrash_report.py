"""Conversation-thrash mining CLI (#165 Phase 2a): read the residency decision from the DB.

Mines the Phase-1 conversation-identity telemetry straight out of the router's SQLite
database — no running router needed, no engine traffic. It answers the three questions
the #165 design puts before any enforcement: is conversation interleaving actually
costing anything on a given server, how much does a cold re-prefill cost there, and at
what conversation size does holding a warm conversation become worth the wait it adds
(the floor is *calibrated*, never preset blind, §6).

    python -m scripts.thrash_report                       # last 24h, text report
    python -m scripts.thrash_report --window 7d --json    # machine-readable
    python -m scripts.thrash_report --data-dir ~/router-data --server box-anon

SQLite in WAL mode supports concurrent readers, so this can run against a live router's
database without disturbing it. The same numbers are on the admin API as
``GET /admin/api/v1/analytics/thrash``.

Design record: #165 consolidated body (§3 cost-gating, §6 calibration, §8 Phase-2 acceptance).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
from datetime import datetime, timedelta

from sqlmodel import select

from llm_router.db import dispose_engine, get_session_factory
from llm_router.models import Server, utcnow
from llm_router.monitor import thrash
from llm_router.monitor.thrash import thrash_report

_WINDOW_HOURS = {"1h": 1, "24h": 24, "7d": 168, "30d": 720}


def _since(window: str) -> datetime:
    """Same look-back grammar as the analytics API: named windows or raw hours, clamped.

    Anchored on ``utcnow()`` because RequestLog stamps are naive UTC (#155) — a local-time
    clock would shift the window by the machine's offset and silently drop recent traffic.
    """
    hours = _WINDOW_HOURS.get(window)
    if hours is None:
        try:
            hours = int(window)
        except (TypeError, ValueError):
            hours = 24
    return utcnow() - timedelta(hours=max(1, min(hours, 720)))


async def _resolve_servers(names: list[str]) -> list[int]:
    """Map ``--server`` values (ids or names) to server ids."""
    ids: list[int] = []
    factory = get_session_factory()
    async with factory() as session:
        for value in names:
            if value.isdigit():
                ids.append(int(value))
                continue
            row: Server | None = (
                await session.exec(select(Server).where(Server.name == value))
            ).first()
            if row is None:
                raise SystemExit(f"no server named {value}")
            ids.append(row.id)
    return ids


async def run(window: str, server_ids: list[int] | None) -> dict:
    factory = get_session_factory()
    async with factory() as session:
        return await thrash_report(session, since=_since(window), server_ids=server_ids)


def _fmt(value: object, suffix: str = "") -> str:
    return "—" if value is None else f"{value}{suffix}"


def render_text(report: dict) -> str:
    lines: list[str] = []
    ov = report["overview"]
    lines.append(f"# Conversation thrash report — window since {report['window_start']}")
    lines.append(
        f"rows {ov['rows']} | identity rows {ov['served_identity_rows']} | "
        f"conversations {ov['conversations']} | servers {ov['servers']} | "
        f"engine load windows {ov['warm_gate_ms']} ms "
        f"({ov['swap_ms_on_interruptions']} ms of them on interruptions)"
    )
    lines.append("")
    lines.append(f"Verdict: {report['verdict']}")
    if report["recommended_floor_chars"] is not None:
        lines.append(
            f"Recommended residency floor: {report['recommended_floor_chars']} canonical chars "
            f"(avoided re-prefill and model swap must beat the added hold wait by "
            f"{report['enforce_ratio']}x)"
        )
    lines.append("")

    sh = report["shadow"]
    lines.append(
        f"Shadow residency: {sh['verdict']} | {sh['evaluated_dispatches']} dispatches evaluated, "
        f"{sh['holds']} would have been held | avoided re-prefill {_fmt(sh['saved_ms'], ' ms')} vs "
        f"extra wait {_fmt(sh['added_delay_ms'], ' ms')}"
        f"{'' if sh['saved_over_added'] is None else f' = {sh['saved_over_added']}x'}"
    )
    if sh["verdict"] == "not-evaluated":
        lines.append(
            "  (Shadow mode is off, so enforcement's value is unmeasured. Turn conv_shadow_enabled "
            "on for a while: it changes nothing and shows what residency scheduling would have done.)"
        )

    calib = report["floor_calibration"]
    if calib:
        lines.append("Residency-floor calibration (per conversation size, all servers):")
        lines.append(f"{'floor chars':>12} {'eligible':>9} {'protected':>10} "
                     f"{'avoided ms':>11} {'of which swap':>14} {'added ms':>10} {'ratio':>7}")
        for c in calib:
            lines.append(
                f"{c['floor_chars']:>12} {_fmt(c['eligible_share']):>9} "
                f"{c['protected_events']:>10} {c['avoided_ms']:>11} {c['swap_ms']:>14} "
                f"{c['added_wait_ms']:>10} {_fmt(c['ratio']):>7}"
            )
        lines.append("")

    servers = report["servers"]
    if servers:
        lines.append("Per server:")
        for s in servers:
            lines.append(
                f"  {s['server_name'] or s['server_id']}: {s['verdict']} / recommend "
                f"{s['recommendation']} | "
                f"identity rows {s['identity_rows']}, conversations {s['conversations']}, "
                f"interruptions {s['interruptions']} ({s['evidenced_events']} with waste evidence)"
            )
            lines.append(
                f"    avoided {_fmt(s['avoided_ms'], ' ms')}"
                f" (re-prefill {_fmt(s['reprefill_ms'], ' ms')}"
                f" + model swap {_fmt(s['swap_ms'], ' ms')})"
                f" vs added {_fmt(s['added_wait_ms'], ' ms')}"
                f" = {_fmt(s['avoided_over_added'], 'x')} | "
                f"cold {_fmt(s['cold_avg_latency_ms'], ' ms')} vs warm "
                f"{_fmt(s['warm_avg_latency_ms'], ' ms')} = {_fmt(s['thrash_multiplier'], 'x')} | "
                f"cold prefill {_fmt(s['cold_prefill_ms_per_kchar'], ' ms/kchar')} | "
                f"load windows {s['gate_ms']} ms"
                f"{'' if s['single_model_mode'] else ' (not single-model: no swaps to price)'}"
            )
            bands = "  ".join(
                f"{b['band']} {b['rows']}r cache {_fmt(b['cached_ratio'])}" for b in s["size_bands"]
            )
            regime = s["thrash_regime"]
            lines.append(
                f"    cached ratio by prompt size: {bands} | thrash regime: {regime}"
                f"{'' if regime != thrash.REGIME_UNMEASURED else ' — no cached-count rows in this window'}"
            )
            sh = s["shadow"]
            lines.append(
                f"    shadow residency: {sh['verdict']} | evaluated {sh['evaluated_dispatches']}"
                f" dispatches, would hold {sh['holds']} times | saved {_fmt(sh['saved_ms'], ' ms')}"
                f" vs extra wait {_fmt(sh['added_delay_ms'], ' ms')}"
                f" (observed queue {_fmt(sh['observed_queue_ms'], ' ms')})"
            )
            if sh["top_protected"]:
                lines.append("      would protect: " + ", ".join(
                    f"{p['interrupt_id'][:12]} ({p['holds']}x, {_fmt(p['saved_ms'], ' ms')})"
                    for p in sh["top_protected"]
                ))
        lines.append("")

    pairs = [p for p in report["pairs"] if p["served_identity"]][:10]
    if pairs:
        lines.append("Busiest (server, model) pairs:")
        for p in pairs:
            lines.append(
                f"  {p['server_name'] or p['server_id']} / {p['model']}: "
                f"{p['served_identity']} identity rows, {p['conversations']} conversations, "
                f"{p['cold_rows']} cold / {p['warm_rows']} warm, "
                f"thrash {_fmt(p['thrash_multiplier'], 'x')}, "
                f"{len(p['interruptions'])} interruptions"
                f" ({p['swap_ms']} ms of model swap on them)"
                f"{'' if p['single_model_mode'] else ' (single-model off: no swaps to price)'}"
            )
        lines.append("")

    lines.append(
        "Reading the verdicts: 'enforce-candidate' means re-prefill and model-swap waste on this "
        "server is large enough that residency scheduling would have paid for itself at the "
        "recommended floor. 'do-not-enforce' means conversations contend but the waste never "
        "outweighs the hold wait. 'no-contention' means conversations never interrupted each other "
        "here, so the feature has nothing to do. Enable it server-by-server, not fleet-wide (§3)."
    )
    lines.append(
        "Reading the swap column: 'model swap' is the warm-gate load window (#211) the returning "
        "conversation paid to get its model back onto a single-model engine, read from that row's "
        "warm_gate_ms rather than estimated. A server with single-model mode off never runs the gate, "
        "so its zeros mean 'no swap to price', not 'swaps are cheap'. 'engine load windows' counts "
        "every load in the window, interrupted conversation or not — the seconds that were invisible "
        "in the ledger before #211."
    )
    lines.append(
        "Reading the shadow: it replays the same traffic through the residency rule without "
        "delaying anything, so 'saved ms' is re-prefill enforcement would have avoided and "
        "'extra wait' is the hold beyond the queue wait those requests already paid. "
        "'worth-enforcing' means the saving beats the extra wait by the enforce ratio; the "
        "per-server recommendation says enforce only where that agrees with the measured "
        "history. Shadow off means the counterfactual is simply unmeasured."
    )
    lines.append(
        "Reading the regime line: 'seen' means a large-prompt band stayed mostly uncached — §3's"
        " collapse signature, the condition for residency windows to be worth switching on at all."
        " 'not-seen' means those bands were measured and cached well. 'unmeasured' means neither:"
        " the window holds too few rows that carry a cached count to say anything, which is what an"
        " engine answers on a door where it reports no cache field at all. Treat it as a gap in the"
        " evidence, not as a healthy cache (#210)."
    )
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="thrash_report",
        description="Mine conversation-thrash economics and the residency-floor calibration "
                    "from the router's request log (#165 Phase 2a).",
    )
    parser.add_argument("--window", default="24h", help="1h | 24h | 7d | 30d | hours (default 24h)")
    parser.add_argument("--server", action="append", default=[],
                        help="restrict to a server, by id or name (repeatable)")
    parser.add_argument("--data-dir", help="router data directory containing llm_router.db")
    parser.add_argument("--json", action="store_true", help="emit the raw report as JSON")
    args = parser.parse_args()

    if args.data_dir:
        os.environ["LLM_ROUTER_DATA_DIR"] = os.path.abspath(args.data_dir)

    async def _go() -> str:
        try:
            server_ids = await _resolve_servers(args.server) or None
            report = await run(args.window, server_ids)
        finally:
            await dispose_engine()
        return json.dumps(report, indent=2) if args.json else render_text(report)

    print(asyncio.run(_go()))


if __name__ == "__main__":
    main()
