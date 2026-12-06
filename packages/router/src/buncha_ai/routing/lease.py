"""Rotation-lease shadow (#381 Phase 1): who owns this machine next, and who waits for it.

The maintainer's direction on #381, from the shape he gave it, is a rule about a **machine** rather
than about a request: when traffic interleaves across models on one engine, keep the resident model
loaded while its burst is still arriving, and hand the machine over when it stops arriving — with a
ceiling, so that a trickle can hold a machine forever. He added on 2026-11-18 that *"it would even
hold if we were juggling 4 models"*, which is what makes this a per-machine question rather than the
pairwise one #344 asks: #344 weighs one candidate against one resident, and the lease asks which of
the models this machine's traffic moves between gets the machine next.

Half the rule shipped first. #400 gave the grace: a model this machine has served is not pushed out
until it has served nothing for `model_lease_idle_release_s`, that clock restarting on every serve, and
a caller it holds queues rather than being refused. The half that **ends** a burst — the per-machine
rotation ceiling — is `model_lease_s` (`180`), which the maintainer ruled on 2026-11-26 (#478) and put
in the acting guard: every claim a machine mirrors now ends at
`min(lease taken + model_lease_s, last serve + the grace)`, so the grace renews on activity and the
lease does not. That **reverses** the ruling of 2026-11-18 that no ceiling may ship until the cost of a
hand-over has been measured — a hand-over costs *swap time plus the prefill cache it discards*, and the
second term was unmeasured anywhere when that was written. The maintainer chose authored numbers over
waiting for the measurement, so #413's benchmark moved from prerequisite to the instrument that
*checks* 3 minutes, #411 calibrates it, and #414's question narrowed to whether a measured figure may
override the authored number by default. What the ceiling does not do yet is prevent a rotation on a
live machine: the residency inference that makes a rotation visible on an engine that cannot be asked has
shipped (#375), and the machine to measure the rotation on is still #470; both are read under `SPEC-M1`.

So Phase 1 measures the four facts the ceiling was chosen from, and acts on none of them:

* **which model the rule keeps the machine on** — its current holder, named by the grace half of the
  rule as it stands;
* **how long this caller would wait** for that answer — the remaining grace;
* **who waits instead**, which is the whole reason the rule can be worth having: the cohort on this
  machine's queue that the decision spends, counted as callers and as accrued seconds;
* **the rotation clock**, which is the ceiling's own distribution: how long the machine has been on its
  current owner, and whether it is now being asked to go straight back to the model that swap let go.

The last one is why this is not just #400's verdict copied. A row that says *held* while the machine is
being asked for the model it evicted `n` seconds ago is the thrash the ceiling exists to break, and the
distribution of those intervals over a live fleet is the number #381's default must come from — which
is precisely the arithmetic the maintainer called too cheap when it was done by hand from #364's 7 s
warm gate.

Recorded, never acted on, in the same shape as the three shadows beside it (#344's eviction price,
#315's shared backlog, #352's displacement): `ctx.shadow_lease_*` is written at the one point in the
candidate walk where the answer exists — after #333's guard has decided whether a swap may happen at
all — and nothing here delays, reorders, holds or dispatches anything. A deployment with the switch on
routes byte-identically to the same deployment with it off, which is the point of the phase: #381's
acting commit needs rows a live fleet produced, and the box being deployed is a container nobody can
shell into, so the measurement has to happen without anyone remembering to switch it on. #408 makes it
readable, and the ruling's own words apply: a shadow nobody can read is not a shadow.

Every input is read from the component that owns the fact, because the ticket forbids two residency
truths: residency and the per-model serve stamps from `routing/warmth` (the same stamps #400's quiet
period decides with, so the guard and the lease cannot disagree about whether a burst is open), the
queue from the scheduler, and #333's own reason from the guard above. Nothing is asked of an engine and
nothing of the database. Absent facts stay NULL rather than becoming zeros (#66): a machine that has
never swapped has no rotation clock, and a machine this router has never queued on has no queue to
report, which is a different fact from an empty one.
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass

from ..config import get_settings
from ..models import Server
from . import warmth
from .scheduler import scheduler_registry

VERDICT_BURST = "burst"
"""The grace half of the rule would keep the machine on the model it holds: that model served inside
`model_lease_idle_release_s`, so its burst is still arriving and this caller waits. Today's guard agrees
in the ordinary case — it is holding this very swap for the same reason — which makes this the baseline
every other verdict is measured against. It also carries the one disagreement between the two reads: a
guard that says `quiet` while this shadow says the burst has closed is honouring a quiet clock #400
cleared for a model that is no longer resident. Both rows say the same thing to a reader — the machine
should stay put — and the digest cannot tell them apart from `granted`."""
VERDICT_ROTATION = "rotation"
"""The burst is open **and** this request wants the model the machine's most recent router-caused swap
let go: the machine is being asked straight back. This is the shape the ceiling exists to break — the
maintainer's own reason for one is that a hold with no end turns a two-caller interleave into a load
every turn — and the row's `shadow_lease_age_ms` is the interval between the two swaps, which is the
distribution #381's default has to be chosen from. The rule's answer here is genuinely unknown until
the ceiling exists, which is the finding, not a gap in the record."""
VERDICT_RELEASED = "released"
"""The burst was open, and today's guard let the swap go anyway: #400's starvation floor, a waiter on
this machine that has already waited as long as the hold had left to run. The rule and the guard reach
the same *act* here by different routes — the guard because a caller is suffering, the ceiling would
because the rotation has run long enough — so this verdict says how often the hold is being ended only
by somebody's wait. Those are the rows a ceiling replaces with a rule."""
VERDICT_GRANTED = "granted"
"""The grace half would hand the machine to the model this request wants: the resident has served
nothing inside the period, so its burst is closed. Today's guard allows the swap too — the grace is the
guard — so this is agreement again, and the population that says the rule as it stands costs nothing."""
VERDICT_COOLDOWN = "cooldown"
"""#333's ping-pong hold or swap-rate cap refused this swap for its own reason, before the grace had a
say. The lease's read is recorded beside it — the machine, its owner, how long the burst has left —
because it is still true, and still counted apart from the verdicts above: a hold that #333 imposed is
not evidence about what the grace half of the rule would have done."""
VERDICT_UNKNOWN = "unknown"
"""There is no burst to read: this machine has never served another model in this process, so nothing
says whether a burst is open or closed. Recording `unknown` rather than `granted` is #66's rule — a
router that has just restarted, or a machine that has only ever served one model, has not measured the
rule as being silent about it."""

LEASE_VERDICTS: tuple[str, ...] = (
    VERDICT_BURST, VERDICT_ROTATION, VERDICT_RELEASED,
    VERDICT_GRANTED, VERDICT_COOLDOWN, VERDICT_UNKNOWN,
)

HELD_VERDICTS: frozenset[str] = frozenset(
    {VERDICT_BURST, VERDICT_ROTATION, VERDICT_RELEASED, VERDICT_COOLDOWN})
"""The verdicts where the rule keeps the machine where it is, so the caller wanting another model is
the one being delayed. What `shadow_lease_wait_ms` counts follows from this set, and the digest prints
the held family's waiting beside the held count rather than summing across both sides of the trade."""


@dataclass(frozen=True)
class LeaseDecision:
    """The counterfactual for one candidate machine. `None` from `lease_verdict` means no question was
    asked about this candidate at all, which every column below reads as NULL and #66 reads as "not
    evaluated", never as a zero.

    `owner` is the model this machine holds **now** — the one the rule either keeps it on or releases it
    from. It is never a prediction of who arrives next: the wanted model on a hand-over is already on the
    row as `model_resolved`, and the model being pushed out is already #344's `shadow_evict_model` on the
    same walk, so naming a next owner here would be a third spelling of one fact.

    `hold_ms` is how long this caller would wait for that answer — the grace still running, whatever the
    verdict says about which guard is holding it, and NULL when nothing is being held.

    `wait_ms` and `waiters` are the waiting the rule's answer **spends**: the live waiters on this
    machine for the model the answer declines to serve (the wanted model while the machine is held, the
    resident once it is granted), as accrued seconds and as callers. Same-machine rather than
    fleet-wide: this is `ServerScheduler.wait_facts`, the reader #344 prices with, and #393's pool is
    what turns it into the fleet-wide per-model demand the ruling on #381 asked for. The two columns
    keep the same names and meanings when that swap happens, so a window spanning both reads
    continuously.

    `age_ms` is the rotation clock: how long since this machine's last router-caused swap, NULL when it
    has never made one in this process. On a `rotation` row it is the interval between the swap that let
    the wanted model go and the swap being asked for now.
    """

    verdict: str
    owner: str
    hold_ms: int | None
    wait_ms: int | None
    waiters: int | None
    age_ms: int | None


def lease_verdict(server: Server, wanted: str, swap_reason: str,
                  *, now: float | None = None) -> LeaseDecision | None:
    """What the lease rule would have said about this machine, at the instant the router decided.

    `swap_reason` is `warmth.swap_guard_holds`'s answer for this same candidate — `""` when the guard
    allows the swap, `warmth.QUIET_REASON` when its quiet period is holding it, `ping_pong` / `rate`
    when #333 refused it. It is passed in rather than re-decided here for the same reason the residency
    facts are read from `warmth`: one component owns the guard, and a shadow that ran its own copy of
    it would be a second guard that happens not to act.

    Returns `None` — nothing recorded, every column NULL — when there is no question to ask: the switch
    is off, the host really holds several models so a load evicts nothing, this candidate is already
    resident, or nothing else is resident to hand over. Those are the same four no-questions #344's
    shadow declines, so the two of them never disagree about whether a swap is even contemplated.
    """
    settings = get_settings()
    if not settings.lease_shadow_enabled or not server.single_model_mode:
        return None
    if warmth.resident(server.id, wanted):
        return None
    rivals = warmth.resident_rivals(server.id, wanted)
    if not rivals:
        return None

    clock = time.monotonic() if now is None else now
    sched = scheduler_registry.peek(server.id)
    # Which resident is the machine's owner: what it is serving beats what it is only believed to hold,
    # because a machine batched on X while an older Y is merely believed resident pushes X out, and
    # naming Y would record a hand-over the machine is not making. The same choice #344's shadow makes,
    # for the same reason, on the same two reads.
    owner = rivals[0]
    if sched is not None and sched.current_model in rivals:
        owner = sched.current_model

    # The grace half, from the stamp #400's guard decides with. On a single-model engine the resident is
    # by construction the last model this machine served — serving anything else evicted the rest — so
    # reading the owner's own stamp and reading "the most recent service of any model but this one" are
    # the same fact, which is what keeps this shadow and the acting guard from disagreeing about whether
    # a burst is open.
    quiet = max(0.0, settings.model_lease_idle_release_s)
    since_owner_serve = warmth.last_served_s(server.id, owner, now=clock)
    burst_open = since_owner_serve is not None and 0.0 < quiet > since_owner_serve
    burst_left = quiet - since_owner_serve if burst_open else None
    # #478 put the ceiling this shadow was written to measure into the acting guard, so the shadow reads
    # it too: a burst is open only while the owner's lease has time left on it. Past `model_lease_s` of
    # ownership the machine is handed over **with the owner's traffic still arriving**, and a shadow that
    # kept reporting `burst` there would be measuring a claim the rule no longer grants. `hold_ms` is the
    # same minimum the guard defers to, so the two of them still answer from one clock.
    lease_s = max(0.0, settings.model_lease_s)
    lease_age = warmth.lease_age_s(server.id, owner, now=clock)
    lease_left = None if lease_age is None or lease_s <= 0.0 else lease_s - lease_age
    if burst_open and lease_left is not None and lease_left <= 0.0:
        burst_open = False
        burst_left = None
    elif burst_open and lease_left is not None:
        burst_left = min(burst_left, lease_left) if burst_left is not None else lease_left
    # The rotation clock comes first, and ahead of everything below it. The machine is being asked to go
    # back to a model its *own last swap* let go: no authored interval is needed to recognise that,
    # because "was this model dropped by the most recent swap" is a fact about the machine, and the
    # interval between the two swaps rides the row as `age_ms`. It outranks #333's own reason on purpose
    # — on the default fleet a swap back inside 60 s is refused by the ping-pong hold, so recording those
    # rows as `cooldown` would hide exactly the intervals the ceiling has to be chosen from inside a
    # verdict about something else — and it outranks the burst as well, because a fleet that has set
    # `model_lease_idle_release_s: 0` has no burst open or closed and is still ping-ponging.
    if warmth.swap_back_s(server.id, wanted, now=clock) is not None:
        verdict = VERDICT_ROTATION
    elif since_owner_serve is None:
        # Nothing in this process has ever seen this machine serve its own resident: a router that just
        # restarted, or a residency that came from an engine read rather than from an admission. The
        # rule has no burst to read, and says so rather than granting the hand-over (#66).
        verdict = VERDICT_UNKNOWN
    elif swap_reason and swap_reason != warmth.QUIET_REASON:
        # #333's ping-pong hold or rate cap refused this swap for its own reason, before the grace had a
        # say. The lease's own read — the machine, its owner, how long a burst would have left — is
        # recorded beside it and counted apart from the verdicts below: a hold #333 imposed is not
        # evidence about what the grace half of the rule would have done. This branch sits above the
        # burst deliberately: with the quiet period at 0, or a burst long closed, a guard refusal is
        # still a guard refusal, and calling it `granted` because the grace would have agreed would
        # record an agreement that was never tested.
        verdict = VERDICT_COOLDOWN
    elif burst_open:
        # The burst is open. Whether today's guard is holding the swap for the same reason the rule
        # gives is the whole difference between the two verdicts below: `swap_guard_holds` answers
        # `quiet` here, and its one route to answering `""` with a burst open is #400's starvation floor
        # — a waiter on this machine has already waited as long as the hold had left to run. That is the
        # act a ceiling would take *by rule* instead of by somebody's suffering, and it is the only way
        # this fleet ends a burst today, which is why it gets its own name rather than counting as the
        # rule agreeing. With `warm_guard_enabled` off nothing was holding the swap to release it, so
        # the rule holding it alone is `burst`.
        verdict = (VERDICT_BURST if swap_reason == warmth.QUIET_REASON else VERDICT_RELEASED
                   if settings.warm_guard_enabled else VERDICT_BURST)
    elif swap_reason == warmth.QUIET_REASON:
        # The guard says the burst is open and this read says it is not. One clock owns both answers, so
        # this is the disagreement worth seeing: it happens when the resident was pushed out by a swap
        # whose quiet clock #400 cleared, leaving a model that is not resident with a claim the guard is
        # still honouring and the rule is not.
        verdict = VERDICT_BURST
    else:
        # The burst ran out and #333 did not refuse: the rule would hand the machine over, and so did
        # the guard, because the guard is the grace. This is the population that says the rule as it
        # stands costs nothing. `warm_guard_enabled` off lands here too, which is the honest reading —
        # with the guard off there is nothing for the grace to disagree with.
        verdict = VERDICT_GRANTED

    # The waiting the answer spends, for the model the answer declines. `wait_facts` gives the *sum* of
    # the cohort's elapsed wait, which is what a hold is priced against (#344's docstring on the same
    # reader says why a cohort, not the oldest one), and it says nothing at all when this machine has
    # never been queued on — that machine has no queue to report (#66), so both columns stay NULL.
    # `unknown` leaves them NULL for a second reason: a rule that cannot say which way it would lean has
    # not spent anybody's wait, and inventing a cohort there would read as a decision it never made.
    wait_ms = None
    waiters = None
    if sched is not None and verdict != VERDICT_UNKNOWN:
        delayed = wanted if verdict in HELD_VERDICTS else owner
        count, waited = sched.wait_facts(delayed, now=clock)
        waiters = count
        wait_ms = round(waited * 1000.0)
    age_s = warmth.last_swap_s(server.id, now=clock)
    return LeaseDecision(
        verdict=verdict,
        owner=owner,
        hold_ms=math.ceil(burst_left * 1000.0) if burst_left is not None else None,
        wait_ms=wait_ms,
        waiters=waiters,
        age_ms=round(age_s * 1000.0) if age_s is not None else None,
    )
