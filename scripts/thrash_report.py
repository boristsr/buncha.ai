"""Conversation-thrash mining CLI (#165 Phase 2a): read the residency decision from the DB.

Mines the Phase-1 conversation-identity telemetry straight out of the router's SQLite
database — no running router needed, no engine traffic. It answers the questions the #165
design puts before any enforcement: is conversation interleaving actually costing anything
on a given server, how much does a cold re-prefill cost there, at what conversation size
does holding a warm conversation become worth the wait it adds (the floor is *calibrated*,
never preset blind, §6), and is the cache in the collapse regime §3 requires before
protection windows can pay at all. That last one is read from the engine's own cached ratio
where a row reports one and from the router's conversation telemetry where it does not —
the two paths are named on every server line, because they are not the same kind of fact
(#210).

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

from buncha_ai.db import dispose_engine, get_session_factory
from buncha_ai.models import Server, utcnow
from buncha_ai.monitor import analytics, thrash
from buncha_ai.monitor.thrash import thrash_report


def _since(window: str) -> datetime:
    """Same look-back grammar as the analytics API, and the same answer when the value names none.

    The grammar is one function (#463) so that a reader moving between this CLI and
    ``GET /admin/api/v1/analytics/thrash`` is not learning that one accepts ``--window 6h`` and the
    other answers 24 h for it. Anchored on ``utcnow()`` because RequestLog stamps are naive UTC
    (#155) — a local-time clock would shift the window by the machine's offset and silently drop
    recent traffic.
    """
    try:
        hours = analytics.parse_window_hours(window)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    return utcnow() - timedelta(hours=hours)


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


def _evidence_label(evidence: str | None) -> str:
    """Name the path that decided the regime, in wording that keeps the two apart (#210).

    An engine-reported cached count and a prefix growth the router inferred from its own telemetry
    are not the same kind of fact, so a reader who sees only `seen` cannot tell whether an engine
    confessed to a cold cache or the router concluded it from turn shapes.
    """
    if evidence == thrash.EVIDENCE_CACHED:
        return "engine-reported cached ratio"
    if evidence == thrash.EVIDENCE_PREFIX:
        return "router-derived prefix growth"
    return "neither path had evidence"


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

    # #475: SPEC-Q2's blind spot, priced over the scope. Printed unconditionally rather than only where
    # trades exist, because "the order never had to be weighed here" and "the build predates the
    # instrument" are both facts about this fleet, and a missing line is the one reading that is wrong.
    sow = report["start_or_wait"]
    lines.append(
        f"Start now or wait (#475): {sow['reading']} | {sow['trades']} admissions passed a warm box over"
        f" ({', '.join(f'{v} {n}' for v, n in sow['verdicts'].items())})"
        f" | {sow['priced']} priced: waiting would have been cheaper on {sow['wait_cheaper_share']}"
        f" | waits read {sow['drain_measured']} projected"
        f" (mean {_fmt(sow['mean_wait_ms_measured_drain'], ' ms')})"
        f" / {sow['drain_floor']} at the 1 s floor"
        f" | rebuild price mean {_fmt(sow['mean_cost_ms'], ' ms')}"
    )
    if sow["priced"] and sow["priced"] < sow["min_trades"]:
        lines.append(
            f"  (Only {sow['priced']} priced trade(s): the share needs {sow['min_trades']} before it says"
            " anything about this fleet, so the reading stays `too-few-trades`.)"
        )
    elif sow["trades"] and sow["drain_floor"] and not sow["drain_measured"]:
        lines.append(
            "  (Every wait here is #362's one-second floor — no passed-over box had anyone queued ahead"
            " of it — so `wait-cheaper` means 'cheaper than a second', not 'cheaper than the turn in"
            " flight'. The ratio is a direction-finder until the fleet is loaded enough to project.)"
        )

    # #439: the acting half, printed beside the shadow rather than instead of it. A machine with
    # enforcement off reports 0 evaluated and no line, so an A/B reads as one fleet report where the
    # enforced box states what it paid and the others state only what was predicted for them.
    enf = report.get("enforcement") or {}
    if enf.get("evaluated_dispatches"):
        declines = enf.get("declines") or {}
        on = ", ".join(enf.get("servers") or []) or "?"
        lines.append(
            f"Enforced residency (measured): consulted on {enf['evaluated_dispatches']} dispatches"
            f" on {on}, held {enf['holds']} | callers waited {_fmt(enf['wait_ms'], ' ms')} "
            f"(median {_fmt(enf['wait_p50_ms'], ' ms')}, max {_fmt(enf['wait_max_ms'], ' ms')}) "
            f"buying {_fmt(enf['saved_ms'], ' ms')} of warm prefix"
        )
        if declines:
            refused = "    holds refused by rule: " + ", ".join(
                f"{rule} ({n})" for rule, n in sorted(declines.items(), key=lambda kv: -kv[1])
            )
            if enf.get("saved_declined_ms"):
                refused += (f" — the refusals left {_fmt(enf['saved_declined_ms'], ' ms')} of prefix"
                            " unprotected (figures the rule weighed and declined to pay for)")
            lines.append(refused)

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
            engine = s["engine_type"]
            lines.append(
                f"  {s['server_name'] or s['server_id']}"
                f"{'' if engine is None else f' [{engine}]'}: {s['verdict']} / recommend "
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
            lines.append(
                f"    cached ratio by prompt size: {bands} | thrash regime: {s['thrash_regime']}"
                f" | evidence: {_evidence_label(s['thrash_regime_evidence'])}"
            )
            pg = s["prefix_growth"]
            if pg["continuations"]:
                # Printed on every server that continued a conversation, not only on the ones the
                # fallback decided: the growth numbers are what a reader checks the cached ratio
                # against, and on a blind server they are the only regime evidence there is.
                decided = (
                    " — this decided the regime"
                    if s["thrash_regime_evidence"] == thrash.EVIDENCE_PREFIX else ""
                )
                lines.append(
                    f"    prefix growth: {pg['continuations']} continuation turns,"
                    f" {_fmt(pg['grown_turns'])} grew to residency size"
                    f" ({_fmt(pg['growth_share'])} of continuations),"
                    f" {_fmt(pg['rebuilt_turns'])} rebuilt"
                    f" ({_fmt(pg['interrupted_same_size_turns'])} of them at the size they left,"
                    f" {pg['rebuilt_chars']} chars of prefix re-paid)"
                    f" | TTFT per kchar on rebuilt returns"
                    f" {_fmt(pg['rebuild_ttft_ms_per_kchar'], ' ms')}"
                    f" vs continued {_fmt(pg['continue_ttft_ms_per_kchar'], ' ms')}"
                    f" = {_fmt(pg['rebuild_over_continue'], 'x')}{decided}"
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
            enf = s.get("enforcement") or {}
            if enf.get("evaluated_dispatches"):
                # Only printed where the rule was actually consulted, so a fleet A/B reads as the
                # one machine that paid, against the ones that only predicted. `declines` is the
                # answer to "I switched it on and nothing happened": below the floor, over the
                # context window, the horizon elapsed, or refused on price.
                lines.append(
                    f"    enforced residency: consulted on {enf['evaluated_dispatches']} dispatches,"
                    f" held {enf['holds']} times | callers waited {_fmt(enf['wait_ms'], ' ms')}"
                    f" (median {_fmt(enf['wait_p50_ms'], ' ms')}, max {_fmt(enf['wait_max_ms'], ' ms')})"
                    f" buying {_fmt(enf['saved_ms'], ' ms')} of warm prefix"
                )
                if enf["declines"]:
                    refused = "      holds refused by rule: " + ", ".join(
                        f"{rule} ({n})" for rule, n in sorted(
                            enf["declines"].items(), key=lambda kv: -kv[1])
                    )
                    if enf.get("saved_declined_ms"):
                        refused += (f" — left {_fmt(enf['saved_declined_ms'], ' ms')} of prefix"
                                    " unprotected")
                    lines.append(refused)
            sow = s.get("start_or_wait") or {}
            if sow.get("trades"):
                # Only printed where a trade really was recorded, so a server that never had the shape
                # does not spend a line saying so; the scope line above already carries the fleet figure.
                lines.append(
                    f"    start now or wait: {sow['reading']} | this machine got the request while a warm"
                    f" box was passed over {sow['trades']} time(s)"
                    f" ({', '.join(f'{v} {n}' for v, n in sow['verdicts'].items())})"
                    f" | waits {sow['drain_measured']} projected"
                    f" / {sow['drain_floor']} at the 1 s floor"
                    f" | rebuild price mean {_fmt(sow['mean_cost_ms'], ' ms')}"
                )
            po = s.get("passed_over") or {}
            if po.get("times"):
                # The other side of the same row set: this box held the model and was not chosen. The two
                # figures read against each other — a machine paid for in rebuilds elsewhere while its
                # own warmth went unused is where #475's balance question actually bites.
                lines.append(
                    f"    left warm and unused: passed over {po['times']} time(s)"
                    f" ({po['drain_measured']} while someone was queued ahead,"
                    f" mean {_fmt(po['mean_wait_ms_measured_drain'], ' ms')}"
                    f"; {po['drain_floor']} with nobody ahead, at the 1 s floor)"
                )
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
        "Reading the regime line: 'seen' is §3's collapse signature — a large-prompt band that stayed"
        " mostly uncached, or residency-sized conversation prefixes being re-paid for after an"
        " interruption on a set of conversations that keeps growing. That is the condition for residency"
        " windows to be worth switching on at"
        " all. 'not-seen' means the evidence was read and the cache is holding. 'unmeasured' means"
        " neither path had anything to say: too few rows carried a cached count and too few turns"
        " continued a conversation. Treat that as a gap in the evidence, not as a healthy cache (#210)."
    )
    lines.append(
        "Reading the evidence tag: the cached ratio is the engine's own number and outranks everything"
        " else, so prefix growth never overrides it. Prefix growth is the fallback for the doors where an"
        " engine reports no cache field — LM Studio answers cache_read_input_tokens on the Messages door"
        " and input_tokens_details.cached_tokens on the Responses door and nothing on Chat Completions,"
        " which is where most of its traffic arrives — and it reads the router's own conversation"
        " telemetry instead: a residency-sized prefix that keeps being interrupted has to be re-run"
        " whether or not the conversation grew, because a return at the size it left re-pays for all of"
        " it (#621), while the conversations around it still have to be getting longer for the pair of"
        " halves to mean collapse. The TTFT-per-kchar pair is a supporting number only — what such a turn"
        " cost per thousand characters when something had interrupted it against one that had not —"
        " printed so a reader can see the rebuild really was a cold prefill, and it never decides the"
        " verdict. The [engine] tag names the family the server was"
        " fingerprinted as; it is a label, not a grouping, so a mixed fleet reads as mixed and the"
        " verdict stays per server (#210)."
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
    parser.add_argument("--data-dir", help="router data directory containing buncha_ai.db")
    parser.add_argument("--json", action="store_true", help="emit the raw report as JSON")
    args = parser.parse_args()

    if args.data_dir:
        os.environ["BUNCHA_AI_DATA_DIR"] = os.path.abspath(args.data_dir)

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
