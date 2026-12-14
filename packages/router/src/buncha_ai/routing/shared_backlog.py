"""Shared-backlog shadow (#315): what one fleet-wide queue would have dispatched.

The maintainer's target design, recorded on #315 on 2026-11-02: **one queue of waiting requests,
dispatched to servers as they become available** — a machine coming online, finishing a request,
changing model, gaining a slot — and a freed slot goes to the best-ranked waiter that machine can
actually serve. Today the router has the opposite shape: a waiter is bound to the machine it happened
to ask first, and the four mechanisms that decide "which waiters may take this slot" are all special
cases of that binding — the machine-local candidate set, SPEC-P1's owner rung (#494), #98's same-model
gate, and #154's same-family preference at the drain point.

This module computes the counterfactual and decides nothing. It runs inside the dispatcher at each
freed slot, beside the waiter the per-server queue actually chose, and the difference rides the
request-log row. Nothing sleeps, reorders, or moves a client, so a deployment with the shadow on
routes byte-identically to the same deployment with it off — the same phase discipline #165's
Phase-2b residency shadow (#165), #352's displacement shadow, and #344's eviction shadow use, and for
the same reason: #315 is the highest-risk refactor in the router, 21 test files assert today's queue
behaviour, and the acceptance bar is *"no rank's wait grows past today's equivalent"* — a claim that
can only be made from rows a live fleet produced.

What the counterfactual keeps, and what it drops
------------------------------------------------
The shared backlog keeps everything today's dispatcher knows about the **machine**, because that part
of #315's design does not change: #98's model gate (a single-model host busy on X can only take a
waiter for X) and #103's probe window (a model mid-load admits nothing). Those are capability facts —
"can this machine serve this waiter's model right now" — so the shadow applies them too, and which
models are admissible at all can never show up as a difference between the two picks.

It drops the four things that are queue-shape rather than capability, which is exactly what #315
reverses:

* **per-server heap locality** — a waiter may be served by any machine its allowed-server rule permits,
  not only the one it queued on;
* **SPEC-P1's owner rung** (#494), which lifts a request one rung on its own server and becomes plain
  rank in a global queue;
* **#98's batch order** between the models already in flight on a busy host (`current_model` first);
* **#154's same-family preference**, a preference rather than a capability.

The order is therefore plain global `(rank, enqueue_time, seq)` (§6.1, with #208's keyless tier below
it) with no owner rung, no batch order, and no family preference. Every verdict below names *which* of
those four removals made the two picks differ, so the evidence separates the four policy questions
instead of blending them into one "the queue disagrees" count.

One limit, stated rather than assumed
------------------------------------
"Can serve right now" has three axes (#305): the origin mounts the route (#197, #233), the model can
do the request shape (#64), and the model is resident or loadable (#103's load state). The dispatcher
knows the first two because eligibility already ruled them out before anything queued, and it knows
#98/#103's admission constraints. It **still decides nothing with the third**: engine-side load state
lives in `routing/warmth`, and the scheduler must not reach into it.

What #397 changes is that the third axis can now be **reported**. `routing/startability` mirrors
warmth's residency facts into the scheduler, so a verdict carries `backlog_alt_startable` — whether this
machine could have *begun* the model it is being said to have deserved the slot for. That is the
difference between a locality verdict meaning "a better-ranked waiter was reachable here by rule" and
meaning "this slot went unused while a request that could have run here sat elsewhere", and until #397 the
two were indistinguishable in the ledger. It is recorded and never filtered on: hiding the un-startable
cases would make rows taken before #397 unreadable next to rows taken after, and the whole point of the
shadow is that today's routing is untouched by it.

#397 and #497 together changed what this module **is for**. #497 made the award itself fleet-wide, so the
counterfactual and the dispatcher now search one population under one allowed-machine rule, and the two
verdicts that named a queue in the wrong place — `cross_server`, `idle_fill` — lost the cause they were
named for. What the shadow still measures is the disagreement the design *keeps*: SPEC-P1's owner rung,
#98's in-flight batch and #154's family preference, each a rule today applies and the counterfactual drops.
A row is therefore no longer evidence for building the dispatch — it is the live readout of an award that
is already shipped.

The two verdicts did not stop being written, though, and #606 is why: the screen the pops apply that this
planner did not ask was a residency hold owed to the machine being asked (#473 item 1). A caller parked
paying one stays in the fleet's line, so the counterfactual kept naming it, and every freed slot the
dispatcher chose not to hold for longer than one turn booked `idle_fill` on the row of the caller it was
deliberately waiting for. `router.example` measured 343 such rows in 24 h, 342 of them naming a model resident on
the very machine — that is, naming the residency pair, not a slot that went unused. So a window showing
either verdict now says one of two things: it reaches back before #497, or it reaches back before #606,
and without build provenance on the row (#605) it cannot say which. `scripts/queue_guard.py` SPEC-Q1
reports both readings rather than asserting one.

#345's volunteer act is the caller that would *decide* with it, and it is sequenced behind #397 for
exactly that reason.
"""
from __future__ import annotations

from dataclasses import dataclass

# The six answers this planner gives, stored as `RequestLog.backlog_verdict`. Each names the rule
# whose removal made the two picks differ, so a row says *why* the shared backlog disagrees with the
# per-server queue rather than only that it does. NULL means this planner asked no question: the
# switch is off, nobody was waiting anywhere in the fleet when the slot freed, a waiter enqueued with
# no allowed-server rule (an unknown rule is not a rule that excludes — #66), or the request took a
# slot without ever queueing.
VERDICT_SAME = "same"
"""The shared backlog would have handed the slot to this very request: today's queue and one global
queue agree. This is the baseline case, and the row that makes "no regression" measurable at all —
without it a report cannot tell "the shadow ran and found nothing" from "the shadow never ran"."""
VERDICT_OWNER_PASS = "owner_pass"
"""The ladder's owner rung, seen from the ledger. Today's winner holds the account that owns this
machine while a global queue would have put another waiter first, and since the counterfactual ranks on
plain rank with no ownership in it at all, this row is the ladder's one-rung lift visible as a
difference: the winner sits on the rung above the alternative's, which is what #386's ruling 2 asked
for, rather than the absolute pass §6.2 used to give the owner. `backlog_alt_rank` on the row says
whether the other waiter beat it on rank or only on arrival."""
VERDICT_BATCH = "batch"
"""#98's same-model batch: the host was busy on a model and handed the freed slot to a waiter for that
model, ahead of a better-ranked waiter for another model it also holds in flight. Removing the batch
would let two models interleave on an engine that churns — and can kill in-flight requests — when they
do, so this verdict is the price of that generalisation, counted apart from #154's family preference."""
VERDICT_AFFINITY = "affinity"
"""#154's same-family preference at the drain point deferred the shared backlog's pick. This is the
churn-vs-fairness trade: a JIT engine reloads per family switch, so removing the preference would
stop starving a family and start paying a reload on every alternation."""
VERDICT_CROSS_SERVER = "cross_server"
"""Neither of the above: the shared backlog preferred a waiter that is sitting in **another machine's**
queue, purely because it ranks better or arrived earlier. **No producer since #497**: the award is
fleet-wide, so today's dispatcher searches the same population the counterfactual does
(`ServerScheduler._may_award`) and picks the same waiter. What went on producing it until #606 was the
other half of the residency stand: a rival won the turn this machine was holding for a parked caller, and
the row blamed queue shape for a wait the machine chose. The name stays in the vocabulary because the
ledger column holds it for rows written before either change, and a window that shows it is a window that
reaches back past #497 or past #606. `scripts/queue_guard.py`'s SPEC-Q1 check reports the share of such rows
and what they carry, and leaves which cut-off a row fell on to its hint (#526): the ledger cannot say which
build wrote a row until #605 gives it provenance, and a guard that claims history is a gap read as an excuse."""
VERDICT_IDLE_FILL = "idle_fill"
"""The machine freed a slot that its own queue could not fill while the shared backlog held a waiter
allowed on this machine that could have taken it. Recorded on the *missed* waiter's row, because there is
no winner row to carry it. **No producer since #497**: the only way a pop now returns nothing is a
capability rule (#98's gate, #103's probe window, #400's quiet period), and #315's counterfactual applies
those same rules through `ServerScheduler._may_take`, so both decline the same waiter and nothing is
booked. What it went on measuring instead, until #606, was a residency hold: the screen the pops share
(`_stand_owed`) and this planner did not ask. `router.example` showed 343 of 990 evaluated awards as this verdict
in 24 h, 342 naming a model resident on the machine being asked — the conversation the hold is about,
parked there on purpose, not capacity that went unused. Before #497 this was the under-utilisation #315
existed to measure, and on a `queue_timeout` row it was also #315's counter-argument to §4.5's "a
queue-timeout waiter is not retried on another server" — the wait ran out on a machine that had room for it
somewhere else. A refusal now carries no verdict at all, because every machine the request was allowed on
stayed busy to the deadline: that is a capacity fact, not a disagreement between two queues."""

VERDICTS: tuple[str, ...] = (
    VERDICT_SAME, VERDICT_OWNER_PASS, VERDICT_BATCH, VERDICT_AFFINITY,
    VERDICT_CROSS_SERVER, VERDICT_IDLE_FILL,
)

# Why today's dispatcher chose the waiter it chose. The dispatcher knows this — it is the branch it
# took — so the reason is reported rather than guessed from the queue afterwards.
REASON_ORDER = "order"
"""Plain ladder order: the request was not on a rung above the others, or the rung tie had already
been broken by arrival."""
REASON_OWNER = "owner"
"""SPEC-P1's owner rung (#494): the winner holds the account that owns this machine, and the counterfactual
that reports the difference ranks with no ownership in it at all, so this reason is the one-rung lift
being what put the winner first — the rung the account sits on, not an absolute pass."""
REASON_MODEL_BATCH = "model_batch"
"""#98: a single-model host busy on some model handed the slot to a waiter for the model it is
batching — `current_model` first among the models in flight. The counterfactual applies the same gate
(only an in-flight model can start on that engine), so what it drops is this *order* between the
models already in flight, and a differing pick here is that order being removed."""
REASON_FAMILY = "family"
"""#154: the drained host preferred the family it just served, deferring a better-ranked waiter."""


@dataclass(frozen=True)
class BacklogPick:
    """One waiter, in plain facts — the shape this planner reads and the scheduler builds.

    `seq` is what identifies the waiter: two picks are the same request when their seq matches, which
    is how `same` is recognised without passing the scheduler's own object type across the boundary.
    `waited_s` is the wait accrued at the instant the slot freed, read by the caller from the monotonic
    clock the queue already orders on.
    """

    seq: int
    rank: int
    waited_s: float
    model: str


@dataclass(frozen=True)
class BacklogShadow:
    """The counterfactual for one freed slot.

    `alt_*` describe the waiter the shared backlog preferred **over this row's request**: its rank
    (§6.1), how long it had already waited, and the model it targets. On `idle_fill` the row is the
    missed waiter and those facts describe the row's own request — the slot it was entitled to.
    `alt_count` is how many *other* live waiters this machine could have served at that instant, so a
    verdict that says "someone else should have had this slot" also says how much choice there was.
    `alt_startable` (#397) is what this machine could actually have done with that waiter's model — the
    `routing/startability` vocabulary: `resident`, `loading`, `loadable`, `held`, `refused`, `unknown`.
    It is the answer to the question the older verdicts could only half ask: rule-level reachability and
    "ready to run" are different facts, and on `idle_fill` they are the difference between an
    under-used machine and one that was idle for a reason.
    All six are None on `same`: nothing was preferred over this request, and inventing a value for
    "no alternative" is the mistake #66 refuses.
    """

    verdict: str
    alt_rank: int | None
    alt_wait_ms: int | None
    alt_model: str | None
    alt_count: int | None
    alt_startable: str | None = None


def decide(*, actual: BacklogPick | None, alt: BacklogPick | None,
           alt_count: int, reason: str, alt_startable: str | None = None) -> BacklogShadow | None:
    """Compare what today's queue chose with what one shared backlog would have chosen.

    Pure read, the same split as `displacement.decide` and the residency planner: every argument is a
    fact the dispatcher read synchronously at the dispatch boundary (#227 rule 4 — no engine call,
    nothing awaited), and this module touches neither the scheduler nor the candidate list, which is
    what keeps it importable from `routing/` without reaching into `proxy/`.

    `actual` is the waiter today's queue handed the slot to, or None when the machine freed a slot
    nothing in its own queue could take. `alt` is the best-ranked waiter the shared backlog had for
    this machine, or None when it had none — that is the case with no question to answer, and it is
    *not* a verdict: an empty fleet-wide backlog means nothing was being held up (#66).

    `reason` is the dispatcher's own account of which branch let its pick win (`REASON_*` above), so
    the verdict names the rule that was removed rather than a blended "the queue disagrees". The
    precedence is the dispatcher's real order of decision — the busy-model batch, then the family
    preference, then the ladder, whose owner rung reports as `owner` — read from the branch it took
    instead of guessed from the queue afterwards. `backlog_alt_rank` still carries the rank difference
    either way.

    `alt_startable` (#397) is the dispatcher's read of whether this machine could have **begun** the
    alternative's model — `routing/startability`'s vocabulary, or None when nothing was asked. It is a
    report and never a filter: `decide` reaches no verdict that `alt_startable` would not have reached
    on its own, so rows taken before #397 and rows taken after it still mean the same thing.
    """
    if alt is None:
        return None  # nothing in the fleet could have taken this slot: no counterfactual to record
    if actual is not None and actual.seq == alt.seq:
        return BacklogShadow(VERDICT_SAME, None, None, None, None)
    wait_ms = int(max(0.0, alt.waited_s) * 1000)
    model = alt.model or None
    if actual is None:
        return BacklogShadow(VERDICT_IDLE_FILL, alt.rank, wait_ms, model, alt_count, alt_startable)
    if reason == REASON_OWNER:
        verdict = VERDICT_OWNER_PASS
    elif reason == REASON_MODEL_BATCH:
        verdict = VERDICT_BATCH
    elif reason == REASON_FAMILY:
        verdict = VERDICT_AFFINITY
    else:
        verdict = VERDICT_CROSS_SERVER
    return BacklogShadow(verdict, alt.rank, wait_ms, model, alt_count, alt_startable)
