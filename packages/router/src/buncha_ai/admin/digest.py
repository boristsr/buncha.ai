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


def human_ms(ms: Any) -> str:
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


def _rate_per_kchar(value: Any) -> str:
    """A prefill cost as `N ms/kchar`, the unit #381 and #411 both price a lost prefix in.

    The number is printed with its unit because the digest is read as a block of text, not as a table
    with headers: `2031` on its own is neither a duration nor a rate until someone counts columns.
    """
    if value is None:
        return "-"
    return f"{float(value):,.1f} ms/kchar"


def _tps(value: Any) -> str:
    """A token rate with its unit, or a dash when the run never got a generation window to divide by."""
    if value is None:
        return "-"
    return f"{float(value):,.1f} tok/s"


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


def _append_lease_lines(
    lines: list[str], lease: dict[str, Any], per_server: list[dict[str, Any]]
) -> None:
    """#381 Phase 1's rotation lease, in the three lines its ceiling will eventually be chosen from.

    The verdict line above counts which way the rule leaned; it cannot say what a ceiling would be
    worth, and that is the whole reason the phase exists. So three more, in the order the arithmetic
    needs them:

    * the **ping-pong intervals**. On a `rotation` row `shadow_lease_age_ms` is not "how long has this
      machine been on one model" but the interval between the swap that let the wanted model go and the
      swap being asked for now — the same record read twice, which is why the row needs no extra
      column. Its quantiles are the population a ceiling has to sit above to break the ping-pong, and
      the machine names underneath say whether that population is one bad box or the whole fleet.
    * what a **hold** costs and what it saves: the mean remainder of the quiet period the delayed caller
      waits, against the waiting on that machine the hold protects. A ceiling is only worth having if
      the second number is the bigger one.
    * what a **hand-over** costs, which is the same two numbers on the other side and the reason both
      are printed rather than one: a rule that holds every machine forever is as expensive as one that
      never holds, and the ledger cannot tell those fleets apart from its held count alone.

    Absent figures stay absent: a window with no `rotation` row says the fleet did not ping-pong, which
    is a measurement and not a gap (#66), and a lease with nothing evaluated is already covered by the
    verdict line's `not measured`.
    """
    if not lease.get("evaluated"):
        return
    age = lease["rotation_age"]
    if age["rows"]:
        lines.append(
            f"      asked back to what its last swap dropped: interval p50 {human_ms(age['p50_ms'])},"
            f" p90 {human_ms(age['p90_ms'])}, p99 {human_ms(age['p99_ms'])},"
            f" max {human_ms(age['max_ms'])} over {_count(age['rows'])} rows")
    else:
        lines.append("      no machine was asked straight back to what its last swap dropped")
    if lease["held_rows"]:
        lines.append(
            f"      holds ({_count(lease['held_rows'])} rows) left a caller a mean"
            f" {human_ms(lease['hold_left']['avg_ms'])} of quiet period to run out"
            f" (max {human_ms(lease['max_hold_left_ms'])}), protecting a mean"
            f" {human_ms(lease['wait_spent']['avg_ms'])} of this machine's waiting on the model they"
            f" declined ({_count(lease['held_waiters'])} waiting)")
    if lease["granted_rows"]:
        lines.append(
            f"      hand-overs ({_count(lease['granted_rows'])} rows) cost the model being pushed out a"
            f" mean {human_ms(lease['granted_wait_ms'] / lease['granted_rows'])} of waiting"
            f" ({_count(lease['granted_waiters'])} waiting)")
    rotating = [row for row in per_server if row.get("lease_rotation")]
    if rotating:
        lines.append("      asked straight back, by machine (held / rotation / worst interval):")
        for row in sorted(rotating, key=lambda r: -r["lease_rotation"])[:5]:
            label = _name(row["server_name"] or f"#{row['server_id']}", 24)
            lines.append(f"        {label:<24} {_count(row['lease_held']):>7}"
                         f" {_count(row['lease_rotation']):>8}   {human_ms(row['max_rotation_age_ms'])}")


def _measured_lines(measured: list[dict[str, Any]] | None) -> list[str]:
    """The `MEASURED` block (#413), as its own function because it is the one section the digest cannot
    skip when the ledger is empty.

    Every other section is a reading of traffic, so a window with no requests has nothing to say and
    says so. Benchmarks are not: a press happened because someone asked, and its figures are facts about
    the machine rather than about the traffic — which is precisely the case #413 exists for, a model
    nobody routes to. Skipping the block because the ledger was empty would hide the only measured
    numbers a quiet machine has.

    Deliberately never merged with the load windows above. Those are what traffic happened to pay, at
    whatever depth the queue was and with whatever was resident; these are what one machine said when it
    was asked a fixed job with nothing waiting. The two answer different questions and an average of them
    answers neither — which is why `observed_load_ms` is printed *beside* the measured figure on each run
    rather than replacing it. A run that did not finish is printed with its note, because "the engine
    answered 500" and "nobody ever asked" are the two facts a reader needs to tell apart here (#66).
    """
    lines: list[str] = []
    lines.append("")
    lines.append("MEASURED - on-demand benchmarks (#413), asked rather than observed")
    if not measured:
        lines.append("  no benchmark has been asked for in this window, so none of the costs below")
        lines.append("  (or #381's lease ceiling, or #411's calibration) has a measured figure")
        lines.append("  press *Benchmark* on a server card, or POST /admin/api/v1/servers/{id}/benchmark")
        return lines

    lines.append(f"  {len(measured)} run(s), newest first. Each was asked with the machine held and")
    lines.append("  nothing waiting, which is what makes them *measured* and not the observed load")
    lines.append("  windows above. They are printed separately and never averaged with them.")
    for m in measured:
        job = f"{_count(m['prompt_chars'])} chars"
        if m["output_tokens"]:
            job += f" -> {m['output_tokens']} tok"
        lines.append("")
        lines.append(f"  {m['server']}  {m['model']}   {_stamp(m['at'])}   job {job}")
        start = m["start_state"] or "unknown"
        observed = human_ms(m["observed_load_ms"])
        lines.append(f"    before: {start:<12} observed load from traffic {observed}")
        lines.append(f"    first answer {human_ms(m['first_answer_ms']):<10} resident answer"
                     f" {human_ms(m['resident_answer_ms'])}")
        # #417: a run that cannot show the model was resident when it started measured no prefill rate, so
        # the line names the start it had instead of leaving a bare dash to be interpreted.
        rate = _rate_per_kchar(m["prefill_ms_per_kchar"])
        if m["prefill_ms_per_kchar"] is None and m["first_answer_ms"] is not None:
            rate = f"not measured ({start} start)"
        lines.append(f"    prefill {rate:<12} discarded prefill {human_ms(m['discarded_prefill_ms'])}")
        lines.append(f"    decode {_tps(m['decode_tps']):<12} generation window"
                     f" {human_ms(m['generate_ms'])}")
        if not m["ok"]:
            detail = f"status {m['status']}" if m["status"] is not None else "engine never answered"
            lines.append(f"    INCOMPLETE ({detail}): {m['note']}")
    return lines


def _registry_lines(registry: dict[str, Any]) -> list[str]:
    """What the conversation identity registry holds, and what it has forgotten (#442).

    These are **process** figures, not window figures: the registry is in-memory and its eviction
    counters started at zero when this router started. So the block says which of the two it is, and
    prints them beside the window's conversation lines rather than blending them in — dividing a
    lifetime counter by a window's row count is exactly the arithmetic that would be wrong here.

    The split inside each line is the point of #442. That ticket found a chain restarting at turn 1
    while carrying 26 known prefix blocks, and the ledger shows that shape identically for both of
    its causes: an identity that **expired** (expected, and the right thing to forget, since its
    engine cache has gone with it) and an identity the defensive ceiling took while the caller was
    still mid-chain (churn the fleet pays for and could act on by raising the ceiling). The ledger
    cannot tell them apart at all; the registry can, and nobody read its numbers before this.

    `0 at the cap` is printed rather than omitted. It is the measurement that closes a whole class of
    explanation for the churn above, and a silent line would read as "not recorded" (#66).

    `residency spares` is #629's half of the same block: what the registry is not allowed to forget
    because a residency claim is defending it, and how many chains came back at their own turn instead
    of restarting at turn 1. The line is omitted while nothing is claimed and nothing has been recalled,
    since a router running with residency telemetry off has neither to report; inside it, a ceiling that
    was never asked who to spare prints `not wired` rather than a zero that would read as "no claims".
    """
    if not registry["lookups"]:
        # Never asked is not the same measurement as asked and kept (#66). A router running with the
        # telemetry off, or one that has only seen keyless traffic (which is not instrumented, #208),
        # has an empty registry and an eviction count of zero for a reason that has nothing to do
        # with the ceilings, and printing the verdict line below would attribute the zero correctly
        # by accident only half the time.
        return ["      identity registry   not measured: this router process has never been asked"]
    lines = [
        f"      identity registry   {_count(registry['convs'])} of {_count(registry['max_convs'])}"
        f" conversations, {_count(registry['nodes'])} of {_count(registry['max_nodes'])} nodes,"
        f" {_count(registry['lookups'])} lookups",
        f"      since this router started  conversations: {_count(registry['convs_expired'])}"
        f" expired, {_count(registry['convs_capped'])} at the cap",
        f"                                   nodes:         {_count(registry['nodes_expired'])}"
        f" expired, {_count(registry['nodes_capped'])} at the cap",
    ]
    # #629 moved the ceiling rule: a conversation under a live residency claim cannot be evicted, and a
    # chain whose identity the ceiling did take can resume at its own turn instead of restarting at 1.
    # Both are invisible in the ledger, and both decide whether the line above is a fleet problem, so
    # the state is printed with it: what cannot be forgotten now, and what the second rule brought back.
    if registry["convs_held"] or registry["convs_recalled"] or registry["recalls"]:
        held = _count(registry["convs_held"]) if registry["hold_wired"] else "not wired"
        over = f", {registry['convs_held_over_cap']} past the ceiling" if registry["convs_held_over_cap"] else ""
        lines.append(
            f"      residency spares      {held} conversations the ceilings cannot take{over},"
            f" {_count(registry['convs_recalled'])} chains resumed after a ceiling eviction"
            f" ({_count(registry['recalls'])} still recallable)")
    if registry["convs_capped"] or registry["nodes_capped"]:
        lines.append("      ^ warm chains the ceiling took: this churn is the fleet's, not the caller's")
    else:
        lines.append("      nothing was taken at the cap: the identity changes above are the callers' own")
    return lines


def digest_text(
    digest: dict[str, Any], *, period: str, switches: dict[str, bool] | None = None,
    measured: list[dict[str, Any]] | None = None, registry: dict[str, Any] | None = None,
    note: str | None = None,
) -> str:
    """Render one window's digest as the plain-text block the operator copies.

    `period` is the page's own label for the range, so the block says which window it describes without
    the reader having to remember what they clicked — the single most important property of a thing
    pasted into a chat three hours later. `switches` names the shadow settings this router is running
    with, because "the eviction shadow judged 0 rows" and "the eviction shadow is off" are the same
    number, and only one of them is a fact about the fleet.

    `measured` is this window's on-demand benchmark runs (#413), as `routing.benchmark.measured_facts`
    returns them. It is a *parameter* rather than a key of `digest` because the two come from different
    tables with different meanings — traffic on one side, deliberate measurement on the other — and a
    caller who forgets it gets a digest that says so out loud rather than one that silently omits the
    half an operator might be reading the page for.

    `note` is a filter the page could not honour (#771): it prints under the heading, so a block quoted
    from this page carries the same caveat the operator saw on it.
    """
    totals = digest["totals"]
    lines: list[str] = []
    width = 78

    def rule(char: str = "-") -> str:
        return char * width

    lines.append(f"ROUTING DIGEST - {period}")
    lines.append(rule("="))
    if note:
        # #771: the block says when the window it names is the page's default rather than what the URL
        # asked for. It is the same sentence the page flashes, and it belongs here because the block is
        # the artefact that leaves this page — pasted into a ticket, quoted in a chat — and a heading
        # that names a window the numbers do not describe is the silent substitution #229 refuses.
        lines.append(f"  note: {note}")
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
        # #786: the two denominators are different populations, so the line says which share it is twice
        # rather than once. `cached_tokens` is a sum over rows whose engine published a cache counter;
        # `prompt_tokens` is every row, so the first percentage is the fleet blend and the second is what
        # the reporting engines actually achieved. A window with no reporting engine says `not measured`:
        # this fleet's LM Studio boxes (#437) publish nothing, and printing `0.0 %` for them would turn
        # "no counter" into "no cache hits", which is the misreading `analytics.html`'s own column header
        # was written to prevent.
        reporting = totals["cache_reporting_prompt_tokens"]
        if reporting:
            lines.append(labelled("cache reuse",
                                  f"{_rate(totals['cached_tokens'], totals['prompt_tokens'])}"
                                  " of prompt tokens"))
            lines.append(f"{'':18}{_rate(totals['cached_tokens'], reporting)} of the "
                         f"{_rate(reporting, totals['prompt_tokens'])} whose engine reported a cache count")
        else:
            lines.append(labelled("cache reuse",
                                  "not measured - no engine published a cache count in this window"))
    lines.append(labelled("first row", f"{_stamp(totals['first_ts'])}"
                                      f"   last row {_stamp(totals['last_ts'])} UTC"))
    if not totals["requests"]:
        lines.append("")
        lines.append("  No requests in this window. Everything read from the ledger below is therefore")
        lines.append("  'not measured', not 'nothing happened': an empty ledger answers none of these")
        lines.append("  questions. The measured block is different in kind — those figures came from a")
        lines.append("  press, not from traffic, so an empty ledger does not silence them.")
        lines.extend(_measured_lines(measured))
        lines.append("")
        return "\n".join(lines)

    # --- refusals, by class. Split from the engine errors on purpose: an `_ADMISSION_ROWS` row is the
    # router deciding not to dispatch (#133), so its class is a statement about capacity or policy, and
    # the count of models it touched says whether one name is starved or the fleet is short overall. §9's
    # estimate row is answered by the router too, but it is a 200 the caller won, so it is not in this
    # block: the heading counts callers turned away, and #831 ruled that way.
    if digest["refusals"]:
        lines.append("")
        lines.append("REFUSALS - answered by the router, no engine chosen")
        for row in digest["refusals"]:
            lines.append(f"  {row['error_class']:<22} {_count(row['count']):>10}  {row['statuses']:<6}"
                         f"  {row['models']} model(s)  last {_stamp(row['last_ts'])}")
        # #642: which depth rule answered the `queue_full` rows above. One class answers both bounds
        # (#393 comment 13464), so a line naming them is the difference between "add capacity" and
        # "lift that key's `waiting_bound`" — and it is printed whenever either bound spoke, including
        # the rows a router wrote before it recorded the difference, which are neither answer.
        bounds = digest.get("queue_bounds") or {}
        if bounds.get("fleet") or bounds.get("per_key") or bounds.get("unrecorded"):
            said = (f"fleet depth {_count(bounds.get('fleet'))}"
                    f"   this key's share {_count(bounds.get('per_key'))}")
            if bounds.get("unrecorded"):
                said += f"   not recorded {_count(bounds['unrecorded'])}"
            lines.append(f"  {'queue_full by bound':<22} {said}")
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
        quantiles = (f"p50 {human_ms(block['p50_ms'])}  p90 {human_ms(block['p90_ms'])}"
                     f"  p99 {human_ms(block['p99_ms'])}" if block.get("p50_ms") is not None else
                     f"avg {human_ms(block['avg_ms'])}")
        lines.append(f"  {label:<10}  {_count(block['rows']):>10} rows  {quantiles}"
                     f"  max {human_ms(block['max_ms'])}")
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
            lines.append(f"  a load cost  p50 {human_ms(loads['p50_ms'])}  p90 {human_ms(loads['p90_ms'])}"
                         f"  p99 {human_ms(loads['p99_ms'])}  max {human_ms(loads['max_ms'])}"
                         f"  avg {human_ms(loads['avg_ms'])}")
            for bucket in load["buckets"]:
                lines.append(f"    {bucket['bucket']:<10} {_count(bucket['count']):>10}")
        else:
            lines.append("  every gated row found its model already resident: no swap to price")

    # --- measured costs (#413). Its own function, and its own block: see `_measured_lines`.
    lines.extend(_measured_lines(measured))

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
        lines.append(f"      the passed-over rows waited {human_ms(idle['avg_wait_ms'])} on average; the"
                     f" waiter preferred over them had waited {human_ms(idle['avg_alt_wait_ms'])}")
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
    lines.append("  " + _verdict_line("rotation lease (#381)      ", verdicts["lease"],
                                      verdicts["lease"]["verdicts"]))
    _append_lease_lines(lines, verdicts["lease"], digest["per_server"])
    # #475: SPEC-Q2's blind spot, in the two lines that let a no-shell deployment answer it. The verdict
    # counts are the headline — how many admissions paid a start instead of waiting one turn, and of those
    # how many paid more than the wait would have cost — and the split underneath is what keeps the ratio
    # honest: a wait figure is either a projection from that machine's own queue and measured turn time, or
    # the one-second floor the router answers with when nobody is queued ahead of it. A `wait-cheaper`
    # count taken mostly over floors is a count of comparisons against the shortest wait the estimate may
    # claim, which is why the two populations are printed rather than averaged together.
    warm_wait = verdicts["warm_wait"]
    lines.append("  " + _verdict_line("start now or wait (#475)   ", warm_wait,
                                      warm_wait["verdicts"]))
    if warm_wait["evaluated"]:
        lines.append(
            f"      waits read {human_ms(warm_wait['mean_wait_ms'])} mean"
            f" ({_count(warm_wait['drain_measured'])} projected"
            f" at {human_ms(warm_wait['mean_wait_ms_measured_drain'])},"
            f" {_count(warm_wait['drain_floor'])} at the 1 s floor);"
            f" rebuild price {human_ms(warm_wait['mean_cost_ms'])} mean")
    conv = verdicts["conversation"]
    if conv["rows"]:
        lines.append(f"  conversations     judged {_count(conv['shadow_evaluated'])} rows"
                     f" over {_count(conv['conversations'])} conversations"
                     f" ({_count(conv['chained_rows'])} chained turns, max turn {conv['max_turn']})")
        lines.append(f"      a hold would have covered {_count(conv['shadow_eligible'])} of them,"
                     f" saving {human_ms(conv['saved_ms'])} of re-prefill at a mean hold of"
                     f" {human_ms(conv['avg_hold_ms'])}; {_count(conv['interrupts'])} interruptions")
    else:
        lines.append("  conversations     no conversation identity in this window"
                     " (no chat traffic, or the telemetry is off)")
    # #442: the registry's own state, printed under the conversation lines because that is where a
    # reader asks "why did a chain that was 26 blocks deep restart at turn 1?". It is a process
    # figure beside window figures, and labelled as such on every line.
    if registry is not None:
        lines.extend(_registry_lines(registry))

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
                         f" {_count(row['swaps']):>7} {human_ms(row['swap_ms']):>9}"
                         f" {human_ms(row['avg_wait_ms']):>9} {human_ms(row['max_wait_ms']):>9}")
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
                         f"  swaps {_count(row['swaps']):>6}  max wait {human_ms(row['max_wait_ms'])}")
    lines.append("")
    lines.append(rule())
    lines.append("Counts are computed by the database over the window above; the router's own pre-warm")
    lines.append("loads (#334) are excluded. No prompt or completion text is stored or shown (section 11).")
    return "\n".join(lines)
