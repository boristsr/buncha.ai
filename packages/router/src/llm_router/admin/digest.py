"""The routing digest as plain text (#408).

`monitor/analytics.routing_digest` computes the numbers; this renders them as the block an operator
copies out of the page and pastes to whoever can read it — the maintainer's stated reader for the
Coolify deployment is a chat window with an agent at the other end, not a dashboard. So the renderer is
text-first rather than HTML-first, and the page shows this same text in a `<pre>` with the existing
copy button (#281) over it: what a viewer sees, what the clipboard gets, and what `/digest.txt`
serves are one string, so a number cannot differ between the three.

Three rules the layout follows:

* **ASCII only, fixed columns.** The block survives a terminal, a phone, a ticket comment, and a diff.
  Em dashes and non-breaking spaces do not.
* **Human units for durations** — `33s`, `6.7m` — because the questions are "how long did people
  actually wait" and "how long is a swap", and `queue_wait_p99_ms: 33146` makes a reader do arithmetic
  they did not ask to do. Counts stay as counts.
* **Zero is distinguished from not-measured.** #66's rule, and it matters most here: `pin displacement
  evaluated 0` is what a shadow with its switch off looks like, and a reader who sees
  `displaced 0` alone would conclude the fleet has no displacement problem. Each verdict line therefore
  leads with how many rows the shadow actually judged.
"""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

# Section headers in reading order. The order is the order a queue is read in: how much traffic, what
# refused it, how long the waits ran, what the shadows thought, and finally which machine and which
# name it was all about.
_NOT_MEASURED = "not measured (switch off, or nothing in the window matched)"


def _count(value: Any) -> str:
    """An integer with thousands separators, or an em-free dash when there is nothing to say."""
    if value is None:
        return "-"
    return f"{int(value):,}"


def _dur(ms: Any) -> str:
    """A duration in the unit that reads without arithmetic: 456ms, 4.6s, 6.7m, 1.2h.

    Chosen per value rather than per column, so a table of waits is easy to scan; the unit is always
    written next to the number, so a reader never has to infer it from the column.
    """
    if ms is None:
        return "-"
    value = float(ms)
    if value < 1_000:
        return f"{int(value)}ms"
    if value < 60_000:
        return f"{value / 1000:.1f}s"
    if value < 3_600_000:
        return f"{value / 60_000:.1f}m"
    return f"{value / 3_600_000:.1f}h"


def _stamp(value: Any) -> str:
    """A ledger timestamp as `MM-DD HH:MM:SS`, UTC, which is what the ledger stores it as (§11)."""
    if value is None:
        return "-"
    if isinstance(value, datetime):
        moment = value if value.tzinfo else value.replace(tzinfo=UTC)
        return moment.astimezone(UTC).strftime("%m-%d %H:%M:%S")
    return str(value)


def _rate(part: int, whole: int) -> str:
    """A share as a percentage, or `none` rather than `0 %` when there was no denominator."""
    if not whole:
        return "none"
    return f"{100.0 * part / whole:.1f} %"


def _verdict_line(label: str, block: dict[str, Any], verdicts: dict[str, Any]) -> str:
    """`label  judged N rows: v1 n1, v2 n2 …`, with the vocabulary's own order kept."""
    evaluated = block.get("evaluated", 0)
    if not evaluated:
        return f"{label}  {_NOT_MEASURED}"
    parts = ", ".join(f"{name} {_count(count)}" for name, count in verdicts.items())
    extra = ""
    if block.get("unrecognised"):
        extra = f", (+{_count(block['unrecognised'])} unrecognised)"
    return f"{label}  judged {_count(evaluated)} rows: {parts}{extra}"


def _name(value: Any, limit: int) -> str:
    """A server or model name cut to fit the column, with the cut made visible.

    Truncating silently would put two different models in one line of a block someone reads as counts,
    which is worse than a shorter name: the whole point of the per-model table is telling names apart.
    """
    text = str(value) if value is not None else "-"
    if len(text) <= limit:
        return text
    return text[:limit - 3] + "..."


def digest_text(
    digest: dict[str, Any], *, period: str, switches: dict[str, bool] | None = None,
) -> str:
    """Render one window's digest as the plain-text block the operator copies.

    `period` is the page's own label for the range, so the block says which window it describes without
    the reader having to remember what they clicked — the single most important property of a thing
    pasted into a chat three hours later. `switches` names the shadow settings this router is running
    with, because "the eviction shadow judged 0 rows" and "the eviction shadow is off" are the same
    number, and only one of them is a fact about the fleet.
    """
    totals = digest["totals"]
    lines: list[str] = []
    width = 78

    def rule(char: str = "-") -> str:
        return char * width

    lines.append(f"ROUTING DIGEST - {period}")
    lines.append(rule("="))
    lines.append("")

    def labelled(label: str, value: str) -> str:
        """One `label  value` line, so the labels in a section line up without anyone counting spaces."""
        return f"  {label:<16}{value}"

    # --- traffic. The six classes are the router's own vocabulary (#125, #234, #322) and each is a
    # different question: faults ask about engines, refusals about capacity, abandonments about clients.
    lines.append("TRAFFIC")
    lines.append(labelled("requests", f"{_count(totals['requests']):>10}"
                                     f"    served {_count(totals['served'])}"
                                     f"    streamed {_count(totals['streamed'])}"))
    lines.append(labelled("failed", f"{_count(totals['failed']):>10}"
                                    f"    faults {_count(totals['faults'])}"
                                    f" ({_rate(totals['faults'], totals['requests'])})"))
    lines.append(labelled("refusals", f"{_count(totals['refusals']):>10}"
                                      f"    route gaps {_count(totals['unsupported'])}"
                                      f"    callers gone {_count(totals['abandoned'])}"))
    lines.append(labelled("tokens in", f"{_count(totals['prompt_tokens']):>10}"
                                       f"    cached {_count(totals['cached_tokens'])}"
                                       f"    out {_count(totals['completion_tokens'])}"))
    if totals["requests"]:
        lines.append(labelled("cache reuse",
                              f"{_rate(totals['cached_tokens'], totals['prompt_tokens'])}"
                              " of prompt tokens"))
    lines.append(labelled("first row", f"{_stamp(totals['first_ts'])}"
                                      f"   last row {_stamp(totals['last_ts'])} UTC"))
    if not totals["requests"]:
        lines.append("")
        lines.append("  No requests in this window. Everything below is therefore 'not measured',")
        lines.append("  not 'nothing happened': an empty ledger answers none of these questions.")
        lines.append("")
        return "\n".join(lines)

    # --- refusals, by class. Split from the engine errors on purpose: a null-server row is the router
    # deciding not to dispatch (#133), so its class is a statement about capacity or policy, and the
    # count of models it touched says whether one name is starved or the fleet is short overall.
    if digest["refusals"]:
        lines.append("")
        lines.append("REFUSALS - answered by the router, no engine chosen")
        for row in digest["refusals"]:
            lines.append(f"  {row['error_class']:<22} {_count(row['count']):>10}  {row['statuses']:<6}"
                         f"  {row['models']} model(s)  last {_stamp(row['last_ts'])}")
    if digest["engine_errors"]:
        lines.append("")
        lines.append("ENGINE ERRORS - an engine was asked and answered badly")
        for row in digest["engine_errors"]:
            lines.append(f"  {row['error_class']:<22} {_count(row['count']):>10}  {row['statuses']:<6}"
                         f"  {row['models']} model(s)  last {_stamp(row['last_ts'])}")

    # --- the queue wait. Two populations, because a refusal's wait is the ceiling it was refused at
    # rather than a distribution anyone could tune, and reading them together would make every deep
    # bucket look like a scheduling failure when it is one fixed timeout repeated.
    wait = digest["queue_wait"]
    lines.append("")
    lines.append("QUEUE WAIT")
    for key, label in (("all", "every row"), ("served", "served"), ("refused", "refused")):
        block = wait[key]
        if not block["rows"]:
            lines.append(f"  {label:<10}  no rows waited")
            continue
        quantiles = (f"p50 {_dur(block['p50_ms'])}  p90 {_dur(block['p90_ms'])}"
                     f"  p99 {_dur(block['p99_ms'])}" if block.get("p50_ms") is not None else
                     f"avg {_dur(block['avg_ms'])}")
        lines.append(f"  {label:<10}  {_count(block['rows']):>10} rows  {quantiles}"
                     f"  max {_dur(block['max_ms'])}")
    lines.append("  where the waits land (served / refused inside each bucket):")
    for bucket in wait["buckets"]:
        bar = "#" * min(40, bucket["count"] * 40 // max(1, max(b["count"] for b in wait["buckets"])))
        lines.append(f"    {bucket['bucket']:<10} {_count(bucket['count']):>10}"
                     f"  served {_count(bucket['served']):>10}  refused {_count(bucket['refused']):>10}  {bar}")

    # --- the warm gate's load window: what a swap actually costs this fleet, which is the number #411
    # wants from live traffic and #381 needs before it can ship a lease ceiling.
    load = digest["load_windows"]
    lines.append("")
    lines.append("LOAD WINDOWS - warm gate on served rows")
    gated, loads = load["gated"], load["loads"]
    if not gated["rows"]:
        lines.append("  no warm gate ran in this window (no single-model dispatch, or none measured)")
    else:
        lines.append(f"  gate ran on {_count(gated['rows'])} rows; {_count(loads['rows'])} of them paid a load"
                     f" ({_rate(loads['rows'], gated['rows'])})")
        if loads["rows"]:
            lines.append(f"  a load cost  p50 {_dur(loads['p50_ms'])}  p90 {_dur(loads['p90_ms'])}"
                         f"  p99 {_dur(loads['p99_ms'])}  max {_dur(loads['max_ms'])}"
                         f"  avg {_dur(loads['avg_ms'])}")
            for bucket in load["buckets"]:
                lines.append(f"    {bucket['bucket']:<10} {_count(bucket['count']):>10}")
        else:
            lines.append("  every gated row found its model already resident: no swap to price")

    # --- the shadows. This is the section #381, #393 and #355 will be tuned from, and the only section
    # where "0" and "off" are different answers, so the switch states are printed beside it.
    lines.append("")
    lines.append("SHADOW VERDICTS - recorded only, nothing here changed a routing decision")
    if switches:
        lines.append("  switches: " + ", ".join(
            f"{name} {'on' if value else 'off'}" for name, value in switches.items()))
    verdicts = digest["verdicts"]
    lines.append("  " + _verdict_line("shared backlog (#315/#393) ", verdicts["backlog"],
                                      verdicts["backlog"]["verdicts"]))
    idle = verdicts["backlog"]["idle_fill"]
    if idle["rows"]:
        lines.append(f"      the passed-over rows waited {_dur(idle['avg_wait_ms'])} on average; the"
                     f" waiter preferred over them had waited {_dur(idle['avg_alt_wait_ms'])}")
        lines.append(f"      candidates that machine could have served: avg {idle['avg_alt_count']},"
                     f" max {_count(idle['max_alt_count'])}")
    startability = verdicts["backlog"].get("startability") or {}
    if startability:
        lines.append("      what the machine could have done with the preferred model (#397):")
        for verdict, states in sorted(startability.items()):
            parts = ", ".join(f"{state} {_count(count)}" for state, count in sorted(states.items()))
            lines.append(f"        {verdict or 'no verdict':<14} {parts}")
    lines.append("  " + _verdict_line("pin displacement (#352) ", verdicts["flip"],
                                      verdicts["flip"]["verdicts"]))
    lines.append("  " + _verdict_line("eviction worth it (#344)  ", verdicts["evict"],
                                      verdicts["evict"]["verdicts"]))
    conv = verdicts["conversation"]
    if conv["rows"]:
        lines.append(f"  conversations     judged {_count(conv['shadow_evaluated'])} rows"
                     f" over {_count(conv['conversations'])} conversations"
                     f" ({_count(conv['chained_rows'])} chained turns, max turn {conv['max_turn']})")
        lines.append(f"      a hold would have covered {_count(conv['shadow_eligible'])} of them,"
                     f" saving {_dur(conv['saved_ms'])} of re-prefill at a mean hold of"
                     f" {_dur(conv['avg_hold_ms'])}; {_count(conv['interrupts'])} interruptions")
    else:
        lines.append("  conversations     no conversation identity in this window"
                     " (no chat traffic, or the telemetry is off)")

    # --- per machine and per name. A fleet average hides the one machine doing all the swapping, and
    # a per-server table cannot see a refusal at all, since a refusal chose no server (#133).
    if digest["per_server"]:
        lines.append("")
        lines.append("PER SERVER - waits, swaps and shadow verdicts this window")
        lines.append(f"  {'server':<24} {'req':>9} {'served':>9} {'faults':>8} {'gone':>6}"
                     f" {'swaps':>7} {'swapped':>9} {'wait avg':>9} {'wait max':>9}")
        for row in digest["per_server"]:
            name = _name(row["server_name"] or f"#{row['server_id']}", 24)
            lines.append(f"  {name:<24} {_count(row['requests']):>9} {_count(row['served']):>9}"
                         f" {_count(row['faults']):>8} {_count(row['abandoned']):>6}"
                         f" {_count(row['swaps']):>7} {_dur(row['swap_ms']):>9}"
                         f" {_dur(row['avg_wait_ms']):>9} {_dur(row['max_wait_ms']):>9}")
            extra = []
            if row["backlog_cross_server"]:
                extra.append(f"cross-server {row['backlog_cross_server']}")
            if row["backlog_idle_fill"]:
                extra.append(f"idle-fill {row['backlog_idle_fill']}")
            if row["pin_displaced"]:
                extra.append(f"pin displaced {row['pin_displaced']}")
            if row["evict_worth_it"]:
                extra.append(f"evict worth it {row['evict_worth_it']}")
            if extra:
                lines.append(f"      {'':<24} " + ", ".join(extra))
    if digest["per_model"]:
        lines.append("")
        lines.append("PER MODEL - the names the clients asked for, refusals included")
        for row in digest["per_model"]:
            lines.append(f"  {_name(row['model'], 44):<44} {_count(row['requests']):>9}"
                         f"  served {_count(row['served']):>9}  faults {_count(row['faults']):>7}"
                         f"  refused {_count(row['refusals']):>8}  gone {_count(row['abandoned']):>5}"
                         f"  swaps {_count(row['swaps']):>6}  max wait {_dur(row['max_wait_ms'])}")
    lines.append("")
    lines.append(rule())
    lines.append("Counts are computed by the database over the window above; the router's own pre-warm")
    lines.append("loads (#334) are excluded. No prompt or completion text is stored or shown (section 11).")
    return "\n".join(lines)
