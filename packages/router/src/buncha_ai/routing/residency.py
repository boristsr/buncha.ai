"""Shadow residency planner (#165 Phase 2b, and #344's priced eviction): what residency
scheduling *would* do.

Phase 1 instrumented which request continues which conversation; Phase 2a mined how
expensive that interleaving is. Phase 2b puts the decision on the live routing path
**without letting it act**: at the moment a request is about to take a slot on a server,
the planner answers the question Phase 3 will eventually ask — "would a residency window
have protected a warm conversation here, and what would that have cost and saved?" — and
the answer is recorded on the request-log row. Nothing sleeps, nothing is re-ordered: a
short-conversation server behaves byte-identically to today's fair interleaving, and
turning the shadow off costs nothing at all (§8 Phase-2 acceptance, §5 discardability).

#344 adds the other end of the same cache question, in the same shadow shape: when a
single-model machine is warm on a model this request does not want, `evict_verdict` answers
"would pushing that model out be worth the swap" — the resident is eligible only when it is
genuinely unused (#313's rule: nothing in flight, no live pin, no waiter wanting it, outside
this module's residency window), and the swap is priced with the same economics this planner
already holds against the queueing it would remove. It records the verdict and acts on none of
it; the acting commit is #344's next step, after the shadow rows say the pricing is right.

The rule it evaluates is §3's cost-gating, in the shape the design specifies:

- Only a conversation at or above the residency floor is protectable. Below it, a lost
  prefix is cheap to rebuild, so interleaving stays fair — this is the per-conversation
  side of the regime gate.
- The hold is a **horizon**, not a queue priority: the resident conversation keeps the
  engine until it has been given its missing turns (`conv_residency_window_s` plus
  `conv_residency_deficit_turns` turn costs), and the batch drains at that boundary.
  The horizon never exceeds `conv_residency_hold_cap_s`, so no request can starve —
  the window boundary is the starvation floor.
- The shadow's value estimate is the protected conversation's re-prefill
  (`chain_chars x conv_prefill_ms_per_kchar`) against the hold the interrupter would have
  paid. Phase 2a's mining measures the real rate; Phase 3 enforces only where its
  per-server verdict says enforcement pays.

State is the pair the engine cache actually belongs to — (server, model) — and it is
in-memory, bounded, and idle-expiring like the Phase-1 registry: a restart simply starts
measuring again, and no routing state depends on it.

`hold_before_dispatch` is the acting half (#439), and since #441 it does **not** evaluate the
§3 horizon described above. What it applies instead is one yield rule: a conversation keeps the pair
while its turn is in flight, then for `conv_residency_grace_s` after it — longer for the machine's own
owner against another account's arrival, `conv_residency_owner_grace_s` (#714) — and its run ends when
`conv_residency_window_s` of unbroken ownership **and** `conv_residency_min_replies` replies
have both been met (#664, maintainer 2026-12-11: *"a residency should end when 60 seconds AND 3 replies
have been met, or if grace period for follow up messages has been exceeded"*). A turn already running is
never cut off. §3's arithmetic stays what `decide` and #344's window condition compute, so the shadow's
recorded history remains comparable with everything recorded before enforcement ran.

The acting half also reports **who else is standing for this pair** (`pair_waiters`, #446), and since
#664 that count is a measurement rather than a condition: it is re-counted on every re-ask, echoed onto
the answer and stored as `residency_pair_waiters`, but it no longer shortens a run. What a waiting
conversation is protected by is the window itself — at most one window plus the turn in flight — not by
the queue's presence.
"""
from __future__ import annotations

import time
from dataclasses import dataclass

from ..config import Settings, get_settings
from ..logging_config import get_logger
from . import claims
from .conversation import ConvIdentity, conversation_registry

log = get_logger("residency")

_ALPHA = 0.4  # EMA weight on the newest turn: converges within a few turns, stays smooth
_MAX_PAIRS = 4_096  # defensive ceiling on tracked (server, model) pairs


@dataclass(frozen=True)
class ShadowDecision:
    """The counterfactual for one dispatch. `eligible` False means "no residency decision",
    which is also what the kill switch returns — off means zero work, not a different answer.
    """

    eligible: bool
    hold_ms: int | None
    saved_ms: int | None
    interrupt_id: str | None  # the resident conversation this request would have interrupted


_NO_DECISION = ShadowDecision(eligible=False, hold_ms=None, saved_ms=None, interrupt_id=None)


# #344 (#165's Phase 3): the nine answers the eviction shadow gives, stored as
# `RequestLog.shadow_evict_verdict`. Each names *why* a swap is or is not worth making, so a row
# explains a machine that was left on its resident model instead of only recording that it was
# skipped. NULL on a row means no question was asked: the switch is off, the server is not in
# single-model mode, the wanted model is already resident, or nothing else is resident at all —
# "not evaluated" rather than a verdict (#66).
#
# The first four are the ticket's "genuinely unused" test, one failure each: something in flight, a
# live pin, a waiter that wants this model (#314), or the model still inside #165's residency window.
# `cooldown` is #333's thrash timer refusing the swap, which #313's answer makes a hard condition:
# *"a load may evict an unused model, as long as it doesn't violate any of our thrash prevention
# cooldown timers."* `unknown` is the pricing half having no measurement — conversation telemetry off,
# or this pair has never served a chain — so there is nothing to price and no guess is written.
# `costly` and `evict` are the priced answer: the queue does not reach the swap's price, or it does.
VERDICT_EVICT = "evict"
VERDICT_COSTLY = "costly"
VERDICT_COOLDOWN = "cooldown"
VERDICT_UNKNOWN = "unknown"
VERDICT_WINDOW = "window"
VERDICT_WANTED = "wanted"
VERDICT_PINNED = "pinned"
VERDICT_INFLIGHT = "inflight"

EVICT_VERDICTS: tuple[str, ...] = (
    VERDICT_EVICT, VERDICT_COSTLY, VERDICT_COOLDOWN, VERDICT_UNKNOWN,
    VERDICT_WINDOW, VERDICT_WANTED, VERDICT_PINNED, VERDICT_INFLIGHT,
)

# The swap must pay for the cache it spends by at least this much — the same ratio #439's acting
# path enforces a residency hold by. Below it the queue does not justify rebuilding somebody's
# prefix, so the answer is to leave the machine alone.
_EVICT_ENFORCE_RATIO = 2.0


@dataclass(frozen=True)
class ResidencyHold:
    """The acting path's answer for one arrival (#439): may it take the pair, or wait.

    The planner returns None instead of this when no question was asked at all — the global switch
    off, or a body with no conversation identity — so "not evaluated" stays a different state from
    "evaluated and admitted", as every instrument column in the ledger requires (#66).

    Inside an answer, `wait_ms` None means "go now": nothing resident, this request continues the
    resident conversation, or some rule below refused a hold. A non-null `wait_ms` is how long this
    arrival is held **before** taking a slot, bounded by the hold cap, and `declined_by` names the
    rule that stopped a hold from being worth having, so a row can explain a machine that was left
    interleaving rather than only recording that it was.

    `bound_by` (#446) names **which rule produced the wait**: this answer's `wait_ms` is the smallest of
    the bounds still in front of the caller, and a figure alone cannot say whether that was the owner's
    measured turn, the rest of its slice, the rest of its grace, or nothing measured at all. Only a
    wait-bearing answer has one — a refusal bounded nothing — so it is None exactly when `wait_ms` is.

    `pair_waiters` (#446) echoes how many requests other than this one and the owner's were standing for
    this pair when the question was asked. It is echoed rather than reconstructed by the caller so that
    the count and the bound on a row describe the same evaluation: a re-ask re-counts, and the pair that
    was empty at the first ask may not be empty at the last. None on the answers that never reached the
    contention question — nothing resident, a continuation, below the floor, over capacity, or #896's
    machine with a slot to spare.

    `holder_same_account` and `holder_owns_asked` (#569) say **whose warm claim the caller is behind**.
    A residency hold is owner-blind in the sense #570 ruled: the box's owner waits like anybody else
    behind a stranger's conversation, and nothing is reordered or exempted because of who owns the machine.
    What the relations feed are two bounds on claims, both ruled later and both narrow — #632's cap on how
    long another account's warm claim may keep the owner out, and #714's longer think-gap for a finished
    claim that belongs to the owner against an arrival from elsewhere. Counting the population either
    applies to needs the holder's account, and the ledger could only reach it by derivation —
    `caller_is_owner` (#471) is the row's
    account against the **serving** machine's owner, so a hold paid against machine A that landed on B
    answers nothing, and the conversation id is a hash of the key that made it, so nothing on the row
    can be traced back to who held the pair. These two relations are therefore recorded where the fact
    exists — at the evaluation — and not reconstructed afterwards.

    Both are relations rather than an account id, for the same reason #471 ships a relation rather than
    `owner_id`: #206 puts `owner_id` among the server fields a grantee never sees, and an instrument
    column that named an account would make every ledger listing a leak. Two answers, no identities:

    * `holder_same_account` — is the conversation holding the pair the same account as the caller being
      held? True means an account is waiting behind its own other conversation; False means a stranger.
    * `holder_owns_asked` — is it the owner of the machine this question was asked about? False is **half**
      of #570's capped population: a stranger's claim on somebody else's box. It is not the population by
      itself — see `caller_owns_asked` (#765).

    `caller_owns_asked` (#765) is the third relation the cap's own predicate needs and the one no ledger
    column carried: is the **caller** the owner of the machine this question was asked about. The two
    holder relations cannot stand in for it. `holder_owns_asked is False` says the warm claim belongs to
    somebody other than the box's owner — which is true of #570's capped population and equally true of
    a stranger waiting behind another stranger on that same box, a pair the ruling leaves alone. The
    capped population is therefore all three relations together: the caller owns the box, the holder is
    not the caller's account, and the holder is not the box's owner. Without this third the population is
    countable only when the asked machine happens to be the one that served, because `caller_is_owner`
    (#471) is the relation to the **serving** box and #531 lets those be different machines.

    Either is None where it was not known: nothing resident, a resident first recorded by a router that
    predates this column, or a caller with no account of its own. That is "unknown", not "different"
    (#66) — the distinction is what makes a share computed from the column honest.
    """

    wait_ms: int | None
    saved_ms: int | None
    interrupt_id: str | None
    declined_by: str | None
    bound_by: str | None = None
    pair_waiters: int | None = None
    holder_same_account: bool | None = None
    holder_owns_asked: bool | None = None
    # #765: is the caller the owner of the machine this answer was asked about — the third relation
    # #632's predicate reads, and the one the ledger could not see. `holder_owns_asked is False` alone
    # is a superset of the capped population (a stranger behind a stranger on somebody else's box reads
    # the same), so a reader could not tell the cap's population from its look-alikes, and the 8 h live
    # read in #765 could not say whether the cap had ever been in play at all. Recorded at the
    # evaluation like the other two; None where either side has no account (#66).
    caller_owns_asked: bool | None = None
    # #632 (#570's ruled owner clause): what is left, in ms, of the total a **borrower's** warm claim may
    # keep this caller out of the machine its own account owns — `conv_residency_borrower_cap_s` less
    # whatever this caller has already been held for. None says *this evaluation is not that population*:
    # the caller is not the box's owner, the holder is the caller's own account, the holder is the box's
    # owner, or any of the three accounts was unknown. The caller's await reads this field rather than
    # re-deriving the population, so the number that ends a wait and the bound that names it come from one
    # evaluation of one rule — which is the same reason `bound_by` and `pair_waiters` travel together (#446).
    borrower_left_ms: int | None = None


HOLD_DECLINED_RESIDENT_BELOW_FLOOR = "resident-below-floor"  # the resident's prefix is cheap (§3)
HOLD_DECLINED_CAPACITY = "over-capacity"       # the prefix cannot fit this row's context window
HOLD_DECLINED_WINDOW = "window-elapsed"        # fair interleaving has already resumed (§3)
HOLD_DECLINED_GRACE = "grace-elapsed"          # the resident finished and did not come back (#441)
HOLD_DECLINED_CAP_SPENT = "cap-spent"          # its turn has already cost the fleet the hold cap
HOLD_DECLINED_PRICE = "price"                  # the hold costs more than the cache it protects
# #466's ruling (comment 22866, ¶4): *every hold class passes the same engine-work price test*. The gate
# existed on one class only — it sat in the grace branch, so a hold asked while the resident's own turn was
# still running was granted whatever it cost, and that is the class that costs most: #466 measured 71,679 ms
# of wait bought for 8,400 ms of credit, 8.5x, on `box-anon`. Both branches now ask the same
# question, and the two names stay apart because they are two different trades. `price` refuses a claim whose
# owner has finished and is thinking — a wait bounded by a grace the operator configured. This refuses a
# claim whose owner is mid-message — a wait bounded by that turn, which the router may not cut off, so the
# only price it can charge the caller is the waiting. It is also the class whose bound is often *nothing
# measured* (`hold-cap`: no completed turn of that conversation to price), where the grace class always has a
# clock. One name for both would let a reader count the class #466 never had an answer for out of existence,
# which is how the gate came to look like it worked: #438 read 0 `price` declines across a day and could not
# tell "nothing was worth refusing" from "the expensive half was never asked".
HOLD_DECLINED_PRICE_IN_FLIGHT = "price-in-flight"
# #473 item 2: this arrival was held for the *whole* ceiling — `conv_residency_hold_cap_s` — and was
# admitted because it had paid it. Kept apart from `cap-spent`, which is about the resident's
# in-flight claim, because the two answer different questions about different requests: `cap-spent`
# says "this pair owed no hold, its turn spent the claim", `hold-cap-reached` says "this caller
# waited the maximum the router allows and was let through anyway". That ending was happening at
# volume (22 holds in 24 h on the live fleet) with no reason on the row at all, which is why
# `scripts/queue_guard.py` SPEC-H1 had to infer it from `residency_wait_ms` instead of reading it.
HOLD_DECLINED_HOLD_CAP = "hold-cap-reached"    # this caller's own hold ran out its ceiling (#473)
# #446 (ruled 2026-11-29, **retired by #664 on 2026-12-11**): the run yielded because **someone else was
# waiting for this pair**. The ruling was that "a warm prefix is worth defending against one patient
# caller, not against a queue", so a contested claim ended at its reply floor. The maintainer's answer on
# #664 reversed it — *"regardless of waiters, a residency should end when 60 seconds AND 3 replies have
# been met"* — and what a caller pays is now bounded by the window plus the turn in flight instead of by
# whoever knocked. Nothing writes this any more; the waiters are still counted and still recorded as
# `residency_pair_waiters`, which is what makes an old row readable and a new one explainable.
HOLD_DECLINED_CONTENDED = "pair-contended"
# #480 (**retired by #664 on 2026-12-11**): the run yielded because its **reply count** reached
# `conv_residency_slice_replies` rather than because its clock ran out — the "8 replies or 60 seconds,
# whichever first" half of #480's slice. The cap and this ending are both gone: a conversation that fits
# 20 replies inside its window keeps them, because the window is the ceiling on engine time one run may
# claim and the turn count is nobody's business. Rows written between #480 and #664 carry the value, and
# it stays readable so a reader can tell a fleet whose slice was too long in *turns* from one whose slice
# was too long in seconds.
HOLD_DECLINED_TURNS = "turns-elapsed"
# #572 (SPEC-H4's acting residual, measured on `router.example` 2026-12-04): this caller was held by a machine the
# fleet award then moved it off, so its wait stopped the instant another box granted it a slot. SPEC-H2 is
# satisfied by that: the fact is about *this* request — the award moved this one — and not about a resident
# someone else was waiting behind. It is also the only way a row can distinguish a hold that bought a warm
# turn from one that bought nothing: 4,562 s of the fleet's 8,909 hold seconds were paid against
# `box-anon` by 76 requests served on `box-anon` or the 3090, and until this value existed the
# ledger reported those as ordinary waits.
# Written only where the release is the row's last residency answer: #531's re-ask of the granting box
# overwrites the column with its own verdict, so a row that was asked twice keeps describing the box that
# answered last, as §11 says it should.
HOLD_DECLINED_AWARD_ELSEWHERE = "award-elsewhere"
# #465: SPEC-H2 rules that a column answering "why was this caller not held?" must be about *this*
# caller, and `below-floor` broke that — the floor compares `conv_residency_floor_chars` with the chain
# of the conversation **holding** the pair, so a long-chained arrival was refused a hold by a verdict
# on someone else's size (51 rows of 1,387 in 24 h; 10 of 16 rows on a 1-slot machine, where the
# resident's chain was 81 characters). The mechanism was never wrong — the floor is ruled to measure the
# conversation being defended (§12, and `conv_residency_floor_chars`'s own meaning line) — only its name
# was. So the name now carries its subject, and the old spelling stops being written rather than being
# deleted: rows an older build wrote stay readable, and a reader who sees `below-floor` is reading
# history, which `scripts/queue_guard.py` SPEC-H2 says out loud instead of guessing at it.
HOLD_DECLINED_BELOW_FLOOR = "below-floor"      # retired name for the verdict above (#465): never written
# #632 (#570's ruled cap, maintainer answer 2026-12-05 comment 16107): this caller's hold against a
# **borrower's** warm claim on the machine its own account owns ran the ruled total —
# `conv_residency_borrower_cap_s`, 20 s — and it was let through anyway. Read beside `hold-cap-reached`,
# which is the same story against the fleet-wide ceiling: `hold-cap-reached` says "the router could not
# bound this wait, so it stopped counting at 300 s", this says "the wait was bounded, measured, and the
# bound expired — the borrower's claim was ended as #570 ruled and the caller went to the queue".
# Written from two places, both about *this* caller's wait rather than the resident's claim: the planner,
# when a fresh ask finds the allowance already spent by an earlier ask (#531's second question), and
# `_await_residency_hold`, when the wall clock runs out mid-slice. The distinction from `cap-spent` is
# the same one #473 drew: `cap-spent` is about the resident's stale in-flight claim, this is about how
# long this account was kept out of its own machine.
HOLD_DECLINED_BORROWER = "borrower-cap-spent"
# #624 step 2 (maintainer ruling 2026-12-13, comment 22882, Option A): this arrival is the conversation
# whose **own run just ended** — the window has run out and the reply floor is met, the same pair of
# conditions #664 rules a residency ends at — and another conversation is standing for this pair. The
# continuation pass that lets a conversation walk back onto the pair it has been holding is not owed to it
# any more: its claim is deregistered, it joins the line, and the freed pair goes to the conversation that
# has waited longest for it.
#
# This is the row the ruling asked for, and it is the row #624 measured as missing. Its read of a
# residency box was 99 replies over 847 s answered **98 times "nothing owed" and once held**: the boundary
# verdict landed on the stranger that happened to arrive, and every one of the owner's own following turns
# was waved through by the branch this value replaces. `residency_declined_by: claim-expired` is therefore
# the count of the new event itself — a run that ended and knew it — where `window-elapsed` is the count of
# a stranger being told it need not wait.
#
# Kept apart from `pair-contended`, which #664 retired on 2026-12-11 and which this is not. That value
# ended a run early *because* somebody knocked; the ruling reversed it in the interest of the run
# ("regardless of waiters, a residency should end when 60 seconds AND 3 replies have been met"). Nothing
# here shortens a run: the window and the floor have both already been spent, and what the waiter decides
# is only whether an ended claim is erased or left standing. ¶3 of the ruling is explicit that this is the
# condition to gate on — "the expiry only fires when someone is genuinely waiting" — because an un-contested
# expiry would erase a claim that was still defending a warm cache against nobody.
HOLD_DECLINED_CLAIM_EXPIRED = "claim-expired"
# #896 (maintainer ruling 2026-12-17, option B): **the machine had a slot free for this arrival**, so there
# is nothing for a hold to defend against it. The ruling re-scopes what a residency claim covers: a warm
# prefix lives on the execution slot that computed it, and a second conversation served in a different slot
# does not evict it — *"Most engines do support 1 prefix per slot, so that's a normal condition"*. A stand
# therefore reserves the resident's own slot rather than the machine's whole capacity, and an arrival that
# can be put in another slot is put in another slot. Such a row reads this value: residency was consulted, a
# pair really was defended, and the arrival went straight through because the box had somewhere to put it.
#
# SPEC-H2 is satisfied because the fact is about the arrival's own path — this caller had a slot — and not a
# verdict on another conversation's chain, which is what that ruling is about. It is deliberately the
# first decline read after the resident is identified: with a slot to spare there is no trade to price, so
# the floor, the capacity gate and #466's price question are never asked.
#
# **The premise is on #896, not measured here.** The maintainer's position is that one prefix per slot is
# the normal engine, and that a box keeping a single prefix across several slots is *"the engine's problem,
# we can't work miracles on weird stuff like this"*. So option C's per-machine "keeps several prefixes" fact
# is **not** built as a gate: this decline is unconditional, and a residency box with N slots admits up to
# N conversations while `conv_residency_*` bounds what happens when all N are busy.
HOLD_DECLINED_SPARE_SLOT = "spare-slot"

DECLINED_BY: tuple[str, ...] = (
    HOLD_DECLINED_RESIDENT_BELOW_FLOOR, HOLD_DECLINED_CAPACITY, HOLD_DECLINED_WINDOW,
    HOLD_DECLINED_GRACE, HOLD_DECLINED_CAP_SPENT, HOLD_DECLINED_PRICE,
    HOLD_DECLINED_PRICE_IN_FLIGHT, HOLD_DECLINED_HOLD_CAP, HOLD_DECLINED_AWARD_ELSEWHERE,
    HOLD_DECLINED_BORROWER, HOLD_DECLINED_CLAIM_EXPIRED, HOLD_DECLINED_SPARE_SLOT,
)
# What a reader may find in the column, written by this build or by one older than #465. Kept apart
# from `DECLINED_BY` because nothing may be written from it: a value that is only ever read is the one
# thing a vocabulary must still name, or its rows become an unknown reason.
#
# `below-floor` is #465's retired name for `resident-below-floor`. `turns-elapsed` and `pair-contended`
# are the two endings #664 stopped writing on 2026-12-11, when the yield rule became "the window AND the
# reply floor" and the reply cap and #446's contention release went with it; rows those builds wrote are
# the majority of what a year of history holds, so the names outlive the rules.
DECLINED_BY_LEGACY: tuple[str, ...] = (
    HOLD_DECLINED_BELOW_FLOOR, HOLD_DECLINED_TURNS, HOLD_DECLINED_CONTENDED,
)

# Which rule produced a hold's wait (#446). Stored as `RequestLog.residency_wait_bound` on a row that
# actually waited, and NULL on one that did not: "no bound was applied" and "the bound was short" are
# different facts and the ledger keeps them apart like every other instrument column (#66).
#
# #446's ruling names exactly three things a hold may be bounded by, and this is the first three of
# them in order of preference — the smallest one still in front of the caller wins, and the column says
# which. The fourth is the caller's own ceiling, `conv_residency_hold_cap_s`, and it is only written
# when *none of the three measured bounds exists*: a resident whose turn has never been measured, past
# its window, still generating. Then the honest statement is "nothing measured bounds this wait" rather
# than a number invented from a re-prefill, which is the path #441 closed in the horizon and #446 closes
# here — a 584 KB chain pricing its own turn at 146 s is what pinned 22 holds in 24 h to the ceiling.
#
# `residency_wait_bound` says which bound was in force; `residency_declined_by: hold-cap-reached` says
# the wait ran to its end. A cap-length row with `pair_waiters` above 0 next to it is a queue; the same
# row with 0 is a hold the router could not bound, which is a different problem to fix.
HOLD_BOUND_TURN = "turn"            # one measured turn of the conversation holding the pair
HOLD_BOUND_WINDOW = "window"        # the remaining ownership slice (`conv_residency_window_s`)
HOLD_BOUND_GRACE = "grace"          # the remaining think-gap (`conv_residency_grace_s`)
HOLD_BOUND_CAP = "hold-cap"         # nothing measured bounds it; only the caller's ceiling does
# #632 (#570's ruled owner clause): what is left of the ruled total a **borrower's** warm claim may keep
# this caller out of the machine its own account owns — `conv_residency_borrower_cap_s`, 20 s, minus what
# this caller has already been held for. Written only for the one population the ruling speaks about: the
# caller owns the machine asked about and the conversation holding it belongs to another account. A
# borrower's claim on a box its own account owns, and a claim against a caller who is not that box's
# owner, are bounded by the three rules above exactly as before — that is ¶3 of the ruling, and it is
# what keeps this bound from becoming "the owner gets a shorter queue", which #570 refused.
HOLD_BOUND_BORROWER = "borrower-cap"
HOLD_WAIT_BOUNDS: tuple[str, ...] = (
    HOLD_BOUND_TURN, HOLD_BOUND_WINDOW, HOLD_BOUND_GRACE, HOLD_BOUND_BORROWER, HOLD_BOUND_CAP,
)


@dataclass(frozen=True)
class EvictionDecision:
    """The counterfactual for one candidate: would pushing `rival` out be worth the swap.

    `cost_ms` is what `rival`'s own conversation pays re-prefilling when it comes back — #165's
    prefill rate over the chain the residency planner measured for that pair — and None when there is
    no measurement to price with. `saved_ms` is the queueing the swap removes: the wait already
    accrued on this server by requests wanting the model this candidate serves. `waiters` is how many
    of them there are, because the same milliseconds mean different things at one request and at
    twenty.
    """

    verdict: str
    rival: str
    cost_ms: int | None
    saved_ms: int | None
    waiters: int



@dataclass
class _Resident:
    """The conversation currently holding (or last holding) this pair's engine cache."""

    conv_id: str
    chain_chars: int
    dispatched_at: float
    finished_at: float | None
    turn_ms: float | None  # EMA of this conversation's own served turn latency
    # When this conversation first took the pair *in an unbroken run of turns*: #441's acting path
    # bounds continuous ownership by `conv_residency_window_s` absolutely, which is a fact about the
    # run, not about the last turn. `dispatched_at` resets every turn and cannot answer it.
    owner_since: float = 0.0
    # How many turns this conversation has taken on this pair in the same unbroken run: #480's reply
    # half of the slice. Counted here rather than derived from `owner_since` because a run of turns is
    # not a length of time — 8 replies at 12 s each and 8 replies at 1 s each are the same claim on the
    # machine's cache and very different claims on its clock, which is why the ruling bounds a run in
    # both units. Reset when a *different* conversation takes the pair (a fresh `_Resident`), because
    # the slice bounds one conversation's run, not one machine's history.
    run_replies: int = 0
    # The last floor decision reported at INFO, as `(slice_bound, wait_bound)` — **log bookkeeping
    # only, read by nothing that decides anything** (#618). Lives and dies with the run it describes,
    # which is exactly the lifetime of the decision being deduplicated: a floor applies to one
    # conversation's run, and a fresh `_Resident` means a different run with a different floor to
    # report. See `_report_floor` for why the same answer may not be printed four times a second.
    floor_reported: tuple[str, str] | None = None
    # #569: which account took the pair, recorded at dispatch. Two bounds read it — #632's cap on another
    # account's claim against the machine's owner, and #714's longer think-gap for the owner's own finished
    # claim — and neither reorders a queue or exempts an owner, which is the half of #570's ruling that
    # stands. It is recorded here too because the alternative to
    # recording it is never being able to answer the question. The conversation id is a hash that
    # includes the key that made it, so no later reader can trace a resident back to an account, and
    # the 24 h read that sized #570's cost had to reconstruct the holder by finding *other* rows served
    # by that machine whose caller was its owner. That derivation worked, and it was wrong for any pair
    # whose holder had no other traffic on the box. None where the resident was first recorded by a
    # router that predates this field, and for a caller with no account of its own.
    account_id: int | None = None


@dataclass
class _Pair:
    resident: _Resident | None = None


class ResidencyPlanner:
    """Per-(server, model) shadow state: who last ran, how big they are, what a turn costs them."""

    def __init__(self) -> None:
        self._pairs: dict[tuple[int, str], _Pair] = {}

    def clear(self) -> None:
        """Drop all shadow state (test isolation, and a cheap operator reset)."""
        self._pairs.clear()

    def forget_server(self, server_id: int) -> int:
        """End every residency claim on one machine (#406). Returns how many pairs were forgotten.

        The maintainer ruled on 2026-12-13 that a disabled server's residency ends with the disable.
        #570's owner-donor principle reads the other way here: a machine taken out of service is not
        donating anything, so the claim it was making on its engine cache stops being worth anybody's
        wait. Two things end with it. A caller standing for that pair stops being held — the re-ask
        inside #439's hold finds nothing resident and proceeds — and a later request that reaches the
        machine again is not made to wait out a horizon measured while it was switched off.

        This is the queue's neighbour, not the engine's state: what is loaded in the engine is
        `warmth`'s fact and stays there, and an enable re-asks the engine anyway (#328). Dropping the
        claim cannot strand a conversation either — the planner is a shadow of who last ran, and the
        next dispatch rewrites it.
        """
        doomed = [key for key in self._pairs if key[0] == server_id]
        for key in doomed:
            del self._pairs[key]
        return len(doomed)

    def decide(self, server_id: int, model: str, conv: ConvIdentity | None,
               *, now: float | None = None) -> ShadowDecision:
        """Would dispatching `conv` here interrupt a conversation worth protecting?

        Read-only: consults shadow state, mutates nothing, and cannot change an admission.
        """
        settings = get_settings()
        if not settings.conv_shadow_enabled or conv is None:
            return _NO_DECISION  # off, or the body carried no conversation identity: zero work
        now = now if now is not None else time.monotonic()
        resident = self._live_resident(server_id, model, now)
        if resident is None:
            # Nothing warm to protect on this pair yet, or idle past the resumability window: its
            # cache is gone in physical reality, so there is no residency left to defend.
            return _NO_DECISION
        if resident.conv_id == conv.conversation_id:
            return _NO_DECISION  # a continuation of the resident chain: nothing interrupted
        if resident.chain_chars < settings.conv_residency_floor_chars:
            return _NO_DECISION  # below the calibrated floor: rebuilding it is cheap (§3)

        turn_ms = resident.turn_ms
        if turn_ms is None:
            # No turn sample yet: a cache-deficit conversation pays roughly its own
            # re-prefill per turn, which is the cost the deficit turns are counted in.
            turn_ms = claims.prefix_cost_ms(resident.chain_chars, settings)

        remaining_ms = _horizon_ms(resident, settings) - (now - _ref(resident)) * 1000.0
        if remaining_ms <= 0:
            return _NO_DECISION  # the window has elapsed: fair interleaving resumes (§3)

        cap_ms = settings.conv_residency_hold_cap_s * 1000.0
        # The interrupter would wait out the horizon plus the resident's in-flight turn — the
        # batch drains at the boundary, it is not cut off mid-turn (no mid-turn preemption).
        hold_ms = int(min(remaining_ms + turn_ms, cap_ms))
        saved_ms = int(claims.prefix_cost_ms(resident.chain_chars, settings))
        return ShadowDecision(True, hold_ms, saved_ms, resident.conv_id)

    def hold_before_dispatch(self, server_id: int, model: str, conv: ConvIdentity | None, *,
                             context_length: int | None = None, pair_waiters: int = 0,
                             now: float | None = None, caller_account_id: int | None = None,
                             asked_owner_id: int | None = None,
                             held_ms: int = 0,
                             spare_slot: bool | None = None) -> ResidencyHold | None:
        """The acting path (#439, corrected by #441): may this arrival take the pair, or wait.

        #441 measured what the first shape of this function did on a live fleet and it was not what
        the ticket meant. Two defects, both fixed here:

        * The hold length was `window_s` **plus one turn cost per missing turn**, and the turn cost
          fell back to a full re-prefill of the resident's chain whenever its EMA was empty — which it
          always was, because `note_dispatch` rebuilt the resident every turn. A 584 KB chain on a
          250 ms/kchar rate priced its own turn at 146 s, the horizon came out at 498 s, and every
          hold was therefore pinned to the `hold_cap_s` ceiling. A caller waited 299.75 s.
        * The clock ran from the resident's **last completion**, so a conversation that had finished
          and gone quiet defended its cache for as long as one still generating. Nothing released the
          wait early either: the figure was computed once and slept out, and the only exit was the
          caller hanging up.

        What acts now, which is the shape the maintainer described:

        * **A slot the machine has free is used, not defended (#896).** If this arrival can be put in
          another execution slot, it is put in another execution slot and nothing is owed. See `spare_slot`
          below for what that rests on.
        * **In flight, protected.** While the resident's turn is running, and while the machine has no
          other slot for the arrival, the arrival waits. The turn
          is never cut off mid-message — there is no engine-level cancellation to do it with. What an
          arrival may be told *not* to pay for is the price test's business, not this bullet's: since #466
          a positive `conv_residency_enforce_ratio` asks the in-flight class the same question it asks the
          grace class, and a refusal sends the arrival to the queue behind that same turn.
        * **Finished, then a grace.** Once its turn completes, the resident keeps the pair for
          `conv_residency_grace_s` while it thinks — or for `conv_residency_owner_grace_s` when the claim
          belongs to the owner of this machine and the arrival is a different account (#714, #570's ruling
          ¶3: the donor's gap is the one that lengthens). Past that its claim is spent and the arrival goes
          through: holding a machine against a conversation that is not coming back defends nothing,
          and #438 measured what defending nothing costs.
        * **Ownership is capped by the window, and the window yields — with a floor under it.** A
          conversation's run ends when `conv_residency_window_s` of unbroken ownership **and**
          `conv_residency_min_replies` replies have both been met (#664: *"a residency should end
          when 60 seconds AND 3 replies have been met"*; #441 measured the clock half, #480 ruled the
          floor). Measured from when it took the pair, not a base that its turn cost inflates. Past the
          boundary the pair stops being defended *for* that conversation, including while its turn is
          still running: arrivals are told to go and queue, which puts them ahead of the owner's next turn
          instead of behind a re-ask that could never catch a gap between its turns (#446). The turn
          already in flight still runs to its end. Where the clock has fired but the floor has not been
          reached, the run keeps the pair and the caller is bounded by the owner's turn (in flight) or
          the remaining grace (finished) — the floor holds a claim open, it does not give it more time.
          Twenty quick replies inside the window are not a defect (#664): the window, not the turn count,
          is the ceiling on the engine time one conversation may claim.
        * **Waiters are counted, and they do not move the boundary (#446, read differently since #664).**
          `pair_waiters` answers how many requests other than this one and the pair's owner are standing
          for it — excluding the owner (its next turn is not somebody being starved by it) and the caller
          asking (the count has to be able to read 0, or a cap-length hold can never be told from one with
          a line behind it). #446 ruled that a contested claim ends at its floor; #664 reversed that, so
          the count is re-priced on every re-ask, recorded on every answer, and acted on nowhere. What
          protects a waiting conversation is the window itself: one window, plus the turn that was
          already running when it arrived.
        * **The caller re-asks.** `wait_ms` is the outer bound on *this* evaluation, not a promise of
          how long the wait lasts. The caller sleeps a slice and asks again, so a pair frees the moment
          the grace expires or the turn completes rather than when a pre-computed timer says so.

        `pair_waiters` (#446) is how many requests other than this one and the pair's owner are standing
        for this machine and model right now. It is handed in rather than looked up, because the queue is
        `routing/scheduler.py`'s and this module does not reach into it — the same discipline
        `evict_verdict` keeps with the pin table and the wait facts. The acting path re-counts on every
        re-ask and echoes the count it was given onto the answer, so the bound and the count on a row
        describe one evaluation.

        **`spare_slot` is #896's ruling (maintainer, 2026-12-17, option B), and it is read before anything
        that prices a hold.** The question it answers is "does this machine have an execution slot for *this*
        arrival **besides** the one the resident's prefix is parked in", and a `True` answer means the arrival
        is put in that slot instead of standing behind the conversation whose prefix is warm: a stand reserves
        one slot, not the machine. The resident's own slot is inside the count, generating or not — the
        ruling's words are "the resident keeps its slot (its prefix stays warm there) and the arrival occupies
        a different slot" — so a one-slot residency box never has a slot to spare and keeps every answer it
        gave before this rule. That is what makes this ruling narrow: it changes a box's behaviour from two
        slots up, and leaves #441, #632, #714, #664 and #624 exactly as they were on the one-slot machine
        most of the fleet and all of this module's history are written against. The premise is the maintainer's — a normal engine keeps **one prefix per
        slot**, so a second conversation in a second slot does not evict the resident's — and a box that
        keeps one prefix across N slots is named on the ticket as the engine's problem rather than being
        defended against, which is why this decline is unconditional and no per-machine fact gates it.
        `None` means the acting path could not ask the machine (no scheduler for it), and an unknown is
        never a no: the answer is what it was before this rule existed. Like `pair_waiters` the fact is
        re-counted on every re-ask, so a slot that frees mid-wait releases the caller — the machine keeps
        that slot for it under SPEC-F2's stand, so what ends is the wait for the *pair*, and #896's whole
        point is that a box with a place to put the arrival has nothing left to wait for.
        A residency box with N slots therefore serves N conversations, and the residency bounds below decide
        what happens when all N are busy: `conv_residency_hold_cap_s` is not a machine-idleness ceiling, and
        a two-slot box no longer serialises new conversations through it.
        The decline stays behind #624's expiry check above, because that ruling is about *whose* claim the
        pair still is and #896 does not touch it, and ahead of the floor, the capacity gate and the price
        question, because with a slot to spare there is no trade left to weigh.

        `conv_residency_deficit_turns` no longer feeds this path. It still shapes the shadow's
        counterfactual and #344's eviction window, which stay on #165's arithmetic so their history
        remains comparable; only the half that delays a request changed.

        Three rules from #439 are unchanged: capacity (a prefix that cannot fit the reported context
        window has no warm KV to defend, and an engine that reported nothing declines nothing), price
        (a positive `conv_residency_enforce_ratio` makes the hold pay for the cache it spends, and the
        default 0 leaves the decision to the operator who switched the machine on), and credit shape
        (`saved_ms` counts `conv_residency_credit_turns` re-prefills).

        **The price rule now reads every class of hold (#466's ruling, ¶4).** It used to sit in the grace
        branch alone, so a hold asked while the resident's own turn was running was granted without being
        weighed — the class that costs a caller most, and the one the gate therefore could not refuse.
        Both in-flight answers now pass `_price_gate`, the same arithmetic, and name their refusal
        `price-in-flight` rather than `price` so a reader can still tell the two trades apart; the default 0
        means no deployment changes behaviour until someone sets the knob. What the ruling's other half —
        that the ratio be re-derived in engine-work currency — is #610's, and nothing here pre-empts it:
        this is the same patience-bound weighing, asked of one more class.

        **A run that is over does not re-arm itself (#624 step 2, Option A, ruled 2026-12-13).** When the
        caller *is* the resident, the answer used to be "nothing owed" on every turn of a long run, which is
        the mechanism #624 measured — 99 replies over 847 s read as 98 "nothing owed" plus one boundary
        verdict, because the boundary verdict landed on whichever stranger happened to ask and the owner's
        next turn simply took the pair again. Now that arrival is asked the two conditions of #664's bound:
        if the run is over and another conversation is standing for the pair, the claim is deregistered, the
        answer is `claim-expired`, and the caller competes for the machine like any other arrival. Inside
        the window, below the reply floor, or with nobody waiting, the continuation is waved through exactly
        as before — the ruling did not shorten a single run.

        None answers "the question was not asked" — the global switch off, or no conversation
        identity — which is what lets the ledger keep "not evaluated" apart from "asked and
        admitted" (#66). Anything else is an answer, including one that imposes no wait.

        Nothing here sleeps: the caller holds, and this only answers for how long it may be.
        """
        settings = get_settings()
        if not settings.conv_residency_enabled or conv is None:
            return None  # off: zero work, and not a verdict either
        now = now if now is not None else time.monotonic()
        resident = self._live_resident(server_id, model, now)
        # #569: whose claim is this? Computed once here rather than at each answer, because every
        # answer this function gives is about the same resident, and an answer that named nobody's
        # account would be the only place a reader could ask the question. Two relations, never an
        # id: see `ResidencyHold` for why a relation and not an account. #765 adds the third, which
        # is about the caller rather than the holder and is what makes #632's population a read
        # instead of a guess.
        holder_same, holder_owner, caller_owner = _holder_relation(resident, caller_account_id,
                                                                   asked_owner_id)
        if resident is None:
            # Both relations are None here by construction — nobody is holding the pair — which is the
            # "unknown" answer, not "a stranger": #66.
            return ResidencyHold(None, None, None, None, holder_same_account=holder_same,
                                 holder_owns_asked=holder_owner, caller_owns_asked=caller_owner)
        if resident.conv_id == conv.conversation_id:
            # The relation is echoed here too: an account continuing its own pair is the one answer
            # where `holder_same_account` is True by construction, and a reader counting how many
            # residency answers were about the caller's own traffic needs it recorded rather than
            # inferred from which branch the row's other columns came from.
            #
            # **Unless its run is over** (#624 step 2, Option A). The branch below is the mechanism behind
            # #624's measurement — a conversation that takes the pair again is waved through before any rule
            # about its run is read, and `note_dispatch` preserves `owner_since` across its own turns, so a
            # run that passed its boundary kept answering itself "nothing owed" (98 of 99 turns over 847 s).
            # The ruling's fix is to stop treating a finished run as a continuation: the claim is deregistered
            # and this arrival competes for the machine instead of re-arming it.
            expired = self._expired_claim(resident, settings, now, pair_waiters)
            if expired is not None:
                claim_ms, claim_bound = expired
                self._expire_claim(server_id, model, resident, owned_ms=claim_ms,
                                   slice_bound=claim_bound, pair_waiters=pair_waiters)
                return ResidencyHold(None, None, None, HOLD_DECLINED_CLAIM_EXPIRED,
                                     pair_waiters=pair_waiters, holder_same_account=holder_same,
                                     holder_owns_asked=holder_owner, caller_owns_asked=caller_owner)
            return ResidencyHold(None, None, None, None, holder_same_account=holder_same,
                                 holder_owns_asked=holder_owner, caller_owns_asked=caller_owner)
        # #896 (maintainer, 2026-12-17, option B): the machine has a slot for *this* arrival besides the
        # resident's own, so the defended pair is not in its way and nothing is owed. Read ahead of the floor,
        # the capacity gate and #466's price question, because those three weigh a wait against a cache and
        # this caller has neither to weigh: it is going to be served either way, in a slot of its own. The
        # fact is handed in rather than looked up, and it is the acting path's job to have subtracted the
        # resident's slot from the machine's capacity — a machine whose only slot is free is a machine with
        # nothing to put this arrival in but the one being defended. `None` is "the acting path could not ask
        # the queue", and an unknown is never a no (#66) — an unmeasured machine keeps the answer it gave
        # before this rule existed.
        if spare_slot:
            # `pair_waiters` is deliberately not echoed here, unlike #624's answer above: the count is a
            # condition of that ruling and is no part of this one, and `residency_pair_waiters` is NULL by
            # rule wherever the caller never waited (docs/routing.md §10). The three relations do travel,
            # because they describe the claim this question was about, as on every other answer.
            return ResidencyHold(None, None, None, HOLD_DECLINED_SPARE_SLOT,
                                 holder_same_account=holder_same, holder_owns_asked=holder_owner,
                                 caller_owns_asked=caller_owner)
        if resident.chain_chars < settings.conv_residency_floor_chars:
            # The floor is a fact about the pair, not about the caller: this arrival may have a chain
            # several times `conv_residency_floor_chars` and still be waved through, because what would
            # have been defended is the resident's prefix and that one is cheap to rebuild (§3). #465.
            return ResidencyHold(None, None, None, HOLD_DECLINED_RESIDENT_BELOW_FLOOR,
                                 holder_same_account=holder_same, holder_owns_asked=holder_owner,
                                 caller_owns_asked=caller_owner)
        if _over_capacity(resident.chain_chars, context_length):
            return ResidencyHold(None, None, None, HOLD_DECLINED_CAPACITY,
                                 holder_same_account=holder_same, holder_owns_asked=holder_owner,
                                 caller_owns_asked=caller_owner)

        cap_ms = settings.conv_residency_hold_cap_s * 1000.0
        window_ms = settings.conv_residency_window_s * 1000.0
        owned_ms = (now - resident.owner_since) * 1000.0
        # #632 (#570's ruled owner clause): how much longer *this* warm claim may keep *this* caller out
        # of the machine its own account owns, after everything the caller has already waited. None when
        # the evaluation is not that population — see `_borrower_left_ms`. This is the one bound on this
        # path that is a fact about the caller and the holder together rather than about the machine, and
        # it is deliberately the narrowest thing in the file: ¶3 of the ruling caps what a borrower may
        # spend against the owner and leaves every other pair of accounts exactly as it was.
        borrower_left_ms = _borrower_left_ms(settings, caller_account_id, asked_owner_id,
                                             holder_same, holder_owner, held_ms)
        # #714 (#570's second ruled clause): **whose** think-gap this finished claim defends. The grace is
        # the second residency bound that asks who is waiting, and the two are the same principle pointed
        # at opposite costs — the bound above caps what a stranger's claim may cost the box's owner in
        # waiting, this one caps what a stranger's arrival may cost the owner in recomputation. It is the
        # remainder of this function's only use of an account: the window, the floor, the cap, the price
        # and the capacity gates above are all still facts about the pair, and SPEC-P1 still holds that no
        # request is reordered because of who owns the box. Nothing here reorders anything — it moves when
        # a claim stops being defended, which is why `holder_owns_asked` was already on every answer.
        grace_s = _owner_grace_s(settings, holder_same, holder_owner)
        # #446 (ruled 2026-11-29) read this count as a boundary: a pair with somebody standing for it was
        # contested, and a contested claim ended at its floor. #664 (maintainer, 2026-12-11) reversed
        # that — *"regardless of waiters, a residency should end when 60 seconds AND 3 replies have been
        # met"* — so the count is no longer a condition on the run. It is still counted, still echoed onto
        # every answer, and still stored as `residency_pair_waiters`, because it is the only way a reader
        # can tell a 40 s wait that held off a queue from a 40 s wait nobody was standing behind.
        released, slice_bound = _slice_state(resident, settings, owned_ms)

        if resident.finished_at is None:
            # In flight. A completion that never arrives — client abort, engine error, a request that
            # died before its completion was recorded — would otherwise make a machine unclaimable
            # forever, and no arrival is ever held past the cap anyway. So a flag older than the cap
            # has spent its claim: whoever is waiting has already paid the fleet's worst-case wait for
            # a turn we can no longer prove is running.
            if (now - resident.dispatched_at) * 1000.0 >= cap_ms:
                return ResidencyHold(None, None, None, HOLD_DECLINED_CAP_SPENT,
                                     pair_waiters=pair_waiters, holder_same_account=holder_same,
                                     holder_owns_asked=holder_owner, caller_owns_asked=caller_owner)
            if released:
                # #446: the run is spent, and saying so is what makes the bound a cap rather than a
                # number a busy owner walks straight past. Measured on the live fleet, every release
                # branch below sits *between* the owner's turns, and an agent loop dispatches its next
                # turn at the instant its last one completes — 88 of 88 gaps under 2 s, median about
                # zero — so an arrival never saw one. Returning the cap here instead made a late
                # waiter pay *more* than an early one: the fleet's waits split into eight at 60—80 s
                # (arrived inside the run, released at its boundary) and thirteen at 84—294 s (arrived
                # after it), with three of those at the ceiling.
                #
                # Declining does not preempt the turn in flight, which is the rule that stays: the
                # resident's message runs to its end. What changes is where the arrival waits — it
                # goes to the scheduler's queue, behind the turn in flight and *ahead of the owner's
                # next turn*, which it would otherwise have lost to a 250 ms poll against a gap that
                # does not exist. The slice is thereby a yield to the next conversation, and one
                # conversation was measured holding a pair for 148 s of a 60 s setting.
                #
                # One ending writes itself now, and it is the clock's: `window-elapsed`. Rows from the
                # builds between #480 and #664 may instead read `turns-elapsed` (the run hit its reply
                # cap) or `pair-contended` (a queue ended it at the floor); both names stay readable in
                # `DECLINED_BY_LEGACY` rather than being rewritten, because a ledger is history and a
                # reader of it should be able to see which rule a past build was applying.
                log.info("conv_residency_slice_end", server_id=server_id, model=model,
                         conv_id=resident.conv_id, run_replies=resident.run_replies,
                         owned_s=round(owned_ms / 1000.0, 1), bound_by=slice_bound,
                         pair_waiters=pair_waiters)
                return ResidencyHold(None, None, None, HOLD_DECLINED_WINDOW,
                                     pair_waiters=pair_waiters, holder_same_account=holder_same,
                                     holder_owns_asked=holder_owner, caller_owns_asked=caller_owner)
            # #632 (#570 ¶3/¶4): the caller's total against *this* borrower's claim is spent. The run
            # keeps the pair — it is the caller's claim on the machine that ends, not the resident's, and
            # the turn in flight still runs to its end — and the caller goes to the scheduler's queue,
            # behind that turn and ahead of the borrower's next turn, exactly as #446's release works.
            # Placed after `cap-spent` and after `released` on purpose: ¶4 rules that a stale in-flight
            # claim, and a run the clock already ended, are each the earlier news about this pair, and the
            # row should blame the first of them.
            if borrower_left_ms is not None and borrower_left_ms <= 0:
                return _borrower_decline(pair_waiters, holder_same, holder_owner, caller_owner)
            if slice_bound is not None:
                # #480's floor, now half of an AND: the clock has fired, but this run has not yet been
                # given the turns the ruling says a run must get before its machine may be taken away
                # (`conv_residency_min_replies`). The floor wins, and
                # what the caller is told to wait is the shortest thing that actually bounds the wait —
                # the owner's own turn — not the boundary number, which has already expired. The caller
                # re-asks there, and either the run reaches the floor and this branch stops applying, or
                # the turn never finishes and the `cap-spent` check above releases the pair. A run of 1
                # or 2 replies therefore costs a waiter one turn, not the fleet's ceiling.
                #
                # Only a *measured* turn, though (#446). When this conversation has no turn EMA — its
                # first turn has been running since before this router started, or it is the only turn it
                # has ever had — there is nothing that bounds this wait, and the honest answer is the
                # caller's ceiling with the reason named, not a re-prefill of the resident's chain
                # standing in for a turn. That substitution is what #441 found at the horizon (a 584 KB
                # chain pricing its own turn at 146 s, pinning every hold to 300 s) and what #446 closes
                # on the floor half.
                wait_ms, bound_by = _turn_bound(resident, cap_ms, _borrower_bounds(borrower_left_ms))
                _report_floor(resident, server_id=server_id, model=model,
                              floor_replies=settings.conv_residency_min_replies,
                              slice_bound=slice_bound, wait_bound=bound_by, wait_ms=wait_ms,
                              pair_waiters=pair_waiters)
                saved_ms = _saved_ms(resident, settings)
                if _price_gate(saved_ms, wait_ms, settings):
                    # #466's ruling ¶4, on the branch that used to hand out this class of hold whatever it
                    # cost. Declining does not preempt the turn in flight — that rule is untouched — it stops
                    # *this* arrival paying for it, and the arrival goes to the scheduler's queue behind it.
                    # No `bound_by`: the row did not wait, and the vocabulary above keeps
                    # `residency_wait_bound` NULL on a row that did not wait — "nothing bounded it" and
                    # "the bound was short" are different facts.
                    return ResidencyHold(None, saved_ms, resident.conv_id,
                                         HOLD_DECLINED_PRICE_IN_FLIGHT, pair_waiters=pair_waiters,
                                         holder_same_account=holder_same,
                                         holder_owns_asked=holder_owner,
                                         caller_owns_asked=caller_owner)
                return ResidencyHold(wait_ms, saved_ms, resident.conv_id, None,
                                     bound_by=bound_by, pair_waiters=pair_waiters,
                                     holder_same_account=holder_same, holder_owns_asked=holder_owner,
                                     caller_owns_asked=caller_owner,
                                     borrower_left_ms=borrower_left_ms)
            # Never preempted mid-message, and the run still has room in every half: the bound reported
            # is the clock half, because it is the only half with a timestamp — the reply half ends at a
            # turn, and a turn has no time until it is measured. That is not a loss: `wait_ms` is an outer
            # bound on *this* evaluation, the caller re-asks at it, and the re-ask is where a reply
            # boundary becomes visible. Reporting a figure derived from an unmeasured turn count would be
            # reporting a wait the router invented.
            wait_ms, bound_by = _tightest(
                ((HOLD_BOUND_WINDOW, window_ms - owned_ms), *_borrower_bounds(borrower_left_ms)), cap_ms)
            saved_ms = _saved_ms(resident, settings)
            if _price_gate(saved_ms, wait_ms, settings):
                # The ordinary in-flight hold: the class #466's ruling names by name, and the one this gate
                # could not reach before. Its bound is the window's clock half, which is how the ticket's
                # 58.1 s wait was bought — a caller standing behind a turn that has no measurement yet, on a
                # pair whose run still had room.
                return ResidencyHold(None, saved_ms, resident.conv_id,
                                     HOLD_DECLINED_PRICE_IN_FLIGHT, pair_waiters=pair_waiters,
                                     holder_same_account=holder_same,
                                     holder_owns_asked=holder_owner,
                                     caller_owns_asked=caller_owner)
            return ResidencyHold(wait_ms, saved_ms, resident.conv_id, None,
                                 bound_by=bound_by, pair_waiters=pair_waiters,
                                 holder_same_account=holder_same, holder_owns_asked=holder_owner,
                                 caller_owns_asked=caller_owner,
                                 borrower_left_ms=borrower_left_ms)

        grace_left_ms = (resident.finished_at + grace_s) * 1000.0 - now * 1000.0
        if grace_left_ms <= 0:
            # The resident used the engine, finished, and has not come back. Its prefix is still warm,
            # but defending it against an arrival that is here now is the trade this fleet already
            # refused by not arriving. Which gap ran out is not a new column: the two holder relations on
            # this answer say whether the longer one applied (#714), so `grace-spent` after the owner's 30 s
            # and after a guest's 10 s are told apart from the row rather than from a third name here.
            return ResidencyHold(None, None, None, HOLD_DECLINED_GRACE, pair_waiters=pair_waiters,
                                 holder_same_account=holder_same, holder_owns_asked=holder_owner,
                                 caller_owns_asked=caller_owner)
        if released:
            # Grace and the window both apply, and the window is the earlier news: this conversation has
            # had its run whatever the grace says. Since #664 "its run" is the clock *and* the reply
            # floor together, so a conversation that took three slow turns to that floor keeps the pair
            # through its grace even though the clock expired, and one that reached both halves yields
            # with most of the grace unused. Nothing here is chosen from a queue: the waiters on the pair
            # are counted and recorded, and they no longer move the boundary.
            log.info("conv_residency_slice_end", server_id=server_id, model=model,
                     conv_id=resident.conv_id, run_replies=resident.run_replies,
                     owned_s=round(owned_ms / 1000.0, 1), bound_by=slice_bound,
                     pair_waiters=pair_waiters)
            return ResidencyHold(None, None, None, HOLD_DECLINED_WINDOW,
                                 pair_waiters=pair_waiters, holder_same_account=holder_same,
                                 holder_owns_asked=holder_owner, caller_owns_asked=caller_owner)
        # #632: read again between the resident's turns, for the same reason the boundaries above are
        # read twice — the ruling speaks about the seconds a caller is *kept out*, and a caller that
        # arrived during the gap can exhaust them without the run ever changing hands.
        if borrower_left_ms is not None and borrower_left_ms <= 0:
            return _borrower_decline(pair_waiters, holder_same, holder_owner, caller_owner)

        saved_ms = _saved_ms(resident, settings)
        if slice_bound is not None:
            # #480's floor, read between turns this time: a boundary has fired inside the floor, so the
            # run keeps the pair, and the only boundary still in front of it is the grace. No arrival is
            # told to wait longer than the grace or the cap, whichever is sooner — the floor holds a
            # claim, it does not invent time for it.
            wait_ms, bound_by = _tightest(
                ((HOLD_BOUND_GRACE, grace_left_ms), *_borrower_bounds(borrower_left_ms)), cap_ms)
            _report_floor(resident, server_id=server_id, model=model,
                          floor_replies=settings.conv_residency_min_replies,
                          slice_bound=slice_bound, wait_bound=bound_by, wait_ms=wait_ms,
                          pair_waiters=pair_waiters)
        else:
            # The earliest moment this claim definitively ends: the grace, the cap, or the ownership
            # boundary — whichever comes first. Reporting a bound longer than the claim would be reporting
            # a wait the caller might have to pay for a reason that has already expired.
            wait_ms, bound_by = _tightest(
                ((HOLD_BOUND_GRACE, grace_left_ms), (HOLD_BOUND_WINDOW, window_ms - owned_ms),
                 *_borrower_bounds(borrower_left_ms)), cap_ms)
        if _price_gate(saved_ms, wait_ms, settings):
            return ResidencyHold(None, saved_ms, resident.conv_id, HOLD_DECLINED_PRICE,
                                 pair_waiters=pair_waiters, holder_same_account=holder_same,
                                 holder_owns_asked=holder_owner, caller_owns_asked=caller_owner)
        return ResidencyHold(wait_ms, saved_ms, resident.conv_id, None, bound_by=bound_by,
                             pair_waiters=pair_waiters, holder_same_account=holder_same,
                             holder_owns_asked=holder_owner,
                             caller_owns_asked=caller_owner, borrower_left_ms=borrower_left_ms)

    def _expired_claim(self, resident: _Resident, settings: Settings, now: float,
                       pair_waiters: int) -> tuple[float, str] | None:
        """Is this conversation's own run over, and is anybody waiting for the pair it would re-arm?

        Returns `(owned_ms, slice_bound)` when the claim has expired and None when the arrival is an
        ordinary continuation. Exactly the ruling's two conditions, plus its ¶3 condition:

        * **The run is over.** `_slice_state` is #664's ruled pair — `conv_residency_window_s` of unbroken
          ownership **and** `conv_residency_min_replies` replies — so nothing here ends a run early. That is
          the difference between this and `pair-contended`, which #664 retired for ending runs on a knock,
          and the reason no new setting is introduced: the boundary is the one every residency run already
          has. Nothing is added for a short chain either — below `conv_residency_floor_chars` the claim
          already defends nothing worth waiting for, which is what the branch below this one says to a
          stranger, so erasing it there costs nothing and inventing an exemption would only make the
          expiry harder to count.
        * **Someone is genuinely waiting** (¶3 of the ruling: *"the expiry only fires when someone is
          genuinely waiting"*). `pair_waiters` is the count the acting path is already handed, and it
          excludes both this conversation and the caller asking, so a positive figure is another
          conversation standing for this pair. With 0 the expiry is not fired: an uncontested erasure would
          end a warm run to hand the machine to nobody, which is the cost #441 was built to stop and no
          ruling asked for. The count is the same per-machine figure #446 ruled descriptive — #499's open
          question about how far a residency decision reaches across machines is not answered here either,
          and a waiter parked on another box does not trigger this any more than it moves the boundary.

        Neither gate is a guess about who wins the pair. This only answers whether the claim still stands;
        the queue decides the rest with the ladder it already runs (#624's own list of what is *not* up for
        review: SPEC-P1 stands, capability gates stay ahead of it).
        """
        if pair_waiters <= 0:
            return None
        owned_ms = (now - resident.owner_since) * 1000.0
        released, slice_bound = _slice_state(resident, settings, owned_ms)
        if not released or slice_bound is None:
            return None
        return owned_ms, slice_bound

    def _expire_claim(self, server_id: int, model: str, resident: _Resident, *, owned_ms: float,
                      slice_bound: str, pair_waiters: int) -> None:
        """Deregister a finished run's claim on one pair (#624 step 2, Option A).

        Clearing is what makes the word "freed" mean something, which is the sub-question #624 put to the
        maintainer: *"when a claim expires, does the former resident stay the resident until someone else
        takes the pair, or is it cleared at expiry?"* — and Option A is "cleared". The same answer settles
        the ruling's other half, *"does it re-enter as a fresh claim, or inherit what it had?"*: the next
        `note_dispatch` writes a `_Resident` with its own `owner_since` and `run_replies` 1, so an
        interrupted run comes back as a new run and its window is its own. What the pair keeps is the
        `_Pair` row itself, and what the conversation keeps is its warm prefix on the engine: `warmth`
        owns what is loaded, and this module has never told an engine to unload anything (#406's disable
        read says so explicitly).

        Nothing is *pushed* at the waiting conversation, and that is deliberate. The hand-over travels on
        two existing doors: the waiter re-asks on its own cadence (#441's `_HOLD_POLL_MS`) and finds nobody
        resident, and the former resident joins the queue, whose `enqueue` re-runs this machine's dispatch.
        A planner→scheduler channel would be a new coupling for a gain of at most one poll slice, and
        `forget_server` has always worked the same pull-only way — its docstring says a caller "stops being
        held — the re-ask inside #439's hold finds nothing resident and proceeds".

        The comparison before clearing is not defensive padding. Two arrivals can be answered between one
        turn completing and the next being noted, and a claim that has already been rewritten belongs to
        whoever wrote it — deleting that would end a run this function was never told about.
        """
        pair = self._pairs.get((server_id, model))
        if pair is None or pair.resident is not resident:
            return
        pair.resident = None
        log.info("conv_residency_claim_expiry", server_id=server_id, model=model,
                 conv_id=resident.conv_id, run_replies=resident.run_replies,
                 owned_s=round(owned_ms / 1000.0, 1), bound_by=slice_bound,
                 pair_waiters=pair_waiters)

    def _live_resident(self, server_id: int, model: str, now: float) -> _Resident | None:
        """The resident this pair still has a cache for, with #165's idle-expiry applied.

        Shared by `decide` and the #344 eviction read so both answer "is anything resident here?" from
        one rule: a pair idle past `conv_ttl_s` has lost its cache in physical reality, so the entry
        is dropped and there is nothing left to protect or to evict (mirrors the Phase-1 identity
        rule).
        """
        key = (server_id, model)
        pair = self._pairs.get(key)
        if pair is None or pair.resident is None:
            return None
        resident = pair.resident
        ref = resident.finished_at if resident.finished_at is not None else resident.dispatched_at
        if (now - ref) > get_settings().conv_ttl_s:
            self._pairs.pop(key, None)
            return None
        return resident

    def resident_conv(self, server_id: int, model: str, *,
                      now: float | None = None) -> str | None:
        """The conversation this pair is warm for right now, or None (#446).

        The acting path needs exactly one fact from the planner to ask the queue its #446 question:
        *whose* conversation is holding the pair, so it can name the waiter not to count. The alternative
        — handing `hold_before_dispatch` the queue and letting this module walk both — would put the
        residency rule in charge of reading the scheduler, which is the coupling `evict_verdict` was
        written to avoid. So this method exists to expose one field of one resident, and nothing else.

        It answers from `_live_resident`, so it says None for a pair whose cache is gone for the same
        reason the hold does: an idle-expired resident is neither defended nor worth waiting behind, and
        a count that excluded a conversation the planner has already forgotten would be counting nobody.
        `now` follows the other reads for that reason: a caller passing a synthetic clock (a test) must
        not have its resident expired by the wall clock, and a caller passing nothing gets
        `time.monotonic()`, which is what the acting path wants.
        """
        resident = self._live_resident(server_id, model, now if now is not None else time.monotonic())
        return resident.conv_id if resident is not None else None

    def live_conv_ids(self, *, now: float | None = None) -> set[str]:
        """Which conversations hold a live residency claim right now (#629).

        The conversation identity registry asks this before it forgets anything. A claim is only
        meaningful while the identity underneath it exists: an evicted holder's next turn resumes cold,
        which is the exact waste the claim was raised to prevent, so the registry spares whatever this
        answers — its idle window and its defensive ceiling both.

        The answer is one rule shared with `protection_left_ms`, for every pair at once: a resident is
        claimed while its cache is still being defended — inside `conv_ttl_s` of its last activity, at
        or above `conv_residency_floor_chars`, and inside its horizon. Below the floor no hold is ever
        raised (§3), and past the horizon fair interleaving has resumed, so neither is a claim and
        neither is spared.

        **Non-mutating**, unlike `_live_resident`: this is a read handed to another module's eviction,
        and it must not pop the idle pairs `_evict` owns. It walks every pair, so it is called on the
        sweep cadence and at a drop, never once per request. `now` follows the other residency reads:
        a test passing a synthetic clock must not have its claim judged by the wall clock, and the
        registry passes nothing.
        """
        settings = get_settings()
        now = time.monotonic() if now is None else now
        claimed: set[str] = set()
        for pair in self._pairs.values():
            resident = pair.resident
            if resident is None or resident.chain_chars < settings.conv_residency_floor_chars:
                continue
            idle = now - _ref(resident)
            if idle > settings.conv_ttl_s or idle * 1000.0 >= _horizon_ms(resident, settings):
                continue
            claimed.add(resident.conv_id)
        return claimed

    def protection_left_ms(self, server_id: int, model: str, *,
                           now: float | None = None) -> float | None:
        """How much of this pair's residency window is still running, or None if there is none.

        #344's "outside the residency window" condition, asked of a model this request is *not*
        continuing: the window #165 would hold a conversation in is exactly the period during which
        that model is not free to push out. Below the residency floor the hold is not worth having
        (§3), so a small resident is not protected and eviction may price it; past the horizon fair
        interleaving resumes, which is also the answer here.
        """
        settings = get_settings()
        now = now if now is not None else time.monotonic()
        resident = self._live_resident(server_id, model, now)
        if resident is None or resident.chain_chars < settings.conv_residency_floor_chars:
            return None  # nothing resident, or below the floor where a hold is worth having (§3)
        left_ms = _horizon_ms(resident, settings) - (now - _ref(resident)) * 1000.0
        return left_ms if left_ms > 0 else None

    def evict_verdict(self, server_id: int, rival: str, *, rival_inflight: int,
                      rival_pinned: bool, rival_waiters: int, wanted_waiters: int,
                      wanted_waited_s: float, cooldown: str,
                      now: float | None = None) -> EvictionDecision | None:
        """Would pushing `rival` out to load the wanted model be worth the swap (#344)?

        Evaluation only, the same contract `decide` keeps: it reads the residency pair and the facts
        the caller gathered at the dispatch boundary, mutates nothing, and cannot change an admission.
        It is deliberately handed those facts rather than reaching for the scheduler, the pin table or
        #333's guard itself — `routing/` does not decide which of them a caller has already consulted,
        and the candidate walk has all of them in hand at this point.

        The order is the ticket's rule, cheapest test first: **"genuinely unused"** (in flight →
        pinned → wanted by a waiter → inside its residency window), then **#333's thrash timer**
        (#313's answer makes that a hard condition, not a preference), then the **price**. A verdict
        that fails a condition carries no price, because nothing was weighed.

        `wanted_waited_s` is the *seconds* the caller read from `ServerScheduler.wait_facts` — the
        summed accrued wait of the live waiters on this machine wanting the wanted model — and it is
        converted to milliseconds here because the ledger column is a duration in ms, like every other
        timing column on the row.
        """
        settings = get_settings()
        if not settings.model_evict_shadow_enabled:
            return None  # off: zero work, not a different answer (#66)
        now = now if now is not None else time.monotonic()
        if rival_inflight > 0:
            return EvictionDecision(VERDICT_INFLIGHT, rival, None,
                                    int(wanted_waited_s * 1000), wanted_waiters)
        if rival_pinned:
            return EvictionDecision(VERDICT_PINNED, rival, None,
                                    int(wanted_waited_s * 1000), wanted_waiters)
        if rival_waiters > 0:
            return EvictionDecision(VERDICT_WANTED, rival, None,
                                    int(wanted_waited_s * 1000), wanted_waiters)
        if self.protection_left_ms(server_id, rival, now=now) is not None:
            return EvictionDecision(VERDICT_WINDOW, rival, None,
                                    int(wanted_waited_s * 1000), wanted_waiters)
        if cooldown:
            return EvictionDecision(VERDICT_COOLDOWN, rival, None,
                                    int(wanted_waited_s * 1000), wanted_waiters)

        # Priced, and only from a measurement: the chain the residency planner saw on this pair is
        # what a pushed-out conversation would rebuild, and telemetry off means that number does not
        # exist. Guessing a size would put a price in the ledger nobody measured (#66).
        resident = self._live_resident(server_id, rival, now)
        saved_ms = int(wanted_waited_s * 1000)
        if resident is None or resident.chain_chars <= 0:
            return EvictionDecision(VERDICT_UNKNOWN, rival, None, saved_ms, wanted_waiters)
        cost_ms = int(claims.prefix_cost_ms(resident.chain_chars, settings))
        verdict = VERDICT_EVICT if saved_ms >= _EVICT_ENFORCE_RATIO * cost_ms else VERDICT_COSTLY
        return EvictionDecision(verdict, rival, cost_ms, saved_ms, wanted_waiters)

    def note_dispatch(self, server_id: int, model: str, conv: ConvIdentity | None, *,
                      account_id: int | None = None, now: float | None = None) -> None:
        """Record that `conv` has taken the pair: it is the conversation a later arrival
        would interrupt.

        `account_id` (#569) is which account the dispatching credential belongs to. It is recorded
        here and nowhere else because this is the only moment the fact exists in a form that can be
        kept: the conversation id is a hash that folds in the key that made it, so once the request is
        over there is nothing to trace it back from, and `caller_is_owner` names only the *serving*
        machine's owner. Two claim-bounds read it (#632's cap, #714's owner grace) and nothing ranks with
        it — #570 ruled that an owner is neither exempt nor reordered, and this changes no answer beyond
        the two bounds it names. It exists so the ledger can say whose claim a wait was defending.
        """
        # All three readers of the pair table gate this fill: #165's `decide` and #439's
        # `hold_before_dispatch` read who is resident, and #344's eviction price reads how big that
        # resident's chain is. Recording while only #344 is on therefore costs memory and changes
        # nothing `decide` can see — it is gated separately. Enforcement is in the list because the
        # acting path is the one reader that a missing row would silently defeat: an operator who
        # switched residency on without the shadow would get a machine that never holds anything.
        settings = get_settings()
        if not (settings.conv_shadow_enabled or settings.model_evict_shadow_enabled
                or settings.conv_residency_enabled) or conv is None:
            return
        now = now if now is not None else time.monotonic()
        key = (server_id, model)
        previous = self._pairs.get(key)
        prior = previous.resident if previous is not None else None
        if prior is not None and prior.conv_id == conv.conversation_id:
            # The same conversation taking its own pair again: its turn EMA and its ownership run
            # survive. #441 measured what replacing them cost — a fresh `_Resident` reset the EMA to
            # None on every turn, so the acting path priced the resident's turn as a *full re-prefill
            # of its chain* (146 s for a 584 KB one), which pinned every hold to the ceiling.
            prior.chain_chars = conv.chain_chars
            prior.dispatched_at = now
            prior.finished_at = None
            if prior.account_id is None:
                # Fill it, never overwrite it: the run's ownership is the account that *took* the pair,
                # and a continuation cannot change that. Filling is what lets a pair this build took
                # over from an older one — where the resident was created with no account — become
                # answerable from the turn that continues it.
                prior.account_id = account_id
            self._pairs[key] = _Pair(resident=prior)
        else:
            self._pairs[key] = _Pair(resident=_Resident(
                conv_id=conv.conversation_id, chain_chars=conv.chain_chars,
                dispatched_at=now, finished_at=None, turn_ms=None, owner_since=now,
                account_id=account_id,
            ))
        if len(self._pairs) > _MAX_PAIRS:
            self._evict(now)

    def note_completion(self, server_id: int, model: str, conv_id: str | None, *,
                        ok: bool, latency_ms: int, account_id: int | None = None,
                        now: float | None = None) -> None:
        """Record the end of a turn: it re-warms the resident chain and supplies the turn-cost
        sample the horizon is built from. The residency clock moves on every attempt — the pair
        starts owing its turns whenever it last used the engine, served or not — but only served
        turns feed the EMA, because a failed attempt produced no work worth defending.

        `account_id` (#569) fills a resident this call has to create. A completion can arrive for a
        pair the dispatch note never wrote — the shadow was switched on mid-run, the entry aged out,
        or a turn was recorded before its own dispatch was — and a resident invented here is one whose
        holder would otherwise stay unknown forever, on the very pair that has just proven it is warm.
        """
        settings = get_settings()
        if not (settings.conv_shadow_enabled or settings.model_evict_shadow_enabled
                or settings.conv_residency_enabled) or conv_id is None:
            return
        now = now if now is not None else time.monotonic()
        pair = self._pairs.setdefault((server_id, model), _Pair())
        resident = pair.resident
        if resident is None or resident.conv_id != conv_id:
            resident = _Resident(conv_id=conv_id, chain_chars=0, dispatched_at=now,
                                 finished_at=now, turn_ms=None, owner_since=now, run_replies=1,
                                 account_id=account_id)
            pair.resident = resident
        else:
            resident.finished_at = now
            # #480: one more turn this conversation has taken on this pair. Counted for a failed attempt
            # too, because the attempt still used the engine and the warm prefix it re-warms, and because
            # the alternative — counting only served turns — would let a conversation whose every turn
            # errors sit inside the reply floor forever, holding a machine for a run that answered nobody.
            resident.run_replies += 1
        if ok and latency_ms > 0:
            resident.turn_ms = latency_ms if resident.turn_ms is None else (
                (1 - _ALPHA) * resident.turn_ms + _ALPHA * latency_ms
            )

    def _evict(self, now: float) -> None:
        """Keep the shadow table bounded: drop idle pairs, then the least recently active."""
        ttl = get_settings().conv_ttl_s
        for key, pair in list(self._pairs.items()):
            resident = pair.resident
            if resident is None:
                self._pairs.pop(key, None)
                continue
            ref = resident.finished_at if resident.finished_at is not None else resident.dispatched_at
            if (now - ref) > ttl:
                self._pairs.pop(key, None)
        if len(self._pairs) > _MAX_PAIRS:
            surplus = len(self._pairs) - _MAX_PAIRS
            oldest = sorted(self._pairs.items(), key=lambda kv: _last_active(kv[1]))[:surplus]
            for key, _pair in oldest:
                self._pairs.pop(key, None)


def _holder_relation(resident: _Resident | None, caller_account_id: int | None,
                     asked_owner_id: int | None) -> tuple[bool | None, bool | None, bool | None]:
    """Whose warm claim the caller is waiting behind, as three relations (#569, #765).

    `holder_same_account`: is this the caller's *own* other conversation holding the pair — a single
    account interrupting itself, which is the ordinary case the mechanism exists for.
    `holder_owns_asked`: is the holder the owner of the machine the question was asked about — so that
    its negation is half of #570's capped population, one account's claim against somebody else's box.
    `caller_owns_asked` (#765): is the **caller** that box's owner. The other two cannot answer it, and
    the cap's predicate needs it: `holder_owns_asked is False` holds equally for a stranger waiting
    behind another stranger on that box, which #570's ruling ¶3 leaves unchanged. It is computed whether
    or not anything is resident, because it is a fact about the caller and the box rather than about the
    holder — a row that residency declined for want of a resident can still say whose machine it was.

    None is not an account id, and that is the point. #206 keeps `owner_id` out of anything a grantee
    reads, and the ledger listing is read by grantees; a column that named an account would make every
    residency read a disclosure. A relation answers the question the cap needs without naming anyone.
    `caller_is_owner` (#471) set this precedent on the same row.

    The two holder relations are None where the fact does not exist rather than where it is false: no
    resident at all, a resident first recorded by a router that did not note accounts, and a caller with
    no account of its own (a keyless request under #208, whose `user_id` is None by design). Collapsing
    those to False would make "the holder is a stranger" out of "nobody could say", which is how a
    derived share becomes a fabricated one (#66). `caller_owns_asked` is None only where one of its two
    sides is missing — no caller account, or a machine whose owner the router could not read.
    """
    caller_owner = (caller_account_id == asked_owner_id
                    if caller_account_id is not None and asked_owner_id is not None else None)
    if resident is None or resident.account_id is None:
        return None, None, caller_owner
    same = resident.account_id == caller_account_id if caller_account_id is not None else None
    owner = resident.account_id == asked_owner_id if asked_owner_id is not None else None
    return same, owner, caller_owner


def _ref(resident: _Resident) -> float:
    """The moment this resident's residency clock runs from: its last completion, or its dispatch."""
    return resident.finished_at if resident.finished_at is not None else resident.dispatched_at


# Canonical characters per token, for the capacity test only. Agent transcripts and JSON tool
# payloads sit near 4. The margin below is what makes the test a guard rather than a guess: a
# chain this divisor calls short can still be longer in tokens (digit-heavy or code-heavy text
# tokenizes near 1 char/token), and #437 measured engines whose own token counts are off by two
# orders of magnitude, so nothing that protects a conversation should depend on those being right.
_CHARS_PER_TOKEN = 4.0
_CAPACITY_MARGIN = 1.25


def _over_capacity(chain_chars: int, context_length: int | None) -> bool:
    """Can this prefix not fit the pair's reported context window (#439)?

    True only on a clear overshoot. `context_length` None means the engine reported nothing, and an
    unknown window declines nothing rather than guessing. A conversation larger than the window has
    no warm prefix to defend — the cache is gone by construction — so holding a machine for it would
    spend somebody's wait for a benefit that cannot exist.
    """
    if not context_length or context_length <= 0:
        return False
    return chain_chars / _CHARS_PER_TOKEN > context_length * _CAPACITY_MARGIN


def _price_gate(saved_ms: int, wait_ms: int | None, settings: Settings) -> bool:
    """#466's ruling ¶4: the one price test, asked of **every** hold class.

    True when the hold is worth less than `conv_residency_enforce_ratio` times the waiting it buys. The
    comparison is the one the grace branch has written since #438; what #466's ruling changes is who is
    asked, and the answer it makes is the same in either branch — the caller does not wait for this pair.

    Two things this deliberately does not do:

    * It does not decide the currency. Both sides are milliseconds, which #610 rules is the wrong unit and
      #438 measured as 4.7× off on one box; re-basing them onto engine work is #610's open half and this
      helper is where it will land, in one place, rather than in two branches that could then disagree.
    * It does not turn itself on. A ratio of 0 — the shipped default — answers False always, so a fleet that
      has not chosen a price still gets holds exactly as before. That is why extending the gate to the
      in-flight class is not a behaviour change on any deployment that has not set the knob, and why #466's
      measured 8.5× hold still ships as a hold at the default.

    `wait_ms` is the bound this evaluation reported, not a promise of the whole wait: the caller re-asks, so
    a hold that fails the test on one pass may be taken on the next once the resident's turn has been
    measured. The bound is what the ruling prices against because it is what the caller was told. A missing
    bound answers False — an absent figure is never a reason to refuse someone's hold, which is the same
    direction every other gate in this module takes when the engine has told it nothing.
    """
    ratio = settings.conv_residency_enforce_ratio
    return ratio > 0 and wait_ms is not None and saved_ms < ratio * wait_ms


def _saved_ms(resident: _Resident, settings: Settings) -> int:
    """The re-prefill a hold is buying, in ms: the resident's chain at the fleet's prefill rate.

    `conv_residency_credit_turns` shapes it (#439), so the figure a row carries is the same one the
    enforce ratio weighs a wait against. Both `decide` and the acting path answer for the same cache,
    and two copies of this arithmetic would be two numbers in the ledger for one thing.
    """
    return int(claims.prefix_cost_ms(resident.chain_chars, settings,
                                     turns=settings.conv_residency_credit_turns))


# There used to be a `_turn_ms` here: "one turn of this resident, measured or estimated", where the
# estimate was a full re-prefill of its chain at the calibrated rate. #446 removed it. Its only caller
# was the acting path's floor branch, and an estimate standing in for a turn is exactly the figure #441
# found making every hold on the live fleet reach the ceiling — so the acting path now bounds a wait only
# by a measured turn (`_turn_bound`), and where there is no measurement it says `hold-cap` instead of
# naming a number it did not have. `decide` and `_horizon_ms` keep their own fallback: that is #165 §3's
# shadow counterfactual, and its history stays comparable precisely because it did not change.


def _owner_grace_s(settings: Settings, holder_same_account: bool | None,
                   holder_owns_asked: bool | None) -> float:
    """The think-gap a finished claim defends, in seconds — and since #714, whose gap it is.

    #570's ruling ¶3 and #714's ruling (maintainer, 2026-12-14 comment 24587) together make the grace the
    second residency bound that asks who is waiting. Both rulings are about the same principle — *"the
    owner should never get punished for sharing, they are only donating idle capacity"* — and they point
    at opposite costs: `_borrower_left_ms` bounds what a stranger's warm claim may cost the machine's
    owner in **waiting**, and this bounds what a stranger's arrival may cost the owner in
    **recomputation**.

    The population is two facts, both read `is True` / `is False` because #66 rules that an unknown is
    never a yes:

    * `holder_owns_asked is True` — the claim being defended belongs to the owner of the machine the
      question was asked about. This is the *donor's* claim: the lengthening protects the prefill the
      ruling says they should not lose for sharing the box.
    * `holder_same_account is False` — the arrival is a different account. ¶3 is explicit that *"same-owner
      contention is unchanged"*, so two conversations of the owner's own account still contend at
      `conv_residency_grace_s`, and the extension is not a general grace increase wearing an ownership
      name. A guest's finished claim is likewise never lengthened: it is the arrival that gets in sooner
      under this rule, and #632 is what bounds the other direction.

    A resident nobody can attribute (first recorded before accounts were noted, a caller with no account
    under #208, a machine whose owner is not known) keeps `conv_residency_grace_s`: this grants a longer
    gap on a fact the router cannot state, which is the same reason #632 declines to cap one.

    The value is a **floor on the owner's gap, never a shorter one**, so the answer is the `max` of the two
    settings: #714 rules one direction only (*"owner gets a longer period"*), and an operator who writes a
    number below the guest's grace has asked for the owner to lose their prefill sooner than a stranger's,
    which is the punishment the ruling exists to remove. That is also what makes 0 mean what it means
    everywhere else in this card — off: the owner keeps a finished claim for exactly what a guest keeps,
    which is the behaviour before this rule existed.
    """
    if holder_owns_asked is True and holder_same_account is False:
        return float(max(settings.conv_residency_grace_s, settings.conv_residency_owner_grace_s))
    return float(settings.conv_residency_grace_s)


def _borrower_left_ms(settings: Settings, caller_account_id: int | None, asked_owner_id: int | None,
                      holder_same_account: bool | None, holder_owns_asked: bool | None,
                      held_ms: int) -> float | None:
    """What is left of the ruled total a borrower's warm claim may keep this caller out of its own
    machine, or None when this evaluation is not that population (#632, #570's ruling ¶3).

    The population is three facts, and the ruling is precise about all three: the **caller** is the owner
    of the machine the question was asked about, the **holder** is a different known account, and the
    total is the caller's held-out time rather than one slice of it. So:

    * `caller_account_id == asked_owner_id`, both present — ¶3: *"arrival is the machine's owner, resident
      belongs to another account"*, and the same paragraph rules that *"borrower-vs-borrower keep today's
      rules unchanged"*. That last sentence is why the caller's side is tested here and not just the two
      holder relations: `holder_same_account is False and holder_owns_asked is False` is true of a third
      account waiting behind a different third account on the owner's box, and the ruling does not reach
      that row. It is still what a reader of the ledger sees on the rows that *are* capped — with the
      caller as the box's owner, the two relations cannot be anything but False — so the columns stay the
      instrument and this predicate stays the rule that decides.
    * `holder_same_account is False` **and** `holder_owns_asked is False` — the two relations #569 added,
      read as `is False` rather than `not …`, because #66 rules that an unknown is never a no. A resident
      first recorded by a router that did not note accounts, and a caller with no account of its own under
      #208, must not be capped by a bound the ruling cannot speak about.
    * `held_ms` is what this caller has already been held for, summed over every residency ask it has
      answered to — including an ask of a machine the fleet award later moved it off. ¶1 of the ruling is
      explicit that the total is what counts, because the caller's wait has always been cumulative across
      asks and *"a bound applied to each slice would change nothing"*. #532's split of the ledger's wait
      into one column per ask is what makes the caller pass this explicitly rather than read it back off
      `residency_wait_ms` alone.

    The cap switching itself off (`conv_residency_borrower_cap_s` at 0) answers None rather than 0 ms, so
    switching it off restores every population's pre-#632 behaviour instead of ending every hold against
    a stranger immediately.
    """
    cap_ms = settings.conv_residency_borrower_cap_s * 1000.0
    if cap_ms <= 0:
        return None
    if caller_account_id is None or asked_owner_id is None or caller_account_id != asked_owner_id:
        return None
    if holder_same_account is not False or holder_owns_asked is not False:
        return None
    return cap_ms - max(0, held_ms)


def _borrower_bounds(borrower_left_ms: float | None) -> tuple[tuple[str, float], ...]:
    """The borrower allowance as a `_tightest` candidate, or empty when it puts nothing in front of the
    caller (#632). Empty rather than 0 ms: a bound of zero is a release, and the release is a separate
    answer — `_borrower_decline` — because a row that was never held does not carry a bound."""
    if borrower_left_ms is None or borrower_left_ms <= 0:
        return ()
    return ((HOLD_BOUND_BORROWER, borrower_left_ms),)


def _borrower_decline(pair_waiters: int | None, holder_same_account: bool | None,
                      holder_owns_asked: bool | None, caller_owns_asked: bool | None) -> ResidencyHold:
    """The answer that ends the caller's wait when its borrower allowance is spent (#632).

    No wait, no saving claimed, and the reason named: `borrower-cap-spent`. The resident keeps the pair
    and its turn in flight runs to its end — what ends is the caller's claim to wait for it, and the
    caller goes to the scheduler's queue behind that turn, which is the same mechanic #446 introduced for
    a run a queue ended. The two holder relations travel with it for the reason #569 gave: the row's
    reader must be able to see that this decline was the capped population, and not infer it from which
    branch produced it. #765 adds the caller's side of the same check, because the population is three
    relations and this is the answer the cap writes.
    """
    return ResidencyHold(None, None, None, HOLD_DECLINED_BORROWER, pair_waiters=pair_waiters,
                         holder_same_account=holder_same_account, holder_owns_asked=holder_owns_asked,
                         caller_owns_asked=caller_owns_asked)


def _turn_bound(resident: _Resident, cap_ms: float,
                extra_bounds: tuple[tuple[str, float], ...] = ()) -> tuple[int, str]:
    """What a floor-held run puts in front of the caller: one turn of the conversation holding the pair
    (#480), *measured*, and the name of the bound that produced the figure (#446).

    `resident.turn_ms` is that conversation's own EMA of turn duration, and it is None until the router
    has completed a turn for it. When it is None there is **nothing** in front of the caller that the
    router measured, and the answer says so — `hold-cap`, the caller's own ceiling — rather than
    substituting a re-prefill of the resident's chain as though it were a turn. #441 found that
    substitution at the horizon and it is what pinned 22 holds in 24 h to the 300 s ceiling on the live
    fleet: a 584 KB chain at the calibrated rate prices its own turn at 146 s, so the "bound" was the
    ceiling all along and the row did not say which number had produced it. The caller re-asks at the
    figure, so a wait that turns out to be short ends short; what must not happen is a wait whose length
    the router made up.

    `extra_bounds` carries a bound the caller brings that is not a fact about this resident — today only
    #632's borrower allowance, which is about *who* is waiting and how long they have already waited. It
    is folded in here rather than at the call site because a floor-held run is still a wait, and a bound
    that quietly vanished on one of the four answer paths would mean one ruling enforced three times out
    of four.
    """
    if resident.turn_ms is None:
        return _tightest(extra_bounds, cap_ms)
    return _tightest(((HOLD_BOUND_TURN, resident.turn_ms), *extra_bounds), cap_ms)


def _tightest(bounds: tuple[tuple[str, float], ...], cap_ms: float) -> tuple[int, str]:
    """The smallest of the bounds still in front of a held caller, and **its name** (#446).

    `bounds` carries the things the router measured or knew that will end the claim — the remaining
    grace, the remaining slice, one measured turn — each tagged with the `HOLD_BOUND_*` id a row can
    show. The caller's own ceiling is always the last word, so the name returned always describes the
    figure returned: a wait of exactly `conv_residency_hold_cap_s` says which of the two reasons it is,
    "nothing measured was shorter" or "everything measured was longer", by being the cap's own entry
    winning the comparison. A bare number could not say either, and #446's whole finding was that a
    reader could not tell a bounded wait from an unbounded one.

    The comparison itself is #476's `claims.tightest`, shared with #478's lease half, where the fallback
    wins ties and a named bound has to be strictly sooner to earn its name. This wrapper is only the
    millisecond rounding, so the wait and the bound that describes it still come from one evaluation.
    """
    name, left_ms = claims.tightest(bounds, otherwise=(HOLD_BOUND_CAP, cap_ms))
    return int(left_ms), name


def _report_floor(resident: _Resident, *, server_id: int, model: str, floor_replies: int,
                  slice_bound: str, wait_bound: str, wait_ms: int,
                  pair_waiters: int | None) -> None:
    """Report #480's slice floor **once per decision**, not once per poll (#618).

    A held caller re-asks every `_HOLD_POLL_MS` — 250 ms — because #441 proved that sleeping one
    computed number makes a release a coincidence rather than an event. That design is right and is
    untouched here. What it also did was make this branch answer the *same* question four times a
    second for as long as the floor holds a pair, and the log paid for it: reading the live
    `box-anon` log on 2026-12-09, `conv_residency_slice_floor` was **71 of the 500 lines the log
    API returns** — the largest structured event the router writes, from **two** conversations, and
    18 : 1 against its own terminal event (`conv_residency_slice_end`, 4 lines in the same window). A
    reader asking "is the floor holding pairs, and do they let go?" had to push past a countdown to
    find four answers, and 500 lines was 5–8 minutes of a quiet panel, so boot and deploy evidence was
    already out of any tail the panel or an agent can pull.

    The decision is identified by the two bounds that describe it: **which boundary fired** (`bound_by`)
    and **what bounds the wait now** (`wait_bound`). Those are the facts. `wait_ms` and
    `run_replies` change every poll and are the countdown, and a queue count moving 1 → 2 behind the
    same boundary is not a new routing decision either — so the repeats go to `debug`, where the
    countdown is still there for anyone who turns verbose logging on.

    An escalation still prints, because it is new news: a measured owner turn giving way to this
    caller's own ceiling (`wait_bound` turning to `hold-cap`) says the owner's turn never came. It is the
    only escalation left since #664 — `bound_by` has one value now, so the key changes when the wait's
    bound changes and nothing else.

    Nothing is lost by demoting the repeats. #446's instrument already writes the residency waits,
    `residency_wait_bound` and `residency_pair_waiters` onto the ledger row, which is where the total
    belongs, and the release itself is still an INFO line.
    """
    fields = {"server_id": server_id, "model": model, "conv_id": resident.conv_id,
              "run_replies": resident.run_replies, "floor_replies": floor_replies,
              "bound_by": slice_bound, "wait_bound": wait_bound, "wait_ms": wait_ms,
              "pair_waiters": pair_waiters}
    key = (slice_bound, wait_bound)
    if resident.floor_reported == key:
        log.debug("conv_residency_slice_floor", **fields)
        return
    resident.floor_reported = key
    log.info("conv_residency_slice_floor", **fields)


# Which boundary says a run's claim is over. Kept apart from `HOLD_BOUND_*`: these describe the *run*
# holding the pair, those describe the *wait* imposed on an arrival, and one does not imply the other —
# a run bounded by the clock may still owe a waiter only its grace. There is one value because the
# yield rule has one boundary; `turns-elapsed` and `pair-contended` (#480, #446) are retired below at
# `DECLINED_BY_LEGACY`, and the two names those endings carried (`"replies"`, `"contention"`) went with
# them, so a log line from before #664 is the only place they still appear.
SLICE_BOUND_CLOCK = "clock"  # `conv_residency_window_s` of unbroken ownership used up


def _slice_state(resident: _Resident, settings: Settings,
                 owned_ms: float) -> tuple[bool, str | None]:
    """Is this run's slice spent, and **which boundary** says so?

    Returns `(released, bound)`. `bound` is `"clock"` or None; `released` is True only when the clock has
    fired **and** the run has taken at least `conv_residency_min_replies` turns. The two halves
    are ANDed, which is the whole content of the ruling: *"a residency should end when 60 seconds AND 3
    replies have been met, or if grace period for follow up messages has been exceeded"* (maintainer,
    2026-12-11, #664). A `bound` of `"clock"` with `released` False is the floor holding a run open, and
    the caller reads both facts from the one call so the two halves cannot be applied out of order.

    The floor is not a leniency about long runs: 291 runs in the 24 h read of `scripts/queue_guard.py`
    (24 h to 2026-11-26 07:31 UTC) passed 60 s without reaching 3 replies, and a clock-only bound would
    have released each of those — a conversation that had been given one exchange losing its warm prefix
    to an arrival that happened to knock at the wrong minute. Replies are counted rather than inferred
    from `owned_ms` for the same reason the ruling names both units: turn length varies by an order of
    magnitude on this fleet, so neither unit implies the other.

    **Two boundaries that used to fire here, and no longer do (#664).** #480 added a reply count
    (`conv_residency_slice_replies`, 8) that ended a run at *"8 replies or 60 seconds, whichever first"*;
    #446 added a queue that ended it at the floor while anybody stood for the pair. Both are retired: the
    reply cap because a conversation that fits 20 replies inside its window has done nothing wrong — *"if
    you can get 20 replies in 60 seconds, good for you. You still got the 60 seconds"* — and the queue
    because a wait a caller pays is now bounded by the window plus the turn in flight rather than by
    whichever conversation happened to knock, which is what *"not starving other agents"* is worth on a
    warm machine. What #480 measured is still true — a clock alone cannot see a fast monopolist — and the
    answer the ruling accepts instead is the window itself: 60 s is the most engine time one run may
    claim, whatever number of turns that is.

    The third way a claim ends is not a boundary on the run at all and is applied by the caller: the
    grace (`conv_residency_grace_s`, or `conv_residency_owner_grace_s` for the machine owner's own claim
    against another account's arrival — #714), a conversation that finished and did not come back. That one
    cuts under the floor deliberately — it is the conversation's own abandonment of the pair, not the router
    taking it away.
    """
    clock_fired = owned_ms >= settings.conv_residency_window_s * 1000.0
    under_floor = max(0, resident.run_replies) < max(0, settings.conv_residency_min_replies)
    return clock_fired and not under_floor, SLICE_BOUND_CLOCK if clock_fired else None


def _horizon_ms(resident: _Resident, settings: Settings) -> float:
    """The protection horizon in milliseconds: #165's window plus the deficit turns, at the cap.

    One function because `decide` (#165's hold) and `protection_left_ms` (#344's eviction condition)
    ask the same question from opposite ends, and two copies of the horizon would drift the moment
    one of the three residency settings moved.

    **The acting path does not use this since #441.** It is #165 §3's counterfactual, and the shadow's
    history and the eviction shadow's window condition both depend on it staying #165's arithmetic
    rather than becoming whatever the live rule settles on. A row whose shadow says one thing and
    whose wait says another is not a contradiction; it is the measurement.
    """
    turn_ms = resident.turn_ms
    if turn_ms is None:
        turn_ms = claims.prefix_cost_ms(resident.chain_chars, settings)
    horizon_s = settings.conv_residency_window_s + settings.conv_residency_deficit_turns * (
        turn_ms / 1000.0
    )
    return min(horizon_s, settings.conv_residency_hold_cap_s) * 1000.0


def _last_active(pair: _Pair) -> float:
    if pair.resident is None:
        return 0.0
    return _ref(pair.resident)


residency_planner = ResidencyPlanner()

# #629: a conversation this planner is still defending must not be forgotten underneath the claim.
# The registry is handed a reader rather than importing this module, so the dependency stays one-way —
# the identity instrument never learns what a horizon or a floor is, it only agrees not to drop what
# somebody else is protecting. Wiring lives here for the same reason: importing the planner from
# `conversation.py` would be a cycle, and a registry with no reader behaves exactly as it did before
# #629, which is what a router running with residency telemetry off wants.
conversation_registry.set_hold_source(residency_planner.live_conv_ids)
