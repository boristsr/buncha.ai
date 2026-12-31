"""Slot manager + priority queue + dispatcher (§6.2, §6.7).

Admission is per-server: a request tries a non-blocking slot grab; if the server is at
`max_concurrent` it enqueues and awaits a slot future. A cap of 0 means there is **no cap**
(#697): the count never turns a grab away, and the engine's own limit is left to the engine. **The waiters live in one fleet-wide queue**
(`WaitQueue`, #393) rather than two heaps per machine, and **the award is fleet-wide too** (#497): a slot
freed anywhere goes to the best-placed waiter whose allowed-machine rule includes this machine, not to
whoever parked here — `_may_award` is that predicate, and it replaced the machine-local binding #494's
ladder order was built for. What stays per-machine is the *capability* half of the selection (#98's gate,
#103's probe window, #400's quiet period) and the machine's own `queued` depth. Selection is by a key, not
by draining and re-pushing a heap, so the order a decision compares on is written down once.

That order is **SPEC-P1's ladder** (`_ladder_order`): `Owner High > Owner Medium > Other High > Other
Medium > Owner Low > Other Low`, so owning a server lifts a request one rung and no further. §6.2's
two passes — the owner's waiters first, then everyone else's — are what it replaces, together with
#393's rank-first order between them. #98's same-model and #154's same-family affinity still come ahead
of the ladder. No preemption: an active request is never terminated for a higher-priority arrival.
Queued waiters whose client disconnects are cancelled out of the queue immediately (#169): a vanished
client must not hold queue capacity on a saturated server or draw warm-up effort for a response
nobody awaits. Cancelling drops the waiter from the accounting only; the entry stays in the queue
until a selection skips it.

Single-model mode (#98): a server flagged `single_model_mode` may only run concurrent
requests that all target the SAME model (engines that keep one model resident churn —
and can kill in-flight requests — when models interleave). While model X is being
served, requests for X are admitted ahead of queued other-model requests (batch
affinity: same-model arrivals "skip" the deferred ones); a request for a different
model is deferred — even when slots are free — until X's in-flight requests have all
drained. When the server goes fully idle the next admission is normally the best-placed
waiter across every model (the router's request-order priority: SPEC-P1's ladder, so
`(band, owner, rank, enqueue_time, seq)`). #154 adds one exception at the drain point: the server
prefers a waiter of the model FAMILY it just served (chat vs embedding etc.), because on
a JIT engine every family switch is a model reload and alternating families every drain
turns each switch into churn. The `family_affinity_max_wait_s` bound reverts to plain
global order once the best-ranked cross-family waiter has waited past it, so the
preference can never starve a family.

All state is in-memory (single-process v1 target — §2.3); the small interfaces here
are the swap point for a shared backend later.

#315 is that swap point being measured before it is moved: at every freed slot the dispatcher also
computes what **one fleet-wide backlog** would have handed this machine — a waiter from any machine's
queue whose allowed-server rule permits this one, in plain global order, with no owner pass and no
family preference — and records how that differs from the waiter this server's heap actually chose.
`routing/shared_backlog` decides, `backlog_shadow_enabled` gates it, and the verdict rides the log row
of the request involved. Nothing here dispatches differently with the switch on and off.

#397 adds the one fact that measurement kept missing. `ServerScheduler._may_take` answers whether this
machine's *admission rules* permit a waiter; it cannot answer whether the model is resident here or how
long a load would take, because that state lives in `routing/warmth` and the scheduler must not reach
into it. `routing/startability` holds a one-way projection of that state, written by warmth at the
points its own state moves and read here through `SchedulerRegistry.startability` — no import of
warmth, no I/O, no expiry policy of its own. The first consumer is the shadow itself: a `cross_server`
or `idle_fill` row now also says whether the machine could *actually have begun* the request, which
today is unmeasurable and is exactly the bar #393's queue rewrite has to clear.
"""
from __future__ import annotations

import asyncio
import itertools
import math
import time
from collections.abc import Awaitable, Callable, Collection, Coroutine
from dataclasses import dataclass, field
from typing import Any

from ..config import get_settings
from ..logging_config import get_logger
from ..models import (
    CLIENT_CANCELLED,
    QUEUE_BOUND_FLEET,
    QUEUE_BOUND_PER_KEY,
    QUEUE_FULL_CLASS,
    Server,
)
from ..proxy.errors import OpenAIAPIError, QueueDepthRefusal
from .metrics import metrics_registry
from .patience import RequestPatience
from .priority import ladder_band
from .queue_backend import EnqueueFacts, QueueBackend, get_queue_backend
from .shared_backlog import (
    REASON_FAMILY,
    REASON_MODEL_BATCH,
    REASON_ORDER,
    REASON_OWNER,
    VERDICT_SAME,
    BacklogPick,
    BacklogShadow,
    decide,
)
from .startability import (
    START_HELD,
    START_LOADING,
    START_QUIET,
    START_REFUSED,
    START_RESIDENT,
    START_UNKNOWN,
    LoadStateMirror,
    Startability,
    retry_after_s,
)

log = get_logger("scheduler")

_seq = itertools.count()

# #1176 stage 3: the shared mode's detached tasks — a release's award pass and a waiting row's
# retirement — held by reference for their whole life the way `routing/warmth.py` holds its verdict
# writes: the event loop keeps only weak references to tasks, so a detached task nobody holds can be
# collected before its first step ever runs.
_shared_tasks: set[asyncio.Task[None]] = set()


def _spawn_shared(coro: Coroutine[Any, Any, None]) -> None:
    """Run `coro` as a detached task, or drop it when there is no loop to run it on.

    The shared-mode passes sit behind doors that cannot await them: `ServerScheduler.release` is
    synchronous, and a wait's row retirement runs in a `finally` that must not wait on a database
    round-trip inside a cancellation. Warmth's verdict writes established the shape — a running loop
    or nothing happens (a synchronous harness schedules no pass, and the rows it left wait for the
    next pass that has a loop), and the module-level set holds the task so it cannot be collected
    mid-flight.
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(coro)
    _shared_tasks.add(task)
    task.add_done_callback(_shared_tasks.discard)


@dataclass
class ResidencyStand:
    """A caller's place in the queue while a residency hold is owed to it (#473 item 1).

    SPEC-F2 says the machine's turn order must not outrank the caller's rank, and its **Decides:** line names
    exactly this case: *"waiting for a warm machine must not cost a High caller its rank — being held is not
    being queued afresh."* Before #473 the hold was awaited in `proxy.router` *before* `acquire_slot`, so during
    it the caller was in no queue at all, and the place it earned by rank and arrival was decided by the clock
    of the moment its hold ended. Measured there (#472's window): 10 of the 10 longest holds — all 300 s —
    had 7–11 other conversations served on the same (machine, model) pair first.

    A stand is a **place, not a slot**. While it is owed, this machine's dispatcher will not hand this waiter a
    slot — the hold is paid outside the engine, and a slot granted mid-hold would be a slot paid for the hold,
    which is the defect #439 moved the wait in front of the queue to avoid — and it will not hand that slot to a
    *lower-ranked* waiter either, because then rank would not have decided anything. `open` is set by the caller
    when its hold ends (or when the hold cap is spent, which #439 already ruled is an admission), and the
    dispatcher runs again.

    `server_id` is the machine the residency decision was made against, and the stand binds *that* machine
    only: under #497 a freed slot on another allowed machine can award this waiter, and that pair has nothing
    resident to wait for. `until` is the hold's outer bound from the latest evaluation — the same figure
    #441 says is an outer bound on one evaluation, which is why it is re-read every re-ask and why the
    dispatcher treats it as a wake-up, never as a promise.

    A stand also ends when the award moves this waiter off the machine it binds (#572, SPEC-H4's acting
    residual): a hold belongs to the box that will dispatch, so a slot granted elsewhere means the pair
    this caller is waiting for will not serve it, and the seconds it is paying defend nothing. Measured on
    the live fleet that was 4,562 s of one day's 8,909 hold seconds: 76 requests held behind a claim on
    `box-a` and served on `box-b` or the 3090, 37 of which no machine ever re-asked,
    because the granting box runs no residency. `granted_elsewhere_at` is the instant this caller was
    allowed to leave, and `wake` is how it learns that at the instant rather than at its next poll.
    Neither shortens a hold that is still defending something: the award only moves a request the fleet
    queue was entitled to move, and the machine the stand bound forgets its reservation as soon as the
    waiter is unparked.
    """

    server_id: int
    arrived_at: float
    until: float
    # When the caller will next look at the hold. #441's release mechanism is the caller's own re-ask, and a
    # machine holding its next slot for this waiter needs to know when that re-ask happens or it is holding
    # blind: #400's rule is that a deadline, not a coincidence, is what wakes a held dispatcher.
    reask_at: float = 0.0
    # When the caller's hold ceiling is spent, which is the instant this stand is *guaranteed* to open: #439
    # rules that a caller which paid `conv_residency_hold_cap_s` is admitted. It is the outer bound on how
    # long any machine may hold a slot for this waiter, and the reason a rank reservation cannot become a
    # stall: the wait it is holding for has a deadline the router already enforces.
    cap_at: float = 0.0
    # Set by the granting machine when it hands this waiter a slot that its stand is not about (#572): the
    # instant the caller may leave, so its hold-await can report seconds actually spent defending the box it
    # waited at rather than a bound that no longer describes anything. `wake` is the same fact as a signal,
    # created by the caller that owns the stand and set here, so a held caller stops at the grant instead of
    # at the next 250 ms poll. Both stay None on every stand the award never moves.
    granted_elsewhere_at: float | None = None
    wake: asyncio.Event | None = None
    open: bool = False
    opened_at: float | None = None


# The last tick a stand may be held for past its own ceiling: the caller's hold loop is inside that tick
# when it has spent `conv_residency_hold_cap_s`, and it opens the stand and re-dispatches before it ends.
# Holding it is what keeps the turn order honest for one poll interval; holding it any longer would make the
# reservation the stall #165 says a guard must never become.
STAND_DUE_GRACE_S = 0.30


@dataclass(order=True)
class QueueEntry:
    rank: int
    enqueue_time: float
    seq: int
    # Non-ordering payload (compare=False keeps the heap ordering on rank/time/seq).
    future: asyncio.Future[bool] = field(compare=False)
    # The account whose waiter takes SPEC-P1's one-rung lift on a server it owns (§9). ``None`` is #208's
    # keyless caller: no account can match ``owner_id``, so it has no rung to be lifted onto and waits
    # below the credentialed traffic of its own band.
    user_id: int | None = field(compare=False, default=None)
    cancelled: bool = field(default=False, compare=False)
    # Engine model id this waiter targets ("" = model-agnostic: capability endpoints,
    # pre-#98 callers). Only consulted by single-model servers' affinity logic.
    model: str = field(compare=False, default="")
    # Model family of the target ("chat"/"embed"/"image"/...; "" = unclassified). #154:
    # a drained single-model server prefers waiters of the family it just served.
    family: str = field(compare=False, default="")
    # #315: the machines this waiter may be served on — the candidate list §4 eligibility built for
    # the request, recorded at enqueue because nothing in the queue carries it today. A hard route is
    # already encoded in it (a `previous_response_id` turn or a `<server>/` prefix yields one machine),
    # and a pin is deliberately not: a preference does not restrict which machines *may* serve it.
    # Empty means the caller recorded no rule — an unknown rule, which the shared-backlog shadow treats
    # as "not eligible for the counterfactual" rather than as an exclusion or a guess (#66).
    allowed: frozenset[int] = field(compare=False, default=frozenset())
    # #315's shadow verdict for this waiter, set at the dispatch boundary by `_note_backlog_shadow`
    # and read back by `acquire_slot` onto the caller's context, so it reaches the ledger row of the
    # request it describes — including a row written by a refusal that ended its wait. First verdict
    # wins: the slot a waiter missed outranks the one it later took.
    shadow: BacklogShadow | None = field(compare=False, default=None)
    # #393: the machine this waiter was admitted against, written by `ServerScheduler.enqueue`. Since #497
    # it is no longer the machine that may serve the request — `_may_award` reads `allowed` for that — but
    # it is still what makes this waiter *this* machine's queue depth for `queued`, #344's eviction price,
    # #400's starvation floor and every dashboard reader that asks a machine how full it is. 0 = never
    # parked (a hand-built test waiter).
    server_id: int = field(compare=False, default=0)
    # #497: the machine that handed out the slot this waiter won, written by `_dispatch_next` at the
    # instant of the award. 0 = nothing granted yet (still waiting, or refused). Under SPEC-Q1 the granting
    # machine need not be the one the caller was admitted against, so this is what lets the `Slot` return
    # its slot to the machine that really freed it, and lets the proxy send the request there instead of
    # to the machine the caller happened to walk up to.
    granted_by: int = field(compare=False, default=0)
    # #473 item 1 (SPEC-F2): the residency hold this waiter is paying **while parked here**, or None when no
    # hold is owed — the ordinary waiter. It is what gives the waiter its place from the instant it arrived
    # instead of from the instant its hold ended, and `ServerScheduler._stand_head` is what stops a freed slot
    # going to lower-ranked traffic while it is owed.
    stand: ResidencyStand | None = field(compare=False, default=None)
    # #342: the credential this waiter waits *for*, recorded at enqueue because the bound on how much one
    # key may have waiting has no subject unless the queue carries it. ``None`` is #208's keyless caller:
    # there is no key to bound, and #342 left "bound a keyless caller by IP" unanswered, so an absent key
    # is not bounded by a guess (#66).
    key_id: int | None = field(compare=False, default=None)
    # #513 (SPEC-F4's ruled half): the two directions of one queue-rank displacement, kept on the waiter
    # so each reaches the ledger row of the request it describes — `acquire_slot` reads them when the
    # wait ends, served or refused. `displaced` is how many waiters **this** request's admission sent
    # back to the tail (1 at most today: one place is all an admission needs). `displaced_times` is how
    # many times this waiter was itself sent back by someone outranking it — the livelock the ruling
    # asks to be counted rather than inferred. `pushed_by_rank` is the rank of the arrival that last
    # pushed it back, so a reader can tell "the low tier was pushed by the upper tiers, as ruled" from
    # "pushed by its own rung", which the rung comparison below forbids. All three survive a re-queue:
    # a displaced waiter keeps its identity, its deadline and its history, and changes only its place.
    displaced: int = field(compare=False, default=0)
    displaced_times: int = field(compare=False, default=0)
    pushed_by_rank: int | None = field(compare=False, default=None)
    # #446 (SPEC-H1): whose conversation this waiter is, so the residency planner can ask "is anyone
    # *else* standing for this pair?" The queue had no subject to answer that with: it carries the model,
    # the account and the credential, and a waiter from the pair's own owner is precisely the waiter that
    # must not count as contention — the owner's next turn is not somebody being starved by the owner's
    # turn. ``None`` is a body that carried no conversation identity: it counts as somebody else, because
    # it is a live request for this model on this machine and it cannot be proved to be the owner's.
    conv_id: str | None = field(compare=False, default=None)


class WaitQueue:
    """**One queue for every waiter in the fleet** (#393).

    What used to be two heaps per machine — an owner's heap and a shared heap — is gone. A waiter parks
    here, carries the machine it was admitted against, and the dispatcher **selects** from this one
    queue instead of popping a machine's heap and re-pushing everything that did not match. A selection
    and the stash-rescan it replaces decide the same waiter for the same slot, because the order they
    compare on is written down once, here and in the key the caller passes.

    One structure rather than a fleet-wide queue beside the per-machine ones is the ruling on #393:
    *"build the single queue. Ditch the per machine queue."* The reason it is cheaper than the shared
    backlog looked is that there is then nothing to **re-home** — a waiter never lives inside a
    machine's queue, so the slot-release mis-wiring and the re-run of eligibility across machines that
    made the counterfactual look like a rebuild of admission have no subject. #497 changed the one thing
    that still disagreed with the ruling, *which predicate selects*: a freed slot now searches this whole
    queue for a waiter whose allowed-machine rule covers the granting machine (`ServerScheduler._may_award`)
    rather than only the waiters parked here. The waiter's home was never the question; the slot's is, and
    that is what `QueueEntry.granted_by` carries.

    Removal is lazy, exactly as it was: #169 takes a departed caller out of the **accounting** the
    moment its client vanishes (`cancel_waiter`) and leaves the entry here until a selection skips it,
    so cancelling a waiter never costs a search. Readers therefore filter on `cancelled`, and on a
    future already resolved — a granted waiter has stopped waiting.
    """

    def __init__(self) -> None:
        self._entries: list[QueueEntry] = []

    def put(self, entry: QueueEntry) -> None:
        self._entries.append(entry)

    def discard(self, entry: QueueEntry) -> None:
        self._entries.remove(entry)

    def waiting(self, server_id: int | None = None) -> list[QueueEntry]:
        """Live waiters parked on `server_id`, or every live waiter when it is None.

        A snapshot list on purpose: a selection that removes while iterating would skip entries, and a
        caller that wants the raw list (`queued` accounting) asks for `parked`.
        """
        return [e for e in self._entries
                if not e.cancelled and not e.future.done()
                and (server_id is None or e.server_id == server_id)]

    def parked(self, server_id: int | None = None) -> list[QueueEntry]:
        """Entries parked here that have not been cancelled — granted ones included.

        `outranking_waiters` needs this precise set: it counts the two heaps this queue replaced, which
        held exactly the not-cancelled entries, because a granted waiter had been popped out of them.
        `None` (the default since #497) is every machine's entry: a fleet award means the line a request
        joins is not confined to the machine it parked on, so a reader asking who is ahead of it has to
        see the whole queue and filter on the award rule itself.
        """
        return [e for e in self._entries if not e.cancelled
                and (server_id is None or e.server_id == server_id)]

    def all_entries(self) -> list[QueueEntry]:
        return list(self._entries)

    def key_waiting(self, key_id: int) -> int:
        """How many live waiters in this one fleet queue are waiting **for this key** (#342).

        Fleet-wide on purpose: the bound is about how much of the shared line one credential occupies,
        and after #497 a waiter is not "this machine's waiter", so a per-machine reading of it would be a
        new per-machine cap under another name — the exact thing #386 ruling 6 called an artifact. Same
        two exclusions every other reader makes: a departed caller still sitting here (#169), and a waiter
        whose future is already resolved, which has been granted and is no longer waiting. The scan is
        bounded by the depth caps themselves, and it runs once per admission that has to queue.
        """
        return sum(1 for e in self._entries
                   if not e.cancelled and not e.future.done() and e.key_id == key_id)

    def take(self, *, where: Callable[[QueueEntry], bool],
             key: Callable[[QueueEntry], tuple[Any, ...]]) -> QueueEntry | None:
        """The best live waiter matching `where`, under `key`, removed from the queue.

        `None` means nothing here matches — the same answer an empty heap gave, and every caller that
        had to handle it still does. `where` carries the machine's capability half (#98's model gate,
        #103's probe window, and under the fleet rule the machine's allowed-set); `key` carries the
        award order, which is the only thing the two policies disagree about.
        """
        best: QueueEntry | None = None
        best_key: tuple[Any, ...] | None = None
        for entry in self._entries:
            if entry.cancelled or entry.future.done() or not where(entry):
                continue
            candidate = key(entry)
            if best is None or candidate < best_key:
                best, best_key = entry, candidate
        if best is not None:
            self.discard(best)
        return best

    def fail_parked(self, server_id: int, exc: BaseException) -> int:
        """Fail every waiter parked on `server_id`: the machine went away. Returns how many.

        `fail_all`'s old loop over two heaps, in one place. #497 made a waiter here a candidate for
        *another* machine's slot while it lives, but a machine dying is still a terminal answer for the
        waiters admitted against it: re-routing them mid-wait is a different act with its own ledger
        question (#133's null-server row, #341's admission note), which `test_refusal_log.py` and
        `test_admission_note.py` pin as `server_offline`. #386's ruling is about slots freeing, not about
        machines dying, so this stays the terminal path until that question is answered.
        """
        failed = 0
        for entry in list(self._entries):
            if entry.server_id != server_id:
                continue
            entry.cancelled = True
            if not entry.future.done():
                entry.future.set_exception(exc)
            self.discard(entry)
            failed += 1
        return failed

    def clear(self) -> None:
        self._entries.clear()


class ServerScheduler:
    def __init__(
        self, server_id: int, owner_id: int, max_concurrent: int,
        single_model_mode: bool = False,
        wait_queue: WaitQueue | None = None,
    ) -> None:
        self.server_id = server_id
        self.owner_id = owner_id
        # #697: 0 is a stored value with meaning — **no router-side ceiling** — not a misread zero.
        # The clamp that used to live here (`max(1, …)`) silently turned the rule into 1 slot.
        # Negative values cannot reach the row (the schema doors refuse them); the guard stays for
        # hand-built schedulers and reads as 0 → unlimited is NOT what a negative means, so the
        # floor is kept at 0.
        self.max_concurrent = max(0, max_concurrent)
        self.active = 0
        self.queued = 0
        self.closed = False
        # #406: **out of service** — the machine is alive and its running requests keep their slots, but
        # it is not to be used. This is what a disable means now (the maintainer ruled it on 2026-12-13,
        # reversing #124's "admission gate, not a cut"): queued work does not drain through a machine that
        # has been switched off, it is released. `closed` cannot carry this, for two reasons. It is
        # terminal — `fail_all` clears the admission tables with it, and a disabled machine's in-flight
        # streams are still holding those slots and will release them later. And `SchedulerRegistry.get`
        # sets `closed = False` for any server it is asked about, so a flag this reversible has to be its
        # own, or the next `get()` would quietly undo a cut. Like the rest of the queue it is process-local:
        # a restart starts every scheduler serving, which is safe because a disabled row is never a routing
        # candidate and nothing in a restarted process is in flight on it.
        self.out_of_service = False
        # The queue this machine selects its winners from. `SchedulerRegistry` injects the fleet's one
        # queue into every scheduler it builds, so all machines draw from the same population (#393).
        # A scheduler built without one gets its own: `ServerScheduler` is also constructed directly by
        # tests, and two of those sharing a queue would grant each other's waiters — a fake machine
        # with the same id would look like a candidate for another's slot.
        self.wait_queue = wait_queue if wait_queue is not None else WaitQueue()
        # Single-model admission state (#98): in-flight requests counted per model, and
        # the model the dispatcher is currently batching (None when idle). A server whose
        # flag flips mid-batch keeps its in-flight models tracked, so the gate is honored
        # from the moment the flag is set.
        self.single_model_mode = single_model_mode
        self.active_by_model: dict[str, int] = {}
        # #763: the same in-flight count cut by the account holding each slot. Nothing routes on it —
        # it exists so the Dashboard can answer "how much of MY traffic is in flight right now", which
        # the per-server `active` figure cannot: a machine this viewer does not own withholds its load
        # (#206), and their own requests are not what that figure counts anyway. It is written and
        # unwritten at exactly the two places `active` is, so the two can only drift together.
        # `None` is a caller with no account — a keyless request (#208) or a prewarm probe — which is
        # counted here but belongs to nobody's tile.
        self.active_by_user: dict[int | None, int] = {}
        self.current_model: str | None = None
        # Family affinity (#154): model → family memo learned at each admission, and the
        # family the dispatcher last served (None until a classified request arrives —
        # legacy/uncallibrated callers pass family "" and keep plain #98 semantics).
        self.family_of: dict[str, str] = {}
        self.last_family: str | None = None
        # Warm-handoff guard (#103): models with an internal warm-up probe in flight. While a
        # model is probing, no slot — even a free one — may be granted to a request for it:
        # the engine is mid-load, and a real request landing in that window is refused.
        self.probing: set[str] = set()
        # #400: the one pending re-dispatch this machine owes a model it is declining because its
        # resident model has not been quiet long enough. A release re-runs the dispatcher, an
        # `end_probe` re-runs it, an enqueue re-runs it — but a machine held at its own drain point has
        # no next event coming, so the quiet deadline has to call the dispatcher itself or the waiter
        # sleeps until `queue_wait_timeout_s` ends it. One handle per machine, replaced not stacked.
        self._wake: asyncio.TimerHandle | None = None
        # #473 item 1: the pending re-dispatch this machine owes a waiter whose residency stand is the reason
        # its next slot is being held. Beside #400's handle, not replacing it: one machine can be waiting on
        # a quiet period and on a held caller at the same instant.
        self._stand_wake: asyncio.TimerHandle | None = None

    @property
    def not_serving(self) -> bool:
        """Nothing may be handed out by this machine: it is gone, or it has been taken out of service.

        Two facts with one consequence, so the guards that used to ask `closed` ask this instead of
        keeping a second list of places to remember. `closed` is the disappearance (#124's vocabulary:
        tunnel socket closed, revoke, delete) and it ends the machine's admission state with it.
        `out_of_service` is a person's switch (#406): reversible, and the requests already running here
        keep their slots and finish without error. What both mean for the queue is identical — no grab,
        no dispatch, no award, and no waiter may be told "somewhere else" when that somewhere is this
        machine.
        """
        return self.closed or self.out_of_service

    def take_out_of_service(self) -> None:
        """Stop this machine handing out anything, without touching what it is already running (#406).

        The disable's half of the ruling: "the server is not to be used. We just don't want to cause an
        error on the currently processing request." So unlike `fail_all` this clears nothing —
        `active`, `active_by_model`, `active_by_user`, `current_model` and `probing` stay exactly as the
        in-flight streams left them, because each one still releases here. Both pending re-dispatches are
        cancelled: a timer that fires on a machine that serves nothing would re-run a dispatcher that
        returns immediately, and #400's and #473's wakes exist to fill a slot, which this machine no
        longer has for anybody.
        """
        self.out_of_service = True
        self.cancel_wake()

    def return_to_service(self) -> None:
        """An enable puts the machine back in rotation (#406) — the cut is reversible, `closed` is not.

        Nothing is re-dispatched here: the waiters this machine held were released when it went out, and
        an enable makes the row a routing candidate again, so the next arrival is what fills it. A
        machine that was never cut is a no-op, which is why an enable can call this without knowing.
        """
        self.out_of_service = False

    @property
    def unlimited(self) -> bool:
        """Whether this machine runs with no router-side ceiling (#697).

        One definition, because the rule reaches four places (grab, dispatch, headroom, and the
        two ratio readers in `scoring`/`virtual`) and a `max_concurrent == 0` test written four
        times is four chances to forget the single-model gate or divide by the zero.
        """
        return self.max_concurrent == 0

    def headroom(self, model: str | None = None) -> float:
        # #697: an unlimited machine always has room — `inf` is the honest value, and every
        # caller of this asks only `> 0` / `<= 0`. A sentinel number would eventually look full.
        free = math.inf if self.unlimited else float(max(0, self.max_concurrent - self.active))
        if (
            model is not None and self.single_model_mode
            and self.active_by_model and model not in self.active_by_model
        ):
            return 0  # busy on another model: this request can only wait for the drain
        return free

    # No `queue_full()`: SPEC-R1 (ruled 2026-11-27, #393 comment 14939) retires the per-machine
    # waiting cap. Once one queue feeds the machines (§6, #497) a waiter is not *this machine's*
    # waiter, so "how deep is this machine's line" stopped being a fact about the request and became
    # an artifact of which box the caller walked up to — a one-slot machine was turning callers away
    # at 10 waiting while the fleet's 256-slot line still had 246 places. Admission now refuses on
    # `queue_global_depth` (the fleet bound) and on `queue_per_key_depth` (how much of the line one
    # credential may hold, #342). `queue_per_server_factor` is retired beside it; see
    # `settings_runtime.py`. What stays per-machine is the machine's own `queued`, which is still
    # read for #362's `Retry-After`, #344's eviction price and #314's startability — facts about the
    # drain, not gates on admission.

    # -- residency stands (#473 item 1, SPEC-F2) ------------------------------------------------

    def _stand_owed(self, entry: QueueEntry) -> bool:
        """Is this waiter paying a residency hold **on this machine** right now?

        True means the waiter is in the line but cannot be given the slot yet. The stand is bound to the
        machine its residency decision was made against: a stand owed to machine A says nothing about machine
        B's pair, which may have nothing resident at all, so B is free to award the same waiter (#497).
        """
        stand = entry.stand
        return stand is not None and not stand.open and stand.server_id == self.server_id

    def _stand_head(self, excluded: set[str] | None = None) -> tuple[QueueEntry, float] | None:
        """The waiter this machine's next slot belongs to, when it cannot take it yet.

        SPEC-F2's acting half. Rank already decides *inside* the queue (`_ladder_order`); what it did not
        decide was the machine's turn, because a held caller was not in the queue to be ranked. So: find the
        best-ranked candidate this machine could award and is capability-able to start; if that candidate is
        mid-hold, and no free waiter outranks it, the slot is **its** turn and nobody below it takes the turn
        out of order. Returns the waiter and the seconds its own figure still says it owes.

        Three bounds keep this a rank service rather than a stalled machine, in the order the queue already
        applies bounds:

        * **Capability first**, the same gates the pops apply (#98's model gate, #103's probe window, #400's
          quiet period, #333's ping-pong hold (#499), and the busy single-model branch's in-flight-model
          rule). A held waiter this machine
          could not start even when ready is not the slot's candidate, and holding a slot for it would be the
          #393 inversion the ladder exists to prevent.
        * **Rivalry:** if a waiter with no hold outranks the held one on the ladder, this is not the held
          waiter's turn and the slot goes to the free one. The hold only ever beats *lower*-ranked traffic —
          which is all SPEC-F2 claims.
        * **Price:** holding is worth at most one served turn on this machine — its EWMA of served latency,
          the same figure #362's `Retry-After` drains a queue against. Past that, letting the next-ranked
          waiter run costs the held caller one turn, which is what today's behaviour costs it anyway, and a
          hold pinned to `conv_residency_hold_cap_s` (#441's pathology, and SPEC-H1's open question) would
          idle a machine for a ceiling nobody ruled as machine idleness.
        """
        now = time.monotonic()
        # #499: #333's hold is a capability gate like the probe window, so it belongs in the same set
        # rather than only in the `excluded` the dispatcher hands down — `_outranked_by_stand` calls this
        # with no argument, and a held waiter that answers "yes, that turn is owed" here while the pops
        # refuse it is a machine waiting its freed slot on a swap it will not make. The dispatcher's call
        # already carries the holds in `excluded`, read once per dispatch with the floor applied, so the
        # read is made only for a caller that has no set to hand.
        blocked = set(self.probing) | set(excluded if excluded is not None else self.guard_holds())
        busy = self.single_model_mode and bool(self.active_by_model)
        best: QueueEntry | None = None
        best_key: tuple[Any, ...] | None = None
        for entry in self.wait_queue.waiting():
            if not self._may_award(entry) or not self._stand_owed(entry):
                continue
            if entry.model in blocked or self._quiet_left(entry.model) > 0:
                continue
            if busy and entry.model not in self.active_by_model:
                continue
            key = self._ladder_order(entry)
            if best is None or key < best_key:
                best, best_key = entry, key
        if best is None or best.stand is None:
            return None
        rival = self._peek_head()  # the best candidate that *can* take the slot, same ladder and gates
        if rival is not None and self._ladder_order(rival) < best_key:
            return None
        # How much longer this machine would have to hold the slot. Two cases, and the second is the one
        # #473's own measurement hid: a stand whose *figure* has run out is still an owed stand, because
        # #441's release is the caller's re-ask and that re-ask is up to one poll away. Measured here: a
        # High waiter with 11 ms left on its figure lost the freed turn to a free medium continuation
        # because the dispatcher had no reason to wait the poll out.
        left = best.stand.until - now
        if left > 0:
            wait_s = left
        else:
            # The hold's figure is spent. What is left is the caller's own release, and its outer bound is the
            # hold ceiling — which #439 rules is an admission: past `cap_at` the stand *must* open, so holding
            # to it is bounded by a deadline the router already enforces rather than by a guess made here.
            wait_s = max(0.0, best.stand.cap_at - now)
            if wait_s <= 0:
                # Past the ceiling as well: the caller's hold loop is on its final tick, and it opens the
                # stand and re-dispatches within it. Hold that tick rather than serve out of turn.
                wait_s = STAND_DUE_GRACE_S
        runtime = metrics_registry.peek(self.server_id)
        turn_ms = runtime.ewma_latency_ms if runtime is not None else None
        # The price of the turn this stand is waiting for, and the grace is only its fallback when no turn
        # of that machine has ever been measured. It is deliberately the plain grace rather than #714's
        # owner-aware one: the gap a claim is defended for is decided in `residency.hold_before_dispatch`,
        # and what is asked here is a different question — whether an idle machine should hold a freed turn
        # at all — which is not about whose claim the caller is defending.
        price_s = (turn_ms / 1000.0) if turn_ms and turn_ms > 0 \
            else get_settings().conv_residency_grace_s
        if wait_s > price_s:
            return None
        return best, wait_s

    def _arm_stand_wake(self, entry: QueueEntry, left: float) -> None:
        """Run the dispatcher again when a held stand's figure runs out (#473 item 1).

        Same shape and same reason as #400's quiet wake: a machine whose slot is being held for a waiter that
        cannot start yet has **no event coming to fill it** — nothing in flight to release if it is idle, and
        the residency release itself is awaited by the caller's own re-ask, which may be up to one
        `_HOLD_POLL_MS` away. Without this the held caller would wait for its poll *and* for an unrelated
        release, and the guard would have become the refusal #165 says it must never become. A second handle
        beside #400's, because a machine can owe a quiet period and a residency stand at the same moment.
        """
        if self._stand_wake is not None:
            self._stand_wake.cancel()
            self._stand_wake = None
        if self.not_serving or left <= 0:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # synchronous harness with no loop: a release or an enqueue will re-run the dispatcher
        self._stand_wake = loop.call_later(left, self._dispatch_next)

    def redispatch(self) -> None:
        """Re-run this machine's dispatcher now (#473 item 1).

        The door a caller uses when something it was waiting for *outside* the queue has ended — today a
        residency hold. A waiter whose stand just opened is the ladder's best candidate for a free slot and
        nothing else is going to notice: no slot has been released, no probe has ended, nobody has arrived.
        """
        self._dispatch_next()

    def _model_gate_closed(self, model: str) -> bool:
        """#98: a single-model server busy on some model admits only that model's requests."""
        return bool(self.active_by_model) and model not in self.active_by_model

    def _may_take(self, model: str) -> bool:
        """Could this machine admit a waiter for `model` right now, on its own admission rules?

        #98's model gate, #103's probe window, #400's quiet period and #333's ping-pong hold (#499) — the
        *capability* half of #315's "can this machine serve this waiter right now". Capacity is
        deliberately not asked: the only caller is `SchedulerRegistry.shared_backlog_pick`, reached from
        inside `_dispatch_next`, which has a free slot by construction. Engine-side load state (#305's
        third axis) is not here either: it is `SchedulerRegistry.startability`, which reads the one-way
        projection `routing/startability` keeps and never reaches into `routing/warmth`. The two answers
        are different questions and stay separate — this one is "do my rules permit it", that one is "is it
        actually here" — and a dispatcher needs both, which is what #397 exists to make possible.

        #400's quiet period belongs here rather than in the startability read for the same reason #103's
        probe window does: it is a rule about what this machine may *begin*, and it has to bind at the
        dispatch as well as at the candidate walk, or a waiter that reached this machine's queue before
        the rule had anything to say about it walks straight into the eviction. #333's hold now joins it
        for exactly that reason: the ruling of 2026-12-14 (#499) is that the guard binds the award, and an
        award that skipped this predicate would take the slot in `try_acquire` and never reach the
        selection at all.
        """
        if model in self.probing:
            return False
        if self._quiet_left(model) > 0:
            return False
        if self._guard_left(model) > 0:
            return False
        return not (self.single_model_mode and self._model_gate_closed(model))

    def _quiet_left(self, model: str) -> float:
        """Seconds left on #400's quiet hold for this pair, or 0 when nothing holds it.

        Read from the projection, never computed here: the projection is the only sanctioned door to
        warmth's state and the scheduler owning this decision would be the second notion of "may this
        machine swap" that #397's boundary exists to prevent. A model in flight here is resident here and
        cannot be held off it, so `startability`'s residency override already covers it.
        """
        fact = scheduler_registry.load_states.claim(self.server_id, model)
        if fact is None or fact.state != START_QUIET or fact.until is None:
            return 0.0
        return max(0.0, fact.until - time.monotonic())

    def _guard_left(self, model: str) -> float:
        """Seconds left on #333's ping-pong hold for this pair, or 0 when nothing holds it (#499).

        The single-model form of `guard_holds`, for the predicates that ask about one pair: same
        projection, same starvation floor, one queue scan instead of a dictionary of them. Cheap on the
        common path — a live hold means this machine swapped recently, and everything before the scan is a
        dictionary lookup.
        """
        fact = scheduler_registry.load_states.claim(self.server_id, model)
        if fact is None or fact.state != START_HELD or fact.until is None:
            return 0.0
        now = time.monotonic()
        left = fact.until - now
        if left <= 0:
            return 0.0
        if self._starved_holds({model: left}, now):
            return 0.0
        return left

    def quiet_models(self) -> set[str]:
        """The models this machine is currently being kept off (#400). Empty on the common path.

        One read of the mirror's claims, for the dispatcher's exclusion sets: popping a waiter and then
        putting it back is correct but wasteful, and the exclusion is what makes the drain point choose a
        model it can actually start.
        """
        claims = scheduler_registry.load_states.quiet_claims(self.server_id)
        return set(claims) if claims else set()

    def guard_holds(self) -> dict[str, float]:
        """#333's ping-pong holds that bind this machine's **award**, as `model → seconds left` (#499).

        The ruling of 2026-12-14: SPEC-M3's "declined before the slot" is not only a candidate-walk rule,
        so #497's fleet award asks it too. Before this, a slot freed on machine A could be handed to a
        waiter that parked on B for a model A holds off — a swap A's own guard would have refused for that
        same request, committed without A's guard ever being asked. The waiter's treatment is #400's, which
        the line above already implements: it **waits the hold**, it is not refused (#165).

        Only the ping-pong hold is available here, and only it is honoured. `held` is the state #397's
        projection keeps; #333's *rate* cap is a budget across models with no per-pair claim, so the
        projection carries nothing for the dispatcher to read, and inventing one from a counter the mirror
        does not hold would be a second notion of the guard — the thing #397's one-way boundary exists to
        prevent. What that leaves is honest and documented in `docs/routing.md`: the walk applies both of
        #333's axes, the award applies the one the projection carries.

        #333's starvation floor carries across, as the ruling requires: a pair whose hold has less left on
        it than an eligible waiter has already waited is dropped from this read, so the award proceeds and
        the guard never becomes the refusal. `warmth._starving` makes the same comparison at the walk,
        against the same quantity — the **remaining** hold, not the whole `model_swap_cooldown_s`, which is
        #478's open sizing question and is deliberately not re-decided here.
        """
        claims = scheduler_registry.load_states.held_claims(self.server_id)
        if not claims:
            return {}
        now = time.monotonic()
        left = {model: until - now for model, until in claims.items() if until > now}
        if not left:
            return {}
        starved = self._starved_holds(left, now)
        return {model: secs for model, secs in left.items() if model not in starved}

    def _starved_holds(self, left: dict[str, float], now: float) -> set[str]:
        """Which of these holds an eligible waiter has already waited out (#333's floor, #499).

        One pass over the fleet's queue for every held pair, rather than a scan per pair: the population is
        the waiters this machine could actually award (`_may_award`), which after #497 is the whole queue
        filtered by the allowed-set, and the waiter that earns the floor is usually not the one that parked
        here — that is the case the ruling names. Cheaper than `warmth._starving`'s backlog read and asks
        the same question of the live line rather than of the aggregate.

        Called only when this machine has a live hold, which is the rare case; most machines most of the
        time answer `{}` above and never reach here.
        """
        oldest: dict[str, float] = {}
        for entry in self.wait_queue.waiting():
            if entry.model not in left or not self._may_award(entry):
                continue
            seen = oldest.get(entry.model)
            if seen is None or entry.enqueue_time < seen:
                oldest[entry.model] = entry.enqueue_time
        return {model for model, waited in oldest.items() if now - waited >= left[model]}

    def oldest_wait_s(self, model: str, *, now: float | None = None) -> float | None:
        """The longest live wait on **this machine** targeting `model`, or None when nothing waits.

        #400's starvation-floor read. `wait_facts` already answers "how much waiting is this queue
        holding" for #344's price, but that is a *sum*, and a floor about one caller's patience needs
        the oldest wait. Bounded by the same queue limits §5 sets, and consulted only when a hold is
        about to bite.
        """
        now = now if now is not None else time.monotonic()
        earliest: float | None = None
        for entry in self.wait_queue.waiting(self.server_id):
            if entry.model != model:
                continue
            if earliest is None or entry.enqueue_time < earliest:
                earliest = entry.enqueue_time
        return None if earliest is None else max(0.0, now - earliest)

    def waiting_models(self, *, exclude: str = "") -> set[str]:
        """Which models this machine has live waiters for right now (#478).

        The read `warmth` needs to name a claim **before it exists**: a caller parked here for another
        model is exactly the caller the lease is about to hold, and the only instant that knows who is
        standing there is the one where the machine's residency moves under them. Read-side only, and
        bounded by the same per-machine queue ceiling §5 sets, so its cost is this machine's queue depth
        rather than the fleet's.

        Waiters parked on *other* machines are deliberately not here. Under #497's fleet award one of them
        can win a slot on this machine and commit this machine to a swap; #499 ruled on 2026-12-14 that
        #333's guard binds that award, and it did not reach this read — whether the **lease** should extend
        across machines is still open, so this stays a per-machine fact.
        """
        out: set[str] = set()
        for entry in self.wait_queue.waiting(self.server_id):
            if entry.model and entry.model != exclude:
                out.add(entry.model)
        return out

    def pair_waiters(self, model: str, *, exclude: frozenset[str]) -> int:
        """How many live waiters are standing for **this machine and this model**, minus the ones the
        caller names (#446, SPEC-H1's contention read).

        This is the fact the residency rule needed and could not ask for until now: "another conversation
        is waiting on this pair" has no subject in the queue, so `routing/residency.py` was handed the
        count rather than reaching across modules for the queue — same discipline as `evict_verdict`,
        which is handed the pin table and the wait facts it needs instead of consulting them.

        Two things make the number mean what it says, and both are the reason `exclude` exists:

        * **The pair's own owner is not contention.** A waiter from the conversation currently resident is
          that owner's next turn, and counting it would let an agent loop shorten its own claim by
          queueing behind its own generation — the mechanism would fire against exactly the traffic
          residency exists to serve.
        * **The caller asking the question is not contention either.** `pair_waiters` has to be able to
          answer 0, because the ruling's own purpose for the column is telling a cap-length hold apart
          from one with a real queue behind it. Counting the asker makes every held row at least 1 and
          the instrument blind.

        A waiter carrying no conversation identity counts as somebody else. It is a live request for this
        model on this machine; not counting it would make contention invisible to the very traffic that
        most needs it, and #66's "unknown is not a guess" rule is about what a row *records*, while a live
        admission decision has to choose.

        Waiters parked on *other* machines are not counted, matching `waiting_models`: this is a
        per-machine fact about a per-(machine, model) mechanism, and #499's open question about how far a
        residency decision reaches across machines is not answered here either.
        """
        return sum(1 for entry in self.wait_queue.waiting(self.server_id)
                   if entry.model == model and entry.conv_id not in exclude)

    def _occupy(self, model: str, family: str | None = None,
                user_id: int | None = None) -> None:
        self.active += 1
        self.active_by_model[model] = self.active_by_model.get(model, 0) + 1
        self.active_by_user[user_id] = self.active_by_user.get(user_id, 0) + 1
        self.current_model = model
        if family:
            self.family_of[model] = family
        served_family = family or self.family_of.get(model) or ""
        if served_family:
            self.last_family = served_family

    def try_acquire(self, model: str = "", family: str = "",
                    rank: int | None = None, user_id: int | None = None) -> bool:
        """Non-blocking slot grab (§5 step 7). Returns True if a slot was taken.

        A single-model server rejects a different-model grab even when slots are free:
        that request must wait for the current model's batch to drain (#98). A model
        with a warm-up probe in flight is also rejected (#103): the probe itself is
        the request that triggers the engine-side load. #400 adds a third: a model this
        machine's resident model has not been quiet about long enough is rejected too,
        which is what makes a quiet period a **queue wait** rather than an eviction or a
        refusal — the caller falls through to `acquire_slot`'s enqueue and is dispatched
        when the deadline passes. `family` records the target's model family for #154
        drain-point affinity ("" = unclassified).

        #473 item 1 adds the fourth, and it is the only one that is about *another request*: when the
        caller tells this machine who it is (`rank`/`user_id`), a grab is refused if the ladder's best
        candidate for the free slot is a waiter paying a residency hold here. A grab has always skipped
        the queue, which is fine while the queue is empty by construction — a saturated machine has no
        free slot to grab — but #400's quiet hold and a single-model deferral both leave waiters parked
        beside free slots, and SPEC-F2 says the held one's rank is what decides that slot. Callers that
        pass no rank (#232's prewarm, the realtime sessions' own reservation) keep the old behaviour:
        they are not competing for the turn, and a rank they did not state cannot be compared.
        """
        # #697: an unlimited machine never fails the count check — that check is the cap, and a
        # cap of 0 says there is none. Everything else here (probe window, quiet period, the
        # single-model gate, the residency hold) is a fact about the engine, not about the count,
        # and stays in force.
        if self.not_serving or (self.max_concurrent and self.active >= self.max_concurrent):
            return False
        if model in self.probing:
            return False
        if self._quiet_left(model) > 0:
            return False
        if self._guard_left(model) > 0:
            return False
        if self.single_model_mode and self._model_gate_closed(model):
            return False
        if rank is not None and self._outranked_by_stand(rank, user_id):
            return False
        self._occupy(model, family, user_id)
        return True

    def _outranked_by_stand(self, rank: int, user_id: int | None) -> bool:
        """Would a residency-held waiter outrank this arrival for the machine's next slot (#473 item 1)?

        Compares rungs only — `ladder_band`, ownership, rank — never arrival time, because the question is
        "is somebody above me on the ladder waiting for this turn", which is #352's question and the one
        `outranking_waiters` answers the same way. A held waiter on the *same* rung is not ahead: inside a
        rung arrival decides, and that is fair competition, not displacement.
        """
        owed = self._stand_head()
        if owed is None:
            return False
        mine = (ladder_band(rank), self._owner_flag(user_id), rank)
        theirs = self._ladder_order(owed[0])[:3]
        return theirs < mine

    def begin_probe(self, model: str) -> None:
        """Mark `model` as warming: grants for it are blocked until end_probe (#103)."""
        self.probing.add(model)

    def end_probe(self, model: str) -> None:
        self.probing.discard(model)
        # Waiters held out of the swap window can go now if the engine warmed up.
        self._dispatch_next()

    def enqueue(self, entry: QueueEntry) -> None:
        # One queue for every waiter (#393): the entry carries the machine it was admitted against, and
        # that is what makes it *this* machine's queue depth for every counter and reader that asks.
        entry.server_id = self.server_id
        self.wait_queue.put(entry)
        self.queued += 1
        # A single-model deferral can queue while slots are free; if the server drained
        # (or was idle) between the failed grab and this enqueue, hand out immediately.
        # A normal enqueue only happens at `active == max_concurrent`, so this is a no-op
        # there — and the guard keeps a scheduler that serves nothing from granting anything: a
        # machine that has gone away, and one a person has switched off (#406). A machine with
        # no ceiling (#697) reaches here only from those deferrals, never from the count.
        if not self.not_serving:
            self._dispatch_next()

    def release(self, model: str = "", user_id: int | None = None) -> None:
        """Release a held slot and immediately hand it to the next eligible waiter."""
        self.active = max(0, self.active - 1)
        left = self.active_by_model.get(model, 0) - 1
        if left > 0:
            self.active_by_model[model] = left
        else:
            self.active_by_model.pop(model, None)
        # #763: the same pairing as above, keyed by the account the `Slot` was handed to. A release
        # that names no account gives back a slot the count never attributed to anyone (a prewarm
        # probe, a keyless grab), which is the bucket it was taken from.
        mine = self.active_by_user.get(user_id, 0) - 1
        if mine > 0:
            self.active_by_user[user_id] = mine
        else:
            self.active_by_user.pop(user_id, None)
        if self.current_model not in self.active_by_model:
            self.current_model = next(iter(self.active_by_model), None)
        self._dispatch_next()
        self._shared_release_pass()

    def _shared_release_pass(self) -> None:
        """#1176 stage 3: the shared mode's award pass behind this synchronous release.

        #1219's option 1 kept the four sync doors synchronous, so the pass a release owes the fleet's
        rows runs as a detached task instead: give this worker's reserve unit of this machine's cap
        back, and — while this machine still has room — run the ruling's one atomic `UPDATE`
        (follow-on C) so a waiter parked on another worker's line can take the freed slot. This
        machine's own line was served first by the synchronous `_dispatch_next` above; the pass is
        what reaches across the process boundary. `reclaim_dead_workers` rides along unconditionally:
        a SIGKILLed worker's rows and reserve units are taken back by whoever releases next, two
        indexed DELETEs against the registry #1176 stage 1 already keeps.
        """
        backend = get_queue_backend()
        if backend is None or not backend.shared:
            return
        _spawn_shared(self._release_pass(backend))

    async def _release_pass(self, backend: QueueBackend) -> None:
        await backend.release_reserve(self.server_id)
        # #406: a machine a person switched off awards nothing, exactly as the dispatch above it.
        if not self.not_serving and (self.unlimited or self.active < self.max_concurrent):
            held = self.quiet_models() | set(self.guard_holds())
            busy: tuple[str, ...] = ()
            award = True
            if self.single_model_mode and self.active_by_model:
                # #98's model gate, inside the award rather than beside it: a single-model server
                # mid-flight frees its slot to waiters for an in-flight model only, and a model
                # with a probe in flight or a ping-pong hold is not one. When every in-flight
                # model is excluded the dispatch above would award nothing either, so this pass
                # awards nothing either — an empty `busy` would open the gate to every model,
                # which is the one thing #98 forbids.
                busy = tuple(m for m in self._active_model_order()
                             if m not in self.probing and m not in held)
                award = bool(busy)
            if award:
                await backend.award_next(self.server_id, busy=busy, blocked=tuple(held))
        # Opportunistic reclamation rides along: a SIGKILLed worker's rows and reserve units are
        # taken back by whoever releases next — two indexed DELETEs against the registry #1176
        # stage 1 already keeps.
        await backend.reclaim_dead_workers()

    def _owner_flag(self, user_id: int | None) -> int:
        """0 for the server owner's waiter, 1 for everyone else — SPEC-P1's one-rung lift.

        It sits **inside** a rank band, never above it, so ownership orders a request against the
        strangers on its own rung and cannot move it onto another one. Takes the account, not the entry,
        so #473 item 1's `try_acquire` comparison — which has a caller, not a queued entry, in front of
        it — compares the same rung the ladder does.
        """
        return 0 if user_id == self.owner_id else 1

    def _ladder_order(self, entry: QueueEntry) -> tuple[int, int, int, float, int]:
        """The award order, ruled on 2026-11-25 (#386 comment 14113, ruling 2) and the only one (#494):

        Owner High > Owner Medium > Other High > Other Medium > Owner Low > Other Low

        — ownership lifts a request **one rung and no further**. It falls out of this tuple rather than
        out of a branch, which is why the ladder is written down in one place: `(band, owner, rank,
        arrival, seq)`, where `band` (`priority.ladder_band`) splits the ladder at `LOW_TIER_RANK`, so
        the upper two tiers and the bottom tier are two separate competitions. The owner flag is the
        second field, so an owner's Medium (0, 0, 5) beats a stranger's High (0, 1, 2) while an owner's
        Low (1, 0, 8) loses to a stranger's Medium (0, 1, 6) — the two halves of the ruling, one field
        apart. Arrival and seq keep their place behind the rung: first-come still decides inside a rung,
        and #208's keyless rank sits in the bottom band where no account can match `owner_id`, so it
        has no rung to be lifted by.

        Capability gates are *not* in this key and must not be — #98's model gate, #103's probe window
        and #333's swap guards are enforced by the selection predicate, ahead of any order, so no
        amount of owner priority can reach a waiter this machine cannot start (#393's invariant: the
        owner is inside the gate, never above it). #393's own rank-first order, and §6.2's absolute
        owner pass before it, are both superseded by this one; the switch that chose between them is
        retired with them.
        """
        return (ladder_band(entry.rank), self._owner_flag(entry.user_id), entry.rank,
                entry.enqueue_time, entry.seq)

    def _may_award(self, entry: QueueEntry) -> bool:
        """SPEC-Q1 (#497): is this waiter a candidate for a slot freed on **this** machine?

        Two ways in, both facts the waiter itself carries. It was admitted against this machine, which is
        what `server_id` records; or this machine is in its `allowed` set — the candidate list §4
        eligibility built for the request and `acquire_slot` recorded on the entry (#315). The second is
        the ruling: *"a global queue that just feeds machines as slots free up"* (#386 comment 14113,
        ruling 1), so standing at the front of the fleet's line means standing at the front of every
        machine's line that is allowed to answer the request, rather than waiting for the particular box
        the caller happened to walk up to.

        An empty `allowed` means no rule was recorded, and #66 says an unknown rule is neither an exclusion
        nor a guess: `realtime.py` and the hand-built test waiters pass none, so they stay bound to the
        machine they parked on instead of becoming candidates for machines eligibility never spoke about.

        Capability is deliberately not asked here. #98's model gate, #103's probe window, #400's quiet
        period and #333's ping-pong hold (#499) are enforced by the busy/idle branch and the `exclude`
        sets of `_dispatch_next`, ahead of any order — #393's invariant that no rung of the ladder can
        reach a waiter this machine cannot start, which a fleet award makes more important, not less.
        They are enforced there rather than in this predicate because this predicate answers a second
        question too: `outranking_waiters` (#352) counts the waiters standing ahead of a caller, and
        `_displace_for` (#513) picks a victim from the same population. A hold is a *when*, not a *who* —
        the waiter ahead of you on a held pair is still ahead of you, and will be served when the hold
        lifts — so a hold that entered this predicate would quietly change what those two report to the
        operator and to the displacement rule, which no ruling asked for.
        """
        return entry.server_id == self.server_id or self.server_id in entry.allowed

    def _unpark(self, entry: QueueEntry) -> None:
        """Free the queue slot this waiter occupied, on the machine that **parked** it (#497).

        `queued` counts the waiters a machine admitted, and that is what `queue_full()` and #362's
        `Retry-After` read, so it has to follow the waiter rather than the dispatch. Under SPEC-Q1 a slot
        freed on machine B can hand out machine A's waiter: decrementing B would leave A holding a depth
        nothing is waiting on — turning callers away at a cap no one occupies — while B's own count, which
        never included this waiter, went negative.

        `peek`, not `get`: a machine whose scheduler is gone has no counter left to correct, and building
        one in order to decrement it would resurrect a machine nothing routes to.
        """
        home = self if entry.server_id == self.server_id else scheduler_registry.peek(entry.server_id)
        if home is not None:
            home.queued = max(0, home.queued - 1)

    def _pop_next(self, exclude: set[str] | None = None) -> QueueEntry | None:
        # Cancelled waiters are skipped. `exclude` (probing models, #103) holds matching waiters back —
        # the stash-and-repush this replaced existed only because a heap cannot be filtered without
        # draining it; a selection over one queue leaves a non-matching waiter exactly where it was, in
        # the same order. The order itself is SPEC-P1's ladder (`_ladder_order`): the rung the waiter
        # sits on, then ownership inside that rung, then arrival. A waiter whose residency stand is owed
        # here is held back by the same mechanism, for the same reason (#473 item 1): it stays in the
        # queue, in the same order, and is granted when its stand opens.
        return self.wait_queue.take(
            where=lambda e: (self._may_award(e) and not self._stand_owed(e)
                             and not (exclude and e.model in exclude)),
            key=self._ladder_order,
        )

    def _pop_for_model(self, model: str) -> QueueEntry | None:
        """Waiters targeting `model` (#98 affinity), in the ladder order.

        Same order as `_pop_next`; the rescan-and-stash this replaces preserved that order by hand
        because a heap has no way to ask for a subset, and a key does."""
        return self.wait_queue.take(where=lambda e: self._may_award(e) and e.model == model
                                    and not self._stand_owed(e),
                                    key=self._ladder_order)

    def wait_facts(self, model: str, *, now: float | None = None) -> tuple[int, float]:
        """How many live waiters on **this server** target `model`, and the wait they have accrued.

        The per-server projection of #314's `backlog_by_model()`, for a decision that is about one
        machine rather than the fleet: #344's eviction price asks "how much waiting is this server's
        queue holding", and the fleet-wide reader is a scan over the whole queue — the one its own
        docstring says is not on the request path. Same exclusions as that reader makes, for the same
        reasons (#169's departed callers stay in the queue until a selection skips them, and a waiter
        whose future is already resolved has been granted and is no longer waiting), and the same bound:
        a machine's queue is bounded above by the fleet's `queue_global_depth` (SPEC-R1 retired the
        per-machine cap, so the fleet depth is the only ceiling the scan can lean on).

        `waited_s` is the *sum* of the waiters' elapsed wait rather than the oldest one: #344 prices
        a swap against the queueing it removes, and that is the whole cohort's wait, not one
        caller's. `(0, 0.0)` means no live waiter targets this model on this machine. A caller that
        finds no scheduler at all asks nothing rather than reading that zero as "nobody is waiting"
        (#66): a server the router has never queued for has no queue to report, which is a different
        fact from an empty one.
        """
        now = now if now is not None else time.monotonic()
        waited = 0.0
        waiting = 0
        for entry in self.wait_queue.waiting(self.server_id):
            if entry.model != model:
                continue
            waiting += 1
            waited += max(0.0, now - entry.enqueue_time)
        return waiting, waited

    def outranking_waiters(self, rank: int, user_id: int | None) -> int:
        """#352: how many live waiters hold a slot ahead of this request **on the queue's order**.

        Mirrors `_pop_next` rather than approximating it from `queued`, because a queue of ten waiters
        can contain none that outrank this request, and the distinction is the whole question #352 asks
        ("is this client being outranked here, or merely late?"). What "ahead" means is therefore the
        ladder's rung comparison SPEC-P1 ruled: entries on a rung strictly above this request's are
        ahead of it, and a waiter on the *same* rung is not, because inside a rung the ladder orders on
        arrival, which is fair competition for the next slot rather than the priority displacement the
        ticket names. Under the two orders this used to mirror, that exclusion was a compromise: the
        owner pass made a request's real place in line depend on which pass it joined, so an owner's
        request waited behind owner waiters only, and #393's ruled order put rank first so every
        better-ranked waiter was ahead whatever the account. The ladder needs no such branch — one rung
        comparison describes the line the request is really in, and it is the comparison `_pop_next`
        itself makes.

        #154's family affinity and #98's single-model gate can still defer a waiter past its rung, so
        this is plain-ladder order ahead of rank-aware drain: it answers "is somebody above me waiting",
        not "exactly who goes next".

        Read-only and bounded: since #497 it scans the fleet's queue rather than this machine's share of
        it, because that is the line the request really stands in, and the whole queue is capped by
        `queue_global_depth` (§5) — a bound the router enforces on admission, so this is a scan over work
        the fleet is already holding.
        """
        mine = (ladder_band(rank), 0 if user_id == self.owner_id else 1, rank)
        return sum(
            1 for entry in self.wait_queue.parked()
            if self._may_award(entry)
            and (ladder_band(entry.rank),
                 0 if entry.user_id == self.owner_id else 1, entry.rank) < mine
        )

    def _displace_for(self, rank: int, user_id: int | None) -> QueueEntry | None:
        """SPEC-F4's ruled half (#513): the lowest-ranked waiter in **this machine's line**, if an
        arrival of `rank` strictly outranks it — otherwise None, and the arrival is refused as before.

        The population is the same one `outranking_waiters` reads and for the same reason: the line a
        request really stands in is the fleet's queue filtered by `_may_award`, because after #497 those
        are the waiters this machine's dispatcher would have put in the freed slot. Displacing somebody
        this machine could never have served would take away a place the arrival has no claim on, and the
        ladder comparison itself needs a machine — the owner flag is one machine's owner, so "lowest" is
        only defined relative to a box whose owner may be lifted one rung.

        Two exclusions, both of them other rulings rather than caution:

        * a waiter paying a residency hold **here** is not a victim. SPEC-F2 (#473 item 1) ruled that
          rank decides the turn and built the stand as that ruling's acting half; spending a machine's
          residency commitment to make room for an arrival would undo a protection with a measured
          history (#441's pathological hold, #446's contention finding) in order to serve a request the
          stand is already ranked ahead of.
        * a waiter on the **same rung** is not a victim, even if it arrived first. `_ladder_order` puts
          arrival inside a rung and calls it fair competition (`_outranked_by_stand` and
          `outranking_waiters` make the same comparison), so an arrival may take a place from a waiter it
          outranks on the ladder and from nobody else. That is also what stops the mechanism from
          becoming a new way for a caller to push its own queue back.

        `rank`/`user_id` describe the arrival, which has no entry yet; the rung is built exactly as
        `_outranked_by_stand` builds it, so the two comparisons cannot disagree about who is higher.
        """
        mine = (ladder_band(rank), self._owner_flag(user_id), rank)
        worst: QueueEntry | None = None
        worst_key: tuple[int, int, int, float, int] | None = None
        for entry in self.wait_queue.waiting():
            if not self._may_award(entry) or self._stand_owed(entry):
                continue
            key = self._ladder_order(entry)
            if worst is None or key > worst_key:
                worst, worst_key = entry, key
        if worst is None or worst_key is None or worst_key[:3] <= mine:
            # The two are always assigned together below, so the middle test is never what stops this;
            # it is what lets either type checker know the subscript on the right is a tuple (#422).
            # `mine` must be **strictly** better on the rung comparison to take a place. `worst_key` is
            # the largest (lowest-priority) key in the line, so `worst_key[:3] <= mine` is the arrival
            # failing to outrank even that one — and comparing only the first three fields is what makes
            # it a rung comparison rather than an arrival-time one (`_ladder_order`'s tail).
            return None
        return worst

    def displace(self, victim: QueueEntry, by_rank: int) -> None:
        """Send `victim` back to the tail of the fleet's queue, keeping its wait (#513, SPEC-F4).

        Three facts the ruling fixes, and the arithmetic they force:

        * The victim is **re-queued, not refused**. It keeps its future, its `allowed` rule, its key,
          its model and the shadow verdict already booked on it; only `enqueue_time` and `seq` change,
          which is the whole of "to the tail": inside its own rung it goes behind every waiter standing
          there now, and it stays where the ladder puts its band.
        * Its patience clock is **not** restarted. The caller is suspended on `await` of the same
          future with `queue_wait_timeout_s` fixed when it parked, so displacement cannot extend a
          wait — a caller that keeps being pushed ends in the visible `504 queue_timeout` the ruling
          names, not in an indefinitely extended one. That is the bound it asked for, and it needed no
          new mechanism to hold.
        * The depth credit **stays**. Nothing is removed from the fleet's line, so `queued` does not
          drop; the arrival adds its own place on top. `global_queued()` therefore sits above
          `queue_global_depth` by exactly the number of waiters currently displaced, which is the
          honest reading — `queued` is what #362's `Retry-After`, #344's eviction price and #314's
          startability read, and all three want the waiters that are really there. What the cap now
          bounds is how many waiters an arrival may **join** without outranking one of them, and the
          two bounds that keep the displaced population finite are #342's per-key depth (checked
          before this, and never displaced across credentials) and patience.

        The caller of `_unpark` is *not* this function: no slot freed, no award happened, and the
        dispatcher has nothing to re-run.
        """
        now = time.monotonic()
        waited_ms = int((now - victim.enqueue_time) * 1000)
        self.wait_queue.discard(victim)
        victim.enqueue_time = now
        victim.seq = next(_seq)
        victim.displaced_times += 1
        victim.pushed_by_rank = by_rank
        self.wait_queue.put(victim)
        # The interesting events are the ones worth a line, as with every shadow in this module:
        # nothing is logged when there is nobody to displace.
        log.info("queue_displacement", server_id=self.server_id, admitted_rank=by_rank,
                 displaced_rank=victim.rank, displaced_band=ladder_band(victim.rank),
                 displaced_wait_ms=waited_ms, displaced_times=victim.displaced_times,
                 queue_depth=scheduler_registry.global_queued())

    def _peek_head(self) -> QueueEntry | None:
        """The waiter that would win this machine's next slot, without taking it (affinity peek).

        Ranked by the ladder, because #154's family preference acts on this head and #315's shadow
        reports *why* a pick won: a peek that used plain rank while the dispatcher used the ladder
        would have the affinity branch and the verdict disagree about who is next. It scans the fleet's
        queue and filters on `_may_award` (#497), which is the same set `_pop_next` pops from: a peek
        over only the waiters parked here would have the affinity branch prefer a family while the award
        went to a waiter from another machine, and the shadow's reason would describe a line nobody drew.

        Since #473 item 1 it also skips a waiter whose residency stand is owed here: this is a peek at **who
        can take the slot**, and a held waiter cannot. `_stand_head` is the reader that asks about held
        waiters on purpose, and `outranking_waiters` (#352) still counts them, because "somebody above me is
        waiting" is true of them and that is the fact #473 was opened about.
        """
        key = self._ladder_order
        best: QueueEntry | None = None
        for entry in self.wait_queue.waiting():
            if not self._may_award(entry) or self._stand_owed(entry):
                continue
            if best is None or key(entry) < key(best):
                best = entry
        return best

    def _pop_for_family(self, family: str, exclude: set[str] | None = None) -> QueueEntry | None:
        """Waiters of `family` (#154 drain affinity), in the ladder order.

        Same order and same selection shape as `_pop_for_model`: the rescan that filtered by family
        existed only because a heap has no way to ask for a subset. `exclude` (#400) is the same
        hold-back `_pop_next` takes, for the same reason: a pop is what commits the slot, so a model
        this machine will not start has to be left in the queue by the selection rather than taken out
        of it and put back — a waiter removed from the queue and not granted is a waiter nothing can
        answer, not even `fail_all` at a drain.
        """
        return self.wait_queue.take(
            where=lambda e: (self._may_award(e) and e.family == family
                             and not self._stand_owed(e)
                             and not (exclude and e.model in exclude)),
            key=self._ladder_order,
        )

    def _prefers_family(self, head: QueueEntry | None) -> bool:
        """#154's drain-point preference condition, stated once.

        Shared by `_pop_affine`, which acts on it, and by #315's shadow, which needs to say *why* a
        pick won. Keeping it in one place is what stops the shadow's reason drifting away from the
        branch the dispatcher really took — the same reason #352's `outranking_waiters` mirrors
        `_pop_next` rather than approximating it from counters.
        """
        return bool(
            self.single_model_mode and self.last_family and head is not None
            and head.family != self.last_family
            and (time.monotonic() - head.enqueue_time)
            < get_settings().family_affinity_max_wait_s
        )

    def _pop_affine(self, extra_excluded: set[str] | None = None) -> QueueEntry | None:
        """Idle/drain-point admission, #98 base + #154 family affinity.

        Base: best-ranked waiter across all models (_pop_next, unchanged). Exception:
        when the server just served family F and the best-ranked waiter targets another
        family, prefer the best waiter of F — a JIT engine reloads per family switch,
        and alternating families every drain turns every switch into churn (the 5700xt
        batchsoak: chat batch → embedding batch → chat batch… each alternation a swap
        window, 503 model_warming + instant 500/502s). Starvation bound: once the
        best-ranked cross-family waiter has waited `family_affinity_max_wait_s`, plain
        global order wins again, so a family can be preferred, never monopolised.

        `extra_excluded` (#400) holds back models this machine has been kept off by the quiet period,
        alongside `probing`. It is applied **inside the selection**, on both pops below, because a pop
        commits: taking a waiter out of the queue for a model this machine will not start and then
        granting nothing would leave a caller whose future nothing can resolve, and whom even `fail_all`
        at a drain cannot fail — the waiter is no longer in the queue to fail. Selecting around it is
        also what `_pop_next` already does for `probing`, for the same reason: a non-matching waiter
        stays in the queue, in the same order.
        """
        head = self._peek_head()
        if head is None:
            return None
        blocked = set(self.probing)
        if extra_excluded:
            blocked |= extra_excluded
        if self._prefers_family(head):
            entry = self._pop_for_family(self.last_family or "", blocked)
            if entry is not None:
                return entry
        return self._pop_next(exclude=blocked or None)

    def _active_model_order(self) -> list[str]:
        # Batch the model just served first, then any other in-flight models (only
        # reachable when the flag was enabled mid-batch).
        order: list[str] = []
        if self.current_model is not None and self.current_model in self.active_by_model:
            order.append(self.current_model)
        order.extend(m for m in self.active_by_model if m != self.current_model)
        return order

    def _dispatch_next(self) -> None:
        if self.not_serving:
            # #406: a machine a person switched off hands out nothing — including the slot an in-flight
            # request is about to free when it finishes. That dispatch was #124's drain; queued work does
            # not drain through a machine that is not to be used (see `out_of_service`).
            return
        # #315: the shadow reads the fleet-wide alternative *before* this machine's heap is popped, so
        # the two picks are candidates for the same slot rather than today's winner and whatever is
        # left after it. `head` is read beside it: the affinity branch needs the same peek the branch
        # itself made, and a reason guessed afterwards from the queue would describe a queue the
        # dispatcher had already changed.
        shadow_on = get_settings().backlog_shadow_enabled
        # #400: the models this machine is being kept off by the quiet period. The guard that decides it
        # lives in `routing/warmth`, which the scheduler must not reach into; the projection is the
        # sanctioned door, and this is the point where it matters. Before #397's projection existed the
        # guard was consulted only when the router chose *which machine* to admit against, so a waiter
        # already in this machine's queue was handed the freed slot and walked straight into the
        # eviction — #400's original finding, that on a one-slot machine with a queue the cap bounded
        # nothing that mattered. Read once per dispatch, not per pop: nothing inside this loop can move
        # a quiet deadline, because nothing inside it serves anything.
        quiet = self.quiet_models()
        # #499: #333's ping-pong hold joins it by the maintainer's ruling of 2026-12-14, for the same
        # reason and with the same treatment. Two reads because the two claims are separate states that
        # warmth clears apart (`clear_held` / `clear_quiet`); one set handed down, because the dispatcher's
        # question is only "may this machine begin this model", and both answers are no.
        holds = self.guard_holds()
        held = quiet | set(holds)
        # #697: an unlimited machine dispatches until its line is empty — there is no count to
        # stop at. The loop stays bounded by the queue draining: every grant pops one entry, and
        # the holds inside (quiet period, residency, the model gate) break it as before.
        while self.unlimited or self.active < self.max_concurrent:
            # #473 item 1 (SPEC-F2): rank decides the turn, so a slot is not handed to lower-ranked traffic
            # while the best-ranked candidate for it is paying a residency hold on this machine. Read before
            # the shadow peek: a slot this machine is deliberately holding is not a slot the shared backlog
            # filled elsewhere, and booking `idle_fill` on it would record a missed award that never happened.
            owed = self._stand_head(held)
            if owed is not None:
                self._arm_stand_wake(*owed)
                break
            head = self._peek_head() if shadow_on else None
            alt = scheduler_registry.shared_backlog_pick(self.server_id) if shadow_on else None
            entry: QueueEntry | None = None
            busy = self.single_model_mode and bool(self.active_by_model)
            if busy:
                # Busy: freed slots go only to waiters for an in-flight model. Other-model
                # waiters stay queued until that model has fully drained (#98). A model with
                # a warm probe in flight is skipped too — the engine is mid-load (#103).
                for model in self._active_model_order():
                    if model in self.probing or model in held:
                        continue
                    entry = self._pop_for_model(model)
                    if entry is not None:
                        break
            else:
                # Idle/drain point (or multi-model mode): #98 global order, with the #154
                # same-family preference on single-model servers.
                entry = self._pop_affine(held)
            if entry is None:
                # Nothing this machine's own queue could put in the freed slot. If the shared backlog
                # had a waiter entitled to this machine, that is `idle_fill` — a slot unused while
                # somebody waiting elsewhere was allowed here — and it is booked on the *missed*
                # waiter's row, because there is no winner row to carry it.
                if alt is not None:
                    self._note_backlog_shadow(None, alt)
                if held:
                    # #400: the slot is empty because of a deadline, not because of an empty queue, and
                    # no future event is coming to fill it — the machine is idle, so nothing will release,
                    # and no new arrival may be assumed. The quiet deadline itself wakes the dispatcher,
                    # and since #499 so does #333's hold: same trap, same remedy.
                    self._arm_hold_wake(holds)
                break
            if alt is not None:
                self._note_backlog_shadow(entry, alt, self._pick_reason(entry, head, busy=busy))
            self._occupy(entry.model, entry.family, entry.user_id)
            # #497: name the machine that freed the slot before resolving the future, so the winner's
            # `Slot` and the walk's forward hop can both find the granting machine. Written here rather
            # than inferred afterwards: this is the only instant that knows which dispatch handed the slot.
            entry.granted_by = self.server_id
            # #572 (SPEC-H4): this machine is not the one the waiter's hold is about, and a hold belongs to
            # the box that dispatches. Name the instant it may leave and wake it, so the caller stops paying
            # for a pair that will not serve it instead of finishing the wait and then walking away from it.
            held_stand = entry.stand
            if held_stand is not None and not held_stand.open and held_stand.server_id != self.server_id:
                held_stand.granted_elsewhere_at = time.monotonic()
                if held_stand.wake is not None:
                    held_stand.wake.set()
            self._unpark(entry)
            if not entry.future.done():
                entry.future.set_result(True)
            # One release normally frees exactly one slot, so the loop guard ends the
            # dispatch there. A single-model server that just drained can grant several
            # same-model waiters at once — they must run concurrently, not one per release.

    def _arm_hold_wake(self, guard_holds: dict[str, float]) -> None:
        """Wake the dispatcher when this machine's earliest hold deadline runs out (#400, #499).

        A machine held at its own drain point has no next event: nothing in flight to release, nothing
        arriving to enqueue. Without this the waiter would sleep to `queue_wait_timeout_s` for a hold
        that ended seconds ago, which is the guard becoming the refusal #165 says it must never be.
        #333's ping-pong hold falls into the same trap once the award honours it (#499), so it is armed
        here too rather than beside it: one handle, and the earliest of the two deadlines is the one that
        matters.

        One handle per machine, replaced rather than stacked, and cancelled whenever the machine stops
        existing: a timer that outlives `registry.drop` would grant a slot on a scheduler nothing routes
        to any more, for waiters that still sit in the fleet's one queue.

        `guard_holds` is the read the dispatch already made — the seconds it carries are the ones this
        dispatch decided to wait, floor applied, so the wake cannot arm against a hold the dispatch
        already waived. The quiet half is re-read: `_quiet_left` is a dictionary lookup, and the quiet
        deadline is allowed to move between two dispatches in a way the guard's is not.
        """
        left = min(
            [self._quiet_left(model) for model in self.quiet_models()]
            + list(guard_holds.values()),
            default=0.0,
        )
        if self._wake is not None:
            self._wake.cancel()
            self._wake = None
        if self.not_serving or left <= 0:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # synchronous harness with no loop: a release or an enqueue will re-run the dispatcher
        self._wake = loop.call_later(left, self._dispatch_next)

    def cancel_wake(self) -> None:
        """Drop any pending #400 re-dispatch and any pending #473 stand re-dispatch for this machine."""
        if self._wake is not None:
            self._wake.cancel()
            self._wake = None
        if self._stand_wake is not None:
            self._stand_wake.cancel()
            self._stand_wake = None

    def _pick_reason(self, entry: QueueEntry, head: QueueEntry | None, *, busy: bool) -> str:
        """Which of today's mechanisms handed the slot to `entry`, reported from the branch it came
        through rather than inferred from the queue afterwards.

        The order is the dispatcher's real order of decision: on a busy single-model host #98 tries the
        batched model first, then #154's family preference at the drain point, and only then the ladder,
        which is what every branch ultimately pops with. #98's batch is only a *preference* between
        models already in flight, so a pick for a non-current in-flight model is reported as plain order —
        the shared backlog applies the same gate there and the only difference left is which machine held
        it.

        `REASON_OWNER` therefore means "neither the batch nor the family branch had a claim, and this
        waiter holds the account that owns the machine" — SPEC-P1's rung being what filled the slot. It
        does not assert the rung was decisive: the counterfactual ranks on plain rank with no ownership in
        it at all, so an owner whose rank alone puts it first still reports this way, and #405 is the open
        ticket for reading the columns as *which branch won* rather than *which rule was worth removing*.
        """
        if busy and entry.model == self.current_model:
            return REASON_MODEL_BATCH
        if self._prefers_family(head) and entry.family == self.last_family:
            return REASON_FAMILY
        if entry.user_id == self.owner_id:
            return REASON_OWNER
        return REASON_ORDER

    def _note_backlog_shadow(self, actual: QueueEntry | None, alt: SharedBacklogPick,
                             reason: str = REASON_ORDER) -> None:
        """#315: record what one shared backlog would have handed this slot, deciding nothing.

        The verdict is booked on the request it describes — the waiter that took the slot when the
        shared backlog preferred someone else, or the waiter it passed over when this machine's own
        queue could not fill the slot. `acquire_slot` reads it off the entry when the wait ends, so it
        reaches the ledger row whether the request was served or refused.

        First verdict wins: a waiter that already carries one keeps it, because the first thing the
        shared backlog would have done differently about a request is the fact worth reading, and
        re-marking it on every later freed slot would report the last miss instead of the first.
        """
        entry, others = alt.entry, alt.others
        target = entry if actual is None else actual
        if target.shadow is not None:
            return
        now = time.monotonic()
        decision = decide(
            actual=_backlog_pick(actual, now) if actual is not None else None,
            alt=_backlog_pick(entry, now), alt_count=others, reason=reason,
            alt_startable=alt.startability.state)
        if decision is None:
            return
        target.shadow = decision
        if decision.verdict != VERDICT_SAME:
            # Same discipline as #352's `pin_flip_shadow` and #344's eviction line: the interesting
            # verdicts are the ones worth a line, and `same` is the fleet's steady state.
            # #397 adds `alt_startable`: whether this machine could have *begun* the model, which is
            # the difference between "a waiter was reachable here by rule" and "this slot went unused
            # while a request that could have run here sat elsewhere".
            log.info("shared_backlog_shadow", server_id=self.server_id, verdict=decision.verdict,
                     reason=reason, alt_rank=decision.alt_rank, alt_wait_ms=decision.alt_wait_ms,
                     alt_model=decision.alt_model, alt_others=decision.alt_count,
                     alt_startable=decision.alt_startable,
                     filled=actual is not None)

    def cancel_waiter(self, entry: QueueEntry) -> None:
        """A waiter timed out / disconnected: drop it from the queue accounting."""
        if not entry.cancelled:
            entry.cancelled = True
            self.queued = max(0, self.queued - 1)

    def fail_all(self, exc: BaseException) -> None:
        """Server went away: fail every waiter parked on it and stop admitting.

        Today a waiter's only home is still this machine's share of the queue, so "the server died" and
        "your wait is over" are the same event. Under #393's fleet rule a waiter may keep waiting for
        another machine, which is a different act and lives in the registry; this stays the terminal one
        until SPEC-Q1 makes the re-route real.
        """
        self.closed = True
        self.cancel_wake()  # #400: no re-dispatch for a machine that has stopped existing
        self.wait_queue.fail_parked(self.server_id, exc)
        self.queued = 0
        self.active_by_model.clear()
        # `active_by_user` is deliberately NOT cleared (#763): the requests on this machine are still
        # running and still hold their slots, and each one releases here later. Zeroing the per-model
        # table is about admission state a dead machine will never gate again; zeroing the per-account
        # one would under-report traffic that is genuinely still in flight.
        self.current_model = None
        self.last_family = None  # family bias is only meaningful for a live batch sequence
        self.probing.clear()


@dataclass(frozen=True)
class BacklogServer:
    """One server's share of a model's waiting population (#314's reader)."""

    server_id: int
    waiting: int
    oldest_wait_s: float


@dataclass(frozen=True)
class ModelBacklog:
    """Every request still waiting for one engine model, across every server (#314).

    This is the shape the maintainer's scheduling model asks for: *"we are getting a backlog of
    requests for such and such model"* — not a queue depth on one machine. #312's replication rule
    and #315's dispatch trigger are both meant to read this, which is why it lives beside the
    heaps it counts rather than in a metrics module that would have to be kept in step with them.

    `model` is the engine model id the waiters target; `""` is the model-agnostic lane (a
    capability endpoint, or a caller from before #98 that named no model).
    """

    model: str
    waiting: int
    oldest_wait_s: float
    servers: list[BacklogServer]


@dataclass(frozen=True)
class SharedBacklogPick:
    """What one fleet-wide queue would have handed this machine's next free slot (#315, #397).

    `entry` is the best-ranked live waiter whose allowed-machine rule includes this machine and whose
    model this machine's admission rules permit; `others` counts the *other* live waiters it could also
    have served at this instant.

    `startability` (#397) is what this machine could actually have **begun** that model, as opposed to
    being permitted to queue it. It is not a filter — the pick is the same one #315 described — because
    a shadow that hid the un-startable cases would make the old rows and the new ones incomparable, and
    the difference between "reachable by rule" and "ready to run" is the measurement. It travels with
    the pick so a `cross_server` or `idle_fill` row can say which of the two it was.
    """

    entry: QueueEntry
    others: int
    startability: Startability


class SchedulerRegistry:
    def __init__(self) -> None:
        self._by_server: dict[int, ServerScheduler] = {}
        # **The fleet's one queue** (#393). Owned here and injected into every scheduler this registry
        # builds, so "one queue for every waiter" is a property of the live router rather than of the
        # module — a `ServerScheduler` constructed outside the registry (a test's scratch machine) gets
        # its own queue and cannot have its waiters granted by, or grant, a real machine's slot.
        self.wait_queue = WaitQueue()
        # #397: the load-state projection, one machine's worth of facts each. Deliberately *not* keyed
        # inside `ServerScheduler`: schedulers are created on a machine's first admission, and residency
        # has been learnable since #366 from the health cycle alone. A projection hung off the scheduler
        # would be blind for exactly the machines nobody has routed to yet — the idle machines #393's
        # idle-fill question is about.
        self.load_states = LoadStateMirror()

    def startability(self, server_id: int, model: str) -> Startability:
        """Can machine `server_id` begin `model` right now, and what would that cost (#397)?

        This is the single predicate #393's award order and #345's volunteer act both need, and the
        only door to the answer: callers ask here rather than assembling it from `warmth` reads, so
        there is one place that decides what "startable" means. Synchronous, allocation-free on the
        common path, and it touches neither the engine nor the database — every fact was written by the
        cycles that already run.

        The scheduler's own state outranks the projection in two places, because those are facts this
        process holds directly rather than mirrors of anything:

        * a model in flight here (`active_by_model`) is resident here, whatever a warm-window expiry or
          a native read says, which is the third residency source #333's guard decides with;
        * a model with a warm probe in flight (`probing`) is *loading*, and rule 16 grants it nothing —
          not even a free slot.

        A machine with no scheduler at all is asked, not skipped: it may still hold a mirrored
        residency fact from a health-cycle read (#366), and a machine that has never queued is precisely
        the machine an idle-fill decision wants to place work on.
        """
        if not model:
            # A model-agnostic waiter (a capability endpoint, or a caller from before #98) names no
            # model, so there is nothing to be startable *for*: not-a-question, not a refusal (#66).
            return Startability(START_UNKNOWN)
        sched = self._by_server.get(server_id)
        if sched is not None:
            if sched.active_by_model.get(model, 0) > 0:
                return Startability(START_RESIDENT)
            if model in sched.probing:
                return Startability(START_LOADING, est_load_ms=self.load_states.est_load_ms(server_id, model))
        fact = self.load_states.claim(server_id, model)
        est = self.load_states.est_load_ms(server_id, model)
        if fact is None:
            return Startability(START_UNKNOWN, est_load_ms=est)
        if fact.state in (START_HELD, START_QUIET, START_REFUSED):
            return Startability(fact.state, est_load_ms=est,
                                retry_after_s=retry_after_s(fact.until))
        return Startability(fact.state, est_load_ms=est)

    def startability_snapshot(self, server_id: int) -> dict[str, dict[str, Any]]:
        """Every (model, answer) this machine has a fact for, in ledger-free live form (#470).

        #397 wrote `backlog_alt_startable` to separate "a waiter was reachable here by rule" from
        "this slot went unused while a request that could have run here sat elsewhere". On the live
        fleet that column answered `unknown` for 100 % of the idle-fill cases (#470 measured 73, then
        76 on a later window), and nothing an operator could read said whether the projection held
        nothing for that pair or the shadow had asked about another machine. A read with no policy of
        its own: it never invents a state, and the pair list is the union of what the mirror claims,
        what is in flight here, and what is mid-probe — the three sources `startability` itself ranks.

        Every entry is produced by `startability`, not assembled from the mirrors, so the numbers an
        operator reads are the numbers the dispatcher decided with. That is the point of publishing
        the read here rather than dumping `load_states`: a projection the reader cannot check against
        the decision is a second truth (#227 rule 4's shape).
        """
        sched = self._by_server.get(server_id)
        models = set(self.load_states.snapshot(server_id))
        if sched is not None:
            models.update(m for m, n in sched.active_by_model.items() if n > 0)
            models.update(sched.probing)
        out: dict[str, dict[str, Any]] = {}
        for model in sorted(models):
            start = self.startability(server_id, model)
            out[model] = {
                "state": start.state,
                "est_load_ms": start.est_load_ms,
                "retry_after_s": start.retry_after_s,
            }
        return out

    def get(self, server: Server) -> ServerScheduler:
        sched = self._by_server.get(server.id)
        if sched is None:
            sched = ServerScheduler(
                server.id, server.owner_id, server.max_concurrent,
                single_model_mode=server.single_model_mode,
                wait_queue=self.wait_queue,
            )
            self._by_server[server.id] = sched
        else:
            sched.max_concurrent = max(0, server.max_concurrent)  # 0 = unlimited (#697)
            sched.owner_id = server.owner_id
            sched.single_model_mode = server.single_model_mode  # live re-read (#98)
            sched.closed = False  # server is live again
        return sched

    def peek(self, server_id: int) -> ServerScheduler | None:
        return self._by_server.get(server_id)

    def global_queued(self) -> int:
        return sum(s.queued for s in self._by_server.values())

    def global_active(self) -> int:
        """Requests holding a slot on some machine **right now**.

        The only reader is #716's compaction gate, which needs the two counters together: `global_queued`
        alone would let the database rewrite start the moment a queue drained, while twenty requests were
        still about to write their ledger rows into the file `VACUUM` is about to take exclusively.
        """
        return sum(s.active for s in self._by_server.values())

    def active_for_user(self, user_id: int) -> int:
        """Requests `user_id`'s account holds a slot for right now, on **every** machine (#763).

        The Dashboard's own-traffic tile is the only reader, and it needs the fleet-wide sum rather
        than a per-server one: this viewer's requests run on machines they do not own, and #206 withholds
        those machines' load figures from them. Nothing is withheld here, because the figure describes
        the viewer's own traffic, not another owner's engine — the same reason `realtime_session_rows`
        scopes by key ownership instead of by server.

        A machine with no scheduler contributes nothing, as in `global_queued`: `drop` has removed it,
        so the requests it held are no longer the router's to count.
        """
        return sum(sched.active_by_user.get(user_id, 0) for sched in self._by_server.values())

    def key_waiting(self, key_id: int | None) -> int:
        """#342: how many live waiters the fleet's one queue is holding for one credential.

        ``None`` (a keyless caller, #208) answers 0 rather than counting every keyless waiter under one
        shared identity: there is no key to bound, and the ticket left keyless callers out of the bound
        rather than deciding them, so the honest answer is "not counted".
        """
        if key_id is None:
            return 0
        return self.wait_queue.key_waiting(key_id)

    def backlog_by_model(self) -> list[ModelBacklog]:
        """Waiting requests grouped by the model they target, across every server (#314).

        Read from the queue rather than from the `queued` counters: those say how many waiters a
        server holds, not what they are waiting *for*, and the model is the whole point of this
        reader. The scan is bounded by the queue limit itself (`queue_global_depth` fleet-wide —
        SPEC-R1 retired the per-machine cap that used to bound it tighter), so it is cheap enough for a
        dashboard poll and for a scheduler deciding whether to volunteer a machine — it is not on
        the request path.

        Two kinds of entry are not a backlog. A cancelled one: #169 drops a waiter from the
        accounting the moment its client vanishes, but the queue entry itself stays until something
        selects past it (lazy deletion), so a departed caller must be skipped here. And a waiter
        whose slot future is already resolved: it has been granted, so it is no longer waiting.
        """
        now = time.monotonic()
        by_model: dict[str, dict[int, tuple[int, float]]] = {}
        for entry in self.wait_queue.waiting():
            seen = by_model.setdefault(entry.model, {}).get(entry.server_id)
            count, earliest = seen or (0, entry.enqueue_time)
            by_model[entry.model][entry.server_id] = (count + 1, min(earliest, entry.enqueue_time))
        rows: list[ModelBacklog] = []
        for model, per_server in by_model.items():
            rows.append(ModelBacklog(
                model=model,
                waiting=sum(count for count, _ in per_server.values()),
                oldest_wait_s=round(now - min(e for _, e in per_server.values()), 3),
                servers=[
                    BacklogServer(sid, count, round(now - earliest, 3))
                    for sid, (count, earliest) in sorted(per_server.items())
                ],
            ))
        # Most urgent first: the model with the longest-waiting request is the one a scheduler
        # should act on, which is what makes this list directly readable by #312 and #315.
        rows.sort(key=lambda b: (-b.oldest_wait_s, -b.waiting, b.model))
        return rows

    def shared_backlog_pick(self, server_id: int) -> SharedBacklogPick | None:
        """#315 shadow: the waiter one fleet-wide queue would hand this machine's next free slot.

        This is the counterfactual of the design #315's body records — one queue of waiters, each with
        an allowed-server rule, a freed slot going to the best-ranked waiter whose rule matches the
        machine and whose model that machine can serve now. It is built from the one queue the router
        already holds rather than from a second structure, because a shadow that ranked a parallel copy
        of the truth would measure its own bookkeeping.

        What it keeps is what today's dispatcher knows about the *machine*: #98's model gate and #103's
        probe window, through `ServerScheduler._may_take`, and a residency hold owed to this machine,
        through `_stand_owed` (#606). What it drops is queue shape — §6.2's owner pass, #98's batch order,
        #154's family preference — so the order is plain
        `(rank, enqueue_time, seq)` across every waiter, exactly §6.1's priority with #208's keyless
        tier below it. #393's build adds this pick's *selection rule* to the dispatcher, not a second
        place to look for waiters: the waiters were always one queue's worth.

        A waiter with no recorded allowed rule is not a candidate: an unknown rule is neither an
        exclusion nor a guess (#66), and inventing eligibility for it would put a machine in the
        counterfactual that eligibility had actually ruled out for that request.

        Returns the pick — the waiter, how many *other* live waiters this machine could have served at
        this instant, and what #397's `startability` says about whether this machine could have
        *begun* its model — or None when the fleet-wide backlog holds nothing it could take: that is
        "nothing was held up", not a verdict. Bounded by the queue limit itself
        (`queue_global_depth` fleet-wide, since SPEC-R1 retired the per-machine cap), the
        same as `backlog_by_model`; it runs on the dispatch path only while `backlog_shadow_enabled` is
        on.
        """
        target = self._by_server.get(server_id)
        if target is None or target.not_serving:  # #406: a cut machine is not a slot anybody is owed
            return None
        best: QueueEntry | None = None
        eligible = 0
        for entry in self.wait_queue.waiting():
            # Same two exclusions `backlog_by_model` makes: a departed caller still sitting in the
            # queue, and a waiter whose slot has already been granted. `waiting()` has already dropped
            # both; what remains is the machine's own rules.
            if not entry.allowed:
                continue
            if server_id not in entry.allowed or not target._may_take(entry.model):
                continue
            # #606: a waiter paying a residency hold **on this machine** stays in the fleet's line but
            # cannot be given its slot yet (#473 item 1), and every pop here holds it back
            # (`_pop_next`, `_pop_for_model`, `_peek_head`). A counterfactual that still names it measures
            # a difference that does not exist: when `_stand_head` declines to hold the slot for longer
            # than one turn — the price bound #473 rules — the pop returns nothing, this same waiter is
            # still `alt`, and the row books `idle_fill` on the caller the machine is deliberately parked.
            # Measured: 343 of 990 evaluated awards in 24 h on `router.example`, 342 of them naming a model
            # resident on the very machine, which is what the hold is about. Screening it here makes the
            # two picks decline the same waiter for the same reason, which is what #497 ruled.
            if target._stand_owed(entry):
                continue
            eligible += 1
            if best is None or (entry.rank, entry.enqueue_time, entry.seq) < (
                    best.rank, best.enqueue_time, best.seq):
                best = entry
        if best is None:
            return None
        # `best` is counted too, and on the row of the request it describes the interesting number is
        # how much *else* was available: 0 means the shared backlog had exactly one candidate for this
        # machine, which is the case where the two queues can only agree.
        return SharedBacklogPick(
            entry=best,
            others=eligible - 1,
            # #397: asked once for the pick this row is about, and never as a filter — see
            # `SharedBacklogPick`. The mirror read is synchronous and does no I/O.
            startability=self.startability(server_id, best.model),
        )

    def fail_server(self, server_id: int, exc: BaseException) -> None:
        sched = self._by_server.get(server_id)
        if sched is not None:
            sched.fail_all(exc)

    def cut_server(self, server_id: int, exc: BaseException) -> tuple[int, int]:
        """#406: take a live machine out of service — a disable cuts, it does not drain.

        The maintainer ruled this on 2026-12-13, reversing #124: *"Only the request in flight. Queued
        requests do NOT continue going through to the server. The server is not to be used. We just don't
        want to cause an error on the currently processing request."* Two halves, in this order:

        1. `ServerScheduler.take_out_of_service` — the machine hands out nothing more, including the slot
           an in-flight request frees when it finishes. That was #124's drain: a disabled machine kept
           dispatching its parked waiters onto its own freed slots, so a switched-off engine stayed in use.
        2. `_release_parked` — the waiters it was holding stop waiting. The same rule the health path uses,
           for the same reason: after #497 a parked waiter is not bound to the machine it parked on, so a
           waiter with a live alternative is served by that machine's award rather than refused here, and
           only the waiter whose last allowed machine is this one gets the terminal `server_offline`
           instead of ten more minutes of patience for a machine that will not be used.

        Reversible, unlike `fail_server`: `return_to_service` puts it back. Neither half touches a request
        already running on the machine — no slot is taken away, no stream is cancelled, no refusal is
        written on its way out.
        """
        sched = self._by_server.get(server_id)
        if sched is not None:
            sched.take_out_of_service()
        return self._release_parked(server_id, exc, fleet_wide=True)

    def return_to_service(self, server_id: int) -> None:
        """An enable puts the machine back in rotation (#406).

        There is nothing to re-admit: a cut released its waiters, so the row becoming a routing candidate
        again is what brings traffic, not a re-run of a queue. A machine with no scheduler was never cut.
        """
        sched = self._by_server.get(server_id)
        if sched is not None:
            sched.return_to_service()

    def release_unreachable(self, server_id: int, exc: BaseException) -> tuple[int, int]:
        """#406: a machine that can no longer answer lets go of the waiters it can never serve.

        `fail_server` is the tunnel path's terminal answer, and the tunnel path is the only one the rest of
        the fleet reaches. A **direct** engine that stops answering — marked `degraded` by the health loop
        (§11), switched off, refusing its connection — leaves its parked waiters in the queue, each paying
        the whole `queue_wait_timeout_s` (600 s since #409) before `504 queue_timeout`, while machines that
        could have answered it sat idle. The router already knows a machine going away is a terminal answer
        for a waiter; it only acts on that knowledge when a tunnel socket tells it.

        #497's award is why this is not simply `fail_server` for the direct case too: a parked waiter is no
        longer bound to the machine it parked on, so most of these waiters *can* still be served — a freed
        slot on any machine in their `allowed` set can hand them out. What they cannot do is be served by
        the machine that is gone. So this fails exactly the population with no way out — an entry whose
        `allowed` set names no other live scheduler, which includes an entry that recorded no rule at all
        (#66: an unknown rule is not a promise that somewhere else can serve it) — and leaves every other
        waiter in the line, where #386's ruling says a waiter waits until an award or its own patience ends
        it. Ending a wait that could not have been served is not a change to who is served ahead of whom.

        `fail_parked` is deliberately not reused: it is all-or-nothing for one machine, and the whole point
        here is the distinction between "nowhere to go" and "somewhere else, still waiting".

        Returns `(failed, kept)`. The counts are not decoration — "the fix ran" and "there was nobody to
        rescue" are the same line in a log without them, and #406's live read needs to tell them apart.
        """
        return self._release_parked(server_id, exc)

    def _release_parked(self, server_id: int, exc: BaseException,
                        *, fleet_wide: bool = False) -> tuple[int, int]:
        """End the waits on `server_id` that have nowhere else to go; leave the rest in the line.

        The rule `release_unreachable` (the health path) and `cut_server` (the switch and the policy
        guards, #406) share, because both are "this machine will not serve you" and neither is "this
        machine never existed".

        `fleet_wide` is the second half of that sentence for a cut. #497 moved the queue off the machine,
        so a waiter can be parked on A while its allowed set promises B: when A goes away that waiter is
        A's to release and B's to serve, but when **B** goes away the waiter parked on A is nobody's — A's
        dispatch cannot grant it (it is not allowed on A any more, or A itself has since gone out of
        service), and no pass over B's own waiters ever sees it. Left alone it pays `queue_wait_timeout_s`
        for a fleet that has already told it nothing is coming, which is the waiting #406 ruled against.
        The health path keeps the narrow scan because a machine that stops answering is a fact about one
        engine, not a decision that a machine must not be used again.
        """
        def _elsewhere(entry: QueueEntry) -> bool:
            for other_id in entry.allowed:
                if other_id == server_id:
                    continue
                other = self._by_server.get(other_id)
                if other is not None and not other.not_serving:  # #406: out of service is nowhere to go
                    return True
            return False

        candidates = (self.wait_queue.waiting(None) if fleet_wide
                      else self.wait_queue.waiting(server_id))
        failed = kept = 0
        for entry in candidates:
            if entry.server_id != server_id and server_id not in entry.allowed:
                continue  # a fleet scan still only touches waiters this machine was part of
            if _elsewhere(entry):
                kept += 1
                continue
            # The same three steps `fail_parked` makes for each entry it takes.
            entry.cancelled = True
            if not entry.future.done():
                entry.future.set_exception(exc)
            self.wait_queue.discard(entry)
            parked_on = self._by_server.get(entry.server_id)
            if parked_on is not None:
                # `queued` counts the waiters the machine it parked on admitted (#497's `_unpark`), and
                # this one is leaving without an award, so the depth it occupied has to go with it. Left
                # behind, it would keep `queue_full()` and #362's `Retry-After` turning callers away from
                # a line nothing is waiting in.
                parked_on.queued = max(0, parked_on.queued - 1)
            failed += 1
        return failed, kept

    def drop(self, server_id: int) -> None:
        sched = self._by_server.pop(server_id, None)
        if sched is not None:
            # #400: a pending quiet re-dispatch belongs to a scheduler nothing routes to any more. Its
            # waiters live in the fleet's one queue, so a timer that outlived the drop would fill a slot
            # on a machine that no longer exists and resolve their futures with it.
            sched.cancel_wake()
        # #397: a deleted server's mirrored residency is a fact about a machine that no longer exists,
        # and a startability read for it must answer `unknown` rather than serve the old claim.
        self.load_states.invalidate(server_id)

    def clear(self) -> None:
        for sched in self._by_server.values():
            sched.cancel_wake()  # #400: same reason as `drop`, for a test or shutdown that drops all
        self._by_server.clear()
        self.load_states.reset()
        # One queue for the fleet, so one clear has to empty it: a waiter left here between tests would
        # be selected by the next case's dispatcher and granted a slot it was never admitted against.
        self.wait_queue.clear()


scheduler_registry = SchedulerRegistry()


def queue_full_hint(sched: ServerScheduler, depth_ahead: int | None = None) -> tuple[int, bool]:
    """The estimate and its provenance: seconds until a slot may open here, and whether anything was measured to get them.

    `queue_full_retry_after` answers the caller's question, where only the number is wanted. #475's
    shadow needs the second half, because its verdict compares this projection against a rebuild price
    and a projection that is the floor is not the same kind of figure as one that came from this machine's
    own queue depth and its measured mean served time. The two are returned together rather than
    recomputed by the caller (#227's rule: one place decides what a number means), and the acting path is
    unchanged — `queue_full_retry_after` is this function's first element.
    """
    depth = sched.queued if depth_ahead is None else depth_ahead
    runtime = metrics_registry.peek(sched.server_id)
    mean_ms = runtime.ewma_latency_ms if runtime is not None else None
    if depth <= 0 or mean_ms is None or mean_ms <= 0:
        return 1, False
    ceiling = max(1, int(get_settings().queue_wait_timeout_s))
    return max(1, min(math.ceil(depth * mean_ms / 1000.0), ceiling)), True


def queue_full_retry_after(sched: ServerScheduler, depth_ahead: int | None = None) -> int:
    """#362: seconds until a slot may open on this server, from what the router can already read.

    `queue_full` used to answer a hardcoded `Retry-After: 1`. That is honest for a busy slot with
    nothing queued ahead of the caller — the case the constant was written for — and it is a lie in
    the only situation that raises this refusal, a queue at its cap: a client that obeys the hint
    (#182) re-issues into the *back* of that queue, so the wait it was told is not the wait ahead of
    it. The 2026-11-05 queue soak deferred 6 152 requests on a 1-second hint and served 4 of them,
    every deferral writing another null-server refusal row (#133) that carried no new information.

    Two counters the router already holds make the number: the waiters ahead of this caller, and the
    recent mean time a served request held a slot here. The mean is the server's EWMA of served
    latency rather than the requested model's expected time, because what gates this caller is the
    drain of the work already on the machine. Ceiling is `queue_wait_timeout_s`: a hint longer than
    the router's own queue patience is an instruction to give up rather than a wait.

    `depth_ahead` is the depth **that refused this caller**, and SPEC-R1 (#393 comment 14939) is why
    the function has to be told it rather than reading it off the machine. While a server's own
    `queue_per_server_factor × max_concurrent` was one of the bounds, the waiters in front of a
    refused caller were exactly `sched.queued` — the refusal was that queue saying no. After the
    retirement the bounds that say no are the fleet's line and one credential's share of it, so a
    caller refused on a machine whose own queue happens to be empty is still behind everybody else:
    reading one box's depth there answered `Retry-After: 1` while the fleet's 255 waited ahead, which
    is the precise dishonesty #362 was written to end. Callers pass `global_queued()` for the fleet
    bound, which is the only bound that publishes a hint now: #642 rules that the per-key refusal
    answers with none, because a caller refused by its own share is not behind a drain at all — this
    function's own arithmetic is about a line that is not the one blocking it. The per-key depth is
    still read, and still belongs on the row, as `RequestLog.queue_bound` (#642).
    Left as `None`, the depth stays this machine's own, which is what a caller asking about *this box*
    wants.

    A server that has served nothing yet has nothing to say, so the answer stays 1 — the floor, and
    never less than what this refusal answered before (#66: an unmeasured value is not guessed).
    """
    return queue_full_hint(sched, depth_ahead)[0]


def fleet_drain_retry_after(hints: Collection[tuple[int, bool]]) -> int | None:
    """#548: the wait a fleet-wide `queue_full` publishes is the soonest **measured** candidate drain.

    The terminal refusal of the candidate walk (#314's "every server that could take this request has a
    full queue") used to answer the `min` over every full candidate's hint. Since the depth is shared
    (SPEC-R1: every candidate is asked with `global_queued()`), only each machine's mean served time
    differs per candidate — which leaves exactly three ways a `1` enters the list, and #548 separates
    them: a genuinely short drain (honest, and it stays), a depth that drained between the bound firing
    and the read (a transient, unchanged either way), and **a machine the router has never measured**
    voting with the floor. Only the third is excluded here.

    That is #66's rule applied to the aggregation rather than to a single machine: an absent sample is
    left out of the `min`, not estimated into it. Left in, it was #362's defect arriving through the
    floor instead of through a bad estimate — on a mixed fleet (one engine that has been serving, one
    that just joined or just failed to warm) the caller was told 1 second because a box with no idea
    what a request costs here had a smaller number than a box that does, and #182/#338's discipline is
    that clients obey hints: they re-issue into the back of the line the measured box was describing.

    The floor is still the answer when **no** candidate was measured — an all-unsampled fleet is #66's
    case, not #548's, and inventing a drain there is the original defect. And `None` stays the answer
    when no candidate contributed a hint at all, which is #642's rule for a caller refused by its own
    share of the line: a refusal whose remedy is not a wait publishes no wait.

    `hints` is what the walk gathered, `(hint, measured)` pairs from `queue_full_hint`; returning the
    header's number here rather than at the raise site is #227's rule that one place decides what a
    number means. It is a `Collection` rather than an `Iterable` because this body reads it twice — once
    for the measured hints, once for whether the walk contributed anything at all — and a generator
    passes that second test while holding nothing, which would turn #642's "publish no wait" case into a
    published floor of 1 (#891). The candidate walk builds a list, so the stronger annotation asks
    nothing of it.
    """
    measured = [hint for hint, was_measured in hints if was_measured]
    if measured:
        return min(measured)
    return 1 if hints else None


def key_waiting_bound(waiting_bound: int | None) -> int:
    """The bound that applies to one caller's line (#342). 0 means the caller is not bounded.

    Two numbers decide it, in that order: the exception named on the key row, and the router-wide
    `queue_per_key_depth`. A key row that says nothing inherits; a key row that says `0` is the named
    lift — unbounded, whatever the router-wide number is. A keyless caller (#208) never reaches here with
    a key row at all, so it is unbounded: #342 left keyless callers out of the bound rather than deciding
    them, and bounding them by address would be a guess about a shared NAT.
    """
    if waiting_bound is not None:
        return waiting_bound
    return get_settings().queue_per_key_depth


@dataclass(frozen=True)
class QueueDisplacement:
    """#513 (SPEC-F4): the two directions of one queue-rank displacement, for the row that describes it.

    Both directions ride one object because both are facts about the same wait, and a reader of a
    request-log row wants them beside each other: a caller that was pushed back twice by upper-tier
    traffic is the livelock the ruling asks to be *visible*, and the number that says it was pushed is
    only readable next to the number that says somebody pushed.

    `displacements` is how many waiters this request's admission sent to the tail when it entered past a
    full fleet bound; `times_displaced` is how many times this request itself was sent there by a
    better-ranked arrival; `pushed_by_rank` is the rank of the arrival that last pushed it. None rather
    than zeros wherever the request never reached the queue — a non-blocking grab has no line to join
    and nobody to push or be pushed by (#66).
    """

    displacements: int = 0
    times_displaced: int = 0
    pushed_by_rank: int | None = None


class QueueRefusal(OpenAIAPIError):
    """A queue refusal that carries #315's shadow verdict for the waiter it ended.

    `queue_timeout` is the refusal #315's shadow is measured against: SPEC-Q3 rules it terminal, and #393's
    one fleet line is what makes that the right shape rather than a leftover from the per-machine heaps — the
    waiter has contested every machine it may run on, so the 504 is a fleet verdict and the caller has already
    paid the wait. The shadow does not argue against that: it records, at each freed slot, what one fleet-wide
    queue would have dispatched instead, and this refusal is where a waiter's own verdict has to ride so the
    row that records the refusal can carry it — a machine allowed to serve this waiter had a free slot while
    it waited. That is also why the class exists: the verdict has no second channel, so it rides the error the
    walk already catches. Everything else about the refusal is unchanged, including the client-facing response
    (`to_response` renders the inherited status, message, type, code and headers).

    `displacement` (#513) is the same channel for the same reason: a waiter that was pushed back while
    waiting, or that took a place on the way in, ends its wait here just as often as it ends it in a
    slot, and the row that records the refusal is the only place that fact can be read afterwards.
    """

    def __init__(self, status: int, message: str, err_type: str,
                 code: str | None = None, param: str | None = None,
                 headers: dict[str, str] | None = None,
                 shadow: BacklogShadow | None = None,
                 displacement: QueueDisplacement | None = None) -> None:
        super().__init__(status, message, err_type, code, param, headers)
        self.shadow = shadow
        self.displacement = displacement


def _backlog_pick(entry: QueueEntry, now: float) -> BacklogPick:
    """A waiter in the plain facts `shared_backlog.decide` reads — counters only, nothing awaited."""
    return BacklogPick(seq=entry.seq, rank=entry.rank,
                       waited_s=max(0.0, now - entry.enqueue_time), model=entry.model)


class Slot:
    """A held slot that must be released exactly once (idempotent). Carries the model
    it was granted for so the scheduler can update its per-model accounting (#98).

    `shadow` is #315's verdict for the wait this slot ended, or None when nothing was weighed: the
    grab was non-blocking (nothing was held up), the shadow is off, or the waiter carried no allowed-
    server rule. It changes nothing about the slot — the caller records it and dispatches identically.

    `granted` (#497) is the scheduler that actually handed the slot out, which under SPEC-Q1 can be a
    different machine from the one the request was admitted against: the release must go back to whoever
    freed the capacity, or the granting machine's slot stays spent forever and its own waiters are never
    dispatched. Defaulting to the admitting scheduler keeps every non-blocking grab, and every caller that
    knows nothing of the award, behaving exactly as before.

    `displacement` (#513) is what this request's wait did to somebody else's place, and what somebody
    else's place cost it — None when the request never reached the queue, which is the case that has no
    line to join. Like `shadow` it changes nothing about the slot itself.

    `user_id` (#763) is the account the slot was granted to, carried so the release can give the slot
    back to the same per-account count it came from. Nothing about the request depends on it: the
    dashboard's "your requests in flight" tile is its only reader.
    """

    __slots__ = ("_model", "_released", "_sched", "_user", "displacement", "shadow")

    def __init__(self, sched: ServerScheduler, model: str = "",
                 shadow: BacklogShadow | None = None,
                 granted: ServerScheduler | None = None,
                 displacement: QueueDisplacement | None = None,
                 user_id: int | None = None) -> None:
        self._sched = granted if granted is not None else sched
        self._model = model
        self._user = user_id
        self._released = False
        self.shadow = shadow
        self.displacement = displacement

    @property
    def server_id(self) -> int:
        """The machine whose capacity this slot occupies (#497) — the one the request must be sent to."""
        return self._sched.server_id

    def release(self) -> None:
        if not self._released:
            self._released = True
            self._sched.release(self._model, self._user)


async def watch_client_disconnect(
    check: Callable[[], Awaitable[bool]], done: asyncio.Future[object]
) -> bool:
    """Poll a transport's disconnect signal until the client vanishes or `done` settles.

    ASGI delivers `http.disconnect` only to whoever reads the receive channel, so detection
    is a poll at `client_disconnect_poll_s` (re-read each cycle: runtime edits apply live).
    A check that itself raises counts as disconnected — transports raise once they are gone.

    Shared by the two phases a caller can vanish in: while queued (#169, `acquire_slot`)
    and while dispatched (#322, `proxy.router`), so one cadence and one definition of
    "gone" covers both. `done` is whatever the caller is waiting on — the slot future or
    the in-flight engine call — and finishing it ends the poll just as well.
    """
    while not done.done():
        try:
            if await check():
                return True
        except Exception:
            return True
        await asyncio.sleep(get_settings().client_disconnect_poll_s)
    return False


class StartableElsewhere(Exception):
    """#876: this machine could not begin the request, and a candidate the walk has not tried can.

    SPEC-Q2 ruled *"a request is queued only where no eligible candidate can begin it this instant"*, and
    since #314 the walk has honoured it by **reordering** the candidates before the first grab. #870's rig
    measured what that leaves: two arrivals scored in the same instant both see the same free slot, both
    rank the same machine first, and the second parks behind the first there while an idle machine never
    gets a scheduler at all — six rounds in forty-four, with the parked caller paying 903 ms for a slot the
    fleet did not need to spend. The order was true when it was built and false by the time it was walked,
    and nothing re-read it. Ruled 2026-12-19 (option A, comment 27090): *"if theres a free machine, a new
    request should hit it, unless theres some residency pinning"*, and *"unless theres some kind of
    compelling reason to hold it for a server, then it makes no sense to wait"* — so the rule is re-read at
    the instant it is acted on, and falling through is the default rather than the exception.

    This is why the signal is an exception rather than a return code. Joining the line is the thing being
    declined, and it happens at one point in `acquire_slot`: every caller that could not grab a slot would
    otherwise have to ask the same question before it enqueues, and one caller that forgot to would be a
    silent return to the stacking this removes. Raising means the decline is impossible to overlook.

    `server_id` names the machine that was stepped past, which is the fact the walk needs for its note and
    its log line. It says nothing about *why* another candidate was better: that is the caller's predicate,
    which is where the residency hold-back lives (`acquire_slot` keeps its queue, #624's rule in this
    module's docstring, and learns only that this machine is not where this request belongs).
    """

    def __init__(self, server_id: int) -> None:
        super().__init__(f"another candidate can begin this request; not queueing on server {server_id}")
        self.server_id = server_id


def _row_facts(sched: ServerScheduler, entry: QueueEntry) -> EnqueueFacts:
    """The scheduler's facts for this waiter's shared-mode row (#1176 stage 3).

    Two conversions happen here because the row must mean the same thing to another worker:

    * The ladder key is computed by the machine that owns the facts — #386's band from the rank, the
      owner flag from `user_id` against this server's `owner_id` — and stored as columns, so the
      award's one `ORDER BY` (#1219 follow-on B1) can rank this row against rows whose machines'
      Python is not looking at them.
    * The arrival is wall clock. The in-process `enqueue_time` is a per-process monotonic reading (a
      stand's arrival or `time.monotonic()`), and a tiebreak that means nothing across a process
      boundary is not a tiebreak: the offset between the two clocks is subtracted once, here, so the
      row carries the same instant the heap does, in a unit another worker can compare.

    `pushed_at` stays None: #513's displacement re-queues a victim in place, and rewriting the row's
    ordering columns when a heap entry's place changes is one of the cross-process residuals
    `SqliteQueueBackend`'s docstring disclaims until the guard lifts.
    """
    stand = entry.stand
    owed = stand is not None and not stand.open
    return EnqueueFacts(
        server_id=entry.server_id,
        model=entry.model,
        family=entry.family,
        rank=entry.rank,
        ladder_band=ladder_band(entry.rank),
        owner_flag=sched._owner_flag(entry.user_id),
        enqueue_time=time.time() - (time.monotonic() - entry.enqueue_time),
        seq=entry.seq,
        allowed=entry.allowed,
        user_id=entry.user_id,
        key_id=entry.key_id,
        conv_id=entry.conv_id,
        # #473's hold excludes the row from the machine it binds and no other (#497), so the award's
        # SQL compares the same figure the heap's `_stand_owed` would — and a stand already open at
        # enqueue excludes nothing, exactly as it excludes nothing in the heap.
        stand_until=(time.time() + (stand.until - time.monotonic()) if owed else None),
        stand_server_id=stand.server_id if owed else None,
    )


async def _watch_row(backend: QueueBackend, row_id: int, entry: QueueEntry) -> None:
    """#1176 stage 3: the shared mode's ~50 ms look at one waiter's row, while it waits.

    This is the award path #1219's option 1 gave shared mode instead of rewriting the four sync
    doors: whoever frees a slot runs one atomic `UPDATE` over the waiting rows (the freeing
    machine's release pass), and the awarded waiter's own worker sees the flip here and performs
    the grant in this process — the same mechanics `_dispatch_next` runs for a local grant, in the
    same order: occupy on the machine that freed the slot, name it as the granter, wake a #572
    stand the award moved off, uncount the machine that parked the waiter, resolve the future. The
    row's retirement is the waiter's own `finally`, state-guarded so it cannot fight this pass.

    The loop ends three ways: the row is gone (dropped, finished, or reclaimed with its worker);
    the grant is mirrored and `finish_award` removes the row this waiter now holds; or the wait
    ends under the look — a local grant, a refusal, a cancellation — in which case the row is left
    for that `finally` to retire, and occupying now would double-count. A grant naming a machine
    whose scheduler is gone from this process is not mirrored: the award is lost, the waiter's own
    patience ends the wait, and the granted row dies with it in the retirement.
    """
    while not entry.future.done():
        await asyncio.sleep(backend.poll_s)
        row = await backend.poll_award(row_id)
        if row is None or row.state != "granted":
            continue
        if entry.future.done():
            # The wait ended under this look; the row is the `finally`'s to retire.
            return
        granter = scheduler_registry.peek(row.granted_by)
        if granter is None:
            return
        granter._occupy(row.model, row.family, row.user_id)
        entry.granted_by = row.granted_by
        stand = entry.stand
        if (stand is not None and not stand.open
                and stand.server_id != row.granted_by):
            # #572 (SPEC-H4): the award moved this waiter off the machine its hold binds, and a
            # hold belongs to the box that dispatches — name the instant it may leave and wake
            # its hold-await, exactly as `_dispatch_next` does for a local grant.
            stand.granted_elsewhere_at = time.monotonic()
            if stand.wake is not None:
                stand.wake.set()
        granter._unpark(entry)
        if not entry.future.done():
            entry.future.set_result(True)
        await backend.finish_award(row_id)
        return


async def _retire_row(backend: QueueBackend, row_id: int) -> None:
    """Take this waiter's row out of the fleet's queue, whichever state it is in.

    Both verbs are state-guarded — `drop_if_waiting` removes a row still `waiting`, `finish_award`
    a row already `granted` — so calling them in this order retires the row exactly once no matter
    what a concurrent award pass did a moment earlier. Detached from the wait's `finally` on
    purpose: the wait is over, and its cleanup must not run inside a cancellation.
    """
    await backend.drop_if_waiting(row_id)
    await backend.finish_award(row_id)


async def acquire_slot(
    server: Server, user_id: int | None, rank: int, model: str = "", family: str = "",
    disconnect_check: Callable[[], Awaitable[bool]] | None = None,
    allowed: frozenset[int] = frozenset(),
    stand: ResidencyStand | None = None,
    hold_wait: Callable[[], Awaitable[None]] | None = None,
    key_id: int | None = None,
    waiting_bound: int | None = None,
    conv_id: str | None = None,
    patience: RequestPatience | None = None,
    must_queue: bool = False,
    startable_elsewhere: Callable[[], bool] | None = None,
) -> Slot:
    """Acquire a slot on `server`, queueing (priority-ordered) if it is saturated.

    `user_id` is the caller's account, which puts it on the rung above a stranger's of the same tier on
    a server it owns (§9, SPEC-P1). `None` is #208's keyless caller: no account, so no rung of its own,
    and its `rank` is the keyless tier below every credentialed request anyway.
    `model` is the engine model id the request targets; on a `single_model_mode` server
    a different-model request queues until the model being served drains (#98).
    `family` is that model's family ("chat"/"embed"/...; "" = unclassified): drained
    single-model servers prefer same-family waiters, bounded by
    `family_affinity_max_wait_s` (#154).
    `disconnect_check` (#169), when given, is awaited on a poll while the request is
    *queued*: a vanished client cancels its queue entry at once (499 `client_cancelled`)
    instead of occupying queue capacity and warm-up effort for a response nobody awaits.
    A slot granted before the poll fires outranks it here — the dispatch itself is watched
    by the caller instead, since #322 extended cancel-on-disconnect past the queue. The
    check is transport code, so the caller injects it.
    `allowed` (#315, deciding since #497) is the set of machines this request may be served on — the
    candidate list §4 eligibility built, recorded on the waiter. The shared-backlog shadow used it only to
    say what a single queue *would* have dispatched to this machine; now `_may_award` reads the same set as
    the award rule, so a slot freed on any machine in it can hand out this waiter and the walk re-homes the
    request there. Empty means the caller recorded no rule: the shadow asks nothing about this waiter
    (#66), and the award keeps the machine-local binding rather than inventing eligibility. The request
    still *queues* on the machine it asked — that is where its depth is counted — but it no longer waits
    only there.

    `stand` and `hold_wait` (#473 item 1, SPEC-F2) are how a caller pays a residency hold **while standing
    in the queue** instead of before joining it: `stand` is its place, taken at the instant it arrived, and
    `hold_wait` is the caller's own await of the hold, run here after the entry is parked. A standing caller
    never takes the non-blocking grab — a slot it could not use yet would be a slot paid for the hold, which
    is the defect #439 moved the hold in front of the queue to avoid — and `_stand_head` is what keeps that
    place worth having while it is owed. `hold_wait` is injected rather than known here for the same reason
    `disconnect_check` is: the residency planner is routing's other module's business, and this function's
    job is the queue. A stand ends early when this machine's dispatch grants the waiter a slot its stand is
    not about (#572): the grant names the instant the caller may leave and wakes its hold-await, so a request
    the fleet award moved stops paying for a pair it will not serve instead of finishing the wait first.

    `key_id` and `waiting_bound` (#342) are the caller's credential and the exception named on its row.
    Together they decide how much of the shared line this one caller may occupy: `key_waiting_bound()`
    resolves them to a number, and a caller who would join the queue **past** that number is refused at the
    door rather than allowed to hold the router's patience on behalf of nobody. The bound is on waiting, so
    it is asked only on the path that has to wait — a request that walks up to a free slot is never refused
    for being fast, which is the difference between this and the general rate limiting #324 refused.
    `key_id=None` (a keyless caller, #208) is not bounded.

    At the fleet bound, #513 (SPEC-F4, ruled 2026-11-29) puts rank into the admission decision: a caller
    that strictly outranks the lowest-ranked waiter in this machine's line takes that waiter's place and
    the waiter goes back to the tail, still waiting, still bounded by the patience it has already paid
    towards. Nothing in flight is touched, and #342's per-key bound is never displaced. The resulting
    facts — places this admission took, times this waiter was pushed back, and the rank that pushed it —
    come back on the `Slot` or on the `QueueRefusal`, and None on both when nothing happened.

    `conv_id` (#446) is the conversation this request belongs to, and nothing in this function uses it. It
    is recorded on the waiter so `ServerScheduler.pair_waiters` can answer "who else is standing for this
    machine and model?" — the fact the residency ruling of 2026-11-29 needs and which the queue could not
    previously give, because a waiter had no subject. None is a body with no conversation identity, which
    counts as somebody else there; see the reason written beside that method.

    `patience` (#616 option A, ruling 23139) is this caller's one ceiling over its whole life in the
    router — its wait here and every engine attempt it is later given — as the instant it ends. None is a
    caller with nobody waiting on it: a router-authored pre-warm (#334) or a probe, which owe no promise
    about a wait. Where it is set, three things follow. An arrival whose patience is **already spent** is
    refused before it joins the line, and specifically before #513's displacement can hand it a place: a
    caller about to leave must not take a standing waiter's seat to nothing. The queue's own window is then
    shortened to what remains, `min(queue_wait_timeout_s, patience.left_s())` — never lengthened, so a
    patience looser than the queue's limit changes nothing and the caller still gets `queue_timeout` with
    #805's drain estimate. And when it is *this* ceiling that stops the wait, the answer is
    `504 request_timeout`, not `queue_timeout`: the queue had more time and the caller did not, which is
    the distinction the ruling asks a refusal to make rather than blur. #473's residency hold counts
    towards this ceiling — the caller is waiting, and that is what the ceiling bounds — while the queue's
    own limit still starts when the hold ends, unchanged (#473 item 1).

    `must_queue` (#624 step 2, Option A, ruled 2026-12-13) is this arrival's own admission that it is not
    entitled to a free slot right now: its residency claim on this machine has just expired, so it joins
    the line and the ladder decides. It removes the non-blocking grab and nothing else — the depth bounds,
    #513's displacement, the queue's window and every capability gate apply exactly as they do to an arrival
    that found the machine saturated, which is what "competes like any other" means. The caller could take
    the grab mechanically, and that is the defect: `try_acquire` compares ranks, not arrivals, so on the same
    rung the conversation that ended its run walks back onto the pair ahead of the one that has been standing
    for it — the mechanism #624 measured as 98 "nothing owed" answers in a row. The acting path is what
    notices, from the residency gate's answer, and hands the fact in rather than reaching into this module:
    `routing/scheduler.py` keeps its queue, and learns only that this one caller may not skip it.

    `startable_elsewhere` (#876, SPEC-Q2 read strictly) is the caller's answer to a question asked **after
    the grab failed and before this machine's line is joined**: could a candidate this walk has not tried
    begin this request this instant? When it answers yes, this function raises `StartableElsewhere` instead
    of enqueueing, and the walk moves to that candidate. It is injected, like `disconnect_check`, because
    "can begin this request now" is one rule with one definition — `proxy.router._can_start_now`, the same
    read §5's ordering was built from — while the candidate list, its route-gap memory and the residency
    hold-back are the walk's business rather than the queue's. `None` is a caller that asks nothing of the
    fleet: a realtime session, which reserved its slot before the conversation began, and a pre-warm, which
    is not competing for a turn. Nothing is declined for a caller that did not ask, and a caller with a
    `stand` is never declined either: a residency hold owed **here** is #473's place in *this* line, and
    walking away from it would spend the pair the hold was imposed to protect.

    Raises OpenAI-format 503 (queue full), 504 (queue timeout), or 499 (client
    disconnected while queued) per §6.2. A refusal that ended a wait carries #315's verdict as a
    `QueueRefusal`, so the caller's refusal row can say what a shared backlog would have done with it.
    A wait ended by the caller's own ceiling instead raises `504 request_timeout` (#616), and travels on
    the same `QueueRefusal` channel as every other refusal that ended a wait: #315's verdict and #513's
    displacement facts are facts about this caller's wait, not about the clock that stopped it.
    The two depth refusals are `QueueDepthRefusal` (#642), naming the bound that spoke: the fleet's line
    publishes #362's drain estimate, and #342's per-credential share publishes none, because a caller
    refused by its own bound is not waiting on anything this estimate measures.
    """
    settings = get_settings()
    sched = scheduler_registry.get(server)
    if stand is None and not must_queue:
        # #1176 stage 3 (#1219 option 1): in shared mode the grab is preceded by the fleet's awaited
        # atomic reserve — one transaction that sums this machine's `slotreserve` rows across every
        # worker and takes a unit only while the total is under the cap, so two workers cannot between
        # them take the machine's last slot. The local grab itself is unchanged and stays the
        # per-worker headroom truth (#1219's division: rows decide the fleet cap, in-process counters
        # decide local headroom); with the in-process backend `shared` is False and this is the old
        # three-word condition, which is the stage's acceptance bar. A queued waiter holds no fleet
        # unit, so a reserve this grab does not spend goes straight back before the line is joined.
        backend = get_queue_backend()
        shared = backend is not None and backend.shared
        if not shared or await backend.reserve(server.id, server.max_concurrent):
            if sched.try_acquire(model, family, rank=rank, user_id=user_id):
                return Slot(sched, model, user_id=user_id)
            if shared:
                await backend.release_reserve(server.id)

    # #876 (SPEC-Q2, ruled 2026-12-19): this machine cannot begin the request, and the walk says another
    # candidate it has not tried can. Step past rather than join the line.
    #
    # The position is the whole change. §5's ordering asked this question once, before the first grab, and
    # #870 measured the gap that leaves: two arrivals scored in the same instant both saw the same free
    # slot on the same machine, so one of them queued there for 903 ms while another machine sat with a
    # scheduler it never got. Asking again here, after the failed grab, is what makes the ruled sentence
    # true at the instant it is acted on rather than at the instant the list was ranked — and it is atomic
    # in a way re-ranking could not be, because `try_acquire` above and `_occupy` inside it run with no
    # await between the read and the take: whichever of the two arrivals loses the race is the one that
    # finds the slot gone here, which is exactly the arrival the ruling is about.
    #
    # Asked before the depth bounds, not after them. #342's share and the fleet's line both answer a
    # question about *waiting*, and a request that is about to start somewhere is not waiting; the fleet
    # bound is a fleet-wide counter, so the candidate it walks on to answers the same question and refuses
    # the same way if the line really is the problem. `stand is None` is the hold-back this module owns
    # (#473), and the residency one belongs to the caller's predicate — which is the only reason this is a
    # callback rather than a read of `allowed` here: `_can_start_now` needs each candidate's `ServerModel`
    # row, and a queue that reached into model rows would be a second place deciding what "startable"
    # means (#227 rule 4).
    if startable_elsewhere is not None and stand is None and startable_elsewhere():
        raise StartableElsewhere(sched.server_id)

    # Busy → enqueue, subject to the depth bounds: #342's bound on this caller's own line, then the
    # machine's share and the fleet's (#386 ruling 6 says the fleet depth is the refusal that should be
    # rare; the per-key one is what stops one credential making it common).
    bound = key_waiting_bound(waiting_bound)
    if bound > 0 and scheduler_registry.key_waiting(key_id) >= bound:
        # #642: this refusal carries **no `Retry-After`**, and the reason is the ruling's own. The hint
        # this site used to publish was #362's drain estimate, and a drain is a fact about the fleet's
        # line. A caller refused here is not behind that line — it is behind *its own* share of it, at
        # `queue_per_key_depth`, and no amount of waiting by this arrival frees a share it is not
        # entitled to. Sending a number anyway points the #338 discipline ("sleep the hint you were
        # given") at a clock that is not the one blocking this caller, which is how a refused client
        # learns to ignore hints in general. The absence is the honest answer: this refusal is about the
        # caller's share, and the remedy is that key's `waiting_bound` exception, not a wait.
        #
        # The message says whose line is full, because the code cannot: #393 comment 13464 ruled the
        # refusal class down to the one `queue_full` answer a client already knows, so the bound is
        # recorded on the row instead (`RequestLog.queue_bound`), and the fleet bound below is the only
        # path that still publishes a drain estimate.
        raise QueueDepthRefusal(
            503, "Too many requests waiting for this key; retry once some of them finish",
            "rate_limit_error", code=QUEUE_FULL_CLASS, bound=QUEUE_BOUND_PER_KEY,
        )
    # #616 option A: a caller with no patience left does not join the line. Placed **before** the fleet
    # bound below for the reason #513 makes concrete: at that bound a strictly higher-ranked arrival takes
    # the place of the weakest waiter in this machine's line, and an arrival that is refused the instant
    # after it would take that seat and vacate it — the waiter it displaced paid a push for nobody. Placed
    # **after** #342's per-key bound so the more specific refusal is still what a caller over its own
    # share hears: "you already hold this many waiters" is the answer whether or not your patience has
    # also run out, and it is the one with a remedy somebody can apply.
    if patience is not None and patience.spent():
        raise patience.refusal()
    # SPEC-R1 (#393 comment 14939): the fleet bound is the only depth bound left. The per-machine
    # cap it used to share this line with is retired — see the note beside `headroom()`.
    #
    # SPEC-F4's ruled half (#513, maintainer 2026-11-29): at this bound, **rank now answers before the
    # refusal does**. A strictly higher-ranked arrival takes the place of the lowest-ranked waiter in
    # this machine's line, who goes back to the tail and keeps waiting. Before this the bound had no rank
    # in it at all: the ladder decided only who was *awarded* next, so a rank-1 arrival was refused while
    # 255 waiters that could all be `Owner Low` kept their places — the direction SPEC-F4 calls
    # contradicted. What is deliberately not here: no in-flight work is touched (the no-preemption rule
    # above this function is untouched, and displacement happens in the queue alone), and the per-key
    # bound above is never displaced — it bounds how much of the line one credential holds, so pushing
    # another credential's waiter out to keep your own eleventh waiter in would make the fleet's depth
    # serve one caller. `queue_displacement_enabled` off restores the flat refusal exactly.
    places_taken = 0
    if scheduler_registry.global_queued() >= settings.queue_global_depth:
        victim = sched._displace_for(rank, user_id) if settings.queue_displacement_enabled else None
        if victim is None:
            raise QueueDepthRefusal(
                # #535 ¶2: the sentence names **the router's** queue, because that is the line that is
                # full. #393 retired the per-machine cap, so the bound firing here is `queue_global_depth`
                # and a caller reading "server queue" is told to care about a machine it cannot see and
                # did not choose — the same misreading ¶1 rejects for the verdict itself. The per-key
                # refusal above already names its own owner ("this key") for the same reason: one code
                # covers both bounds (#393 comment 13464), so the sentence is where the two are told apart.
                503, "The router's queue is full; try again shortly",
                "rate_limit_error", code=QUEUE_FULL_CLASS, bound=QUEUE_BOUND_FLEET,
                # #362: the hint is the drain ahead of this caller, not a constant. A queue at its cap is
                # precisely the situation where 1 second cannot be true — and since SPEC-R1 the cap that
                # was reached may be the fleet's rather than this box's, so the depth counted here is the
                # fleet's line, not this machine's share of it. This is the one bound the hint is honest
                # about (#642): the work ahead of this caller really does drain at a measurable rate,
                # which is what the per-key refusal above cannot say about its own bound.
                headers={"retry-after": str(queue_full_retry_after(
                    sched, depth_ahead=scheduler_registry.global_queued()))},
            )
        sched.displace(victim, by_rank=rank)
        places_taken = 1

    loop = asyncio.get_running_loop()
    entry = QueueEntry(
        # A standing caller's place is its **arrival**, not the instant its hold ended: `enqueue_time` is the
        # ladder's tiebreak inside a rung, and #473 item 1 is exactly the finding that a held caller re-entered
        # by the clock. `stand.until` carries the hold's own figure; the arrival carries the rank's.
        rank=rank, enqueue_time=(stand.arrived_at if stand is not None else time.monotonic()),
        seq=next(_seq),
        future=loop.create_future(), user_id=user_id, model=model, family=family,
        allowed=allowed, stand=stand, key_id=key_id, conv_id=conv_id,
    )
    entry.displaced = places_taken
    sched.enqueue(entry)
    # #1176 stage 3: the shared mode's half of the queue — this waiter's row, so a slot freed on
    # another worker's machine can award it (#1219 option 1: the rows carry the ordering mechanics
    # as columns and the award is one `ORDER BY` + `UPDATE`; the in-process heap above stays the
    # authority for this machine's own line). An entry the enqueue itself granted is not waiting and
    # gets no row. The watcher is the shared mode's ~50 ms look at the row; the wait's retirement of
    # it is in the `finally` below, state-guarded so it cannot fight a concurrent award.
    backend = get_queue_backend()
    row_id = 0
    if backend is not None and backend.shared and not entry.future.done():
        row_id = await backend.enqueue_entry(_row_facts(sched, entry))
    watcher: asyncio.Task[None] | None = None
    if row_id:
        watcher = asyncio.create_task(_watch_row(backend, row_id, entry))
    poller: asyncio.Task[bool] | None = None

    def facts() -> QueueDisplacement | None:
        """#513: both directions of this waiter's place in the line, or None when neither happened.

        Built once and attached to whatever ends the wait — the slot or the refusal — because both
        directions are facts about this same wait, and the row that records either is the only place a
        reader will look. None means the question was never asked of this waiter: it did not enter past
        a full bound, and nobody outranked it into taking its place back. That is the common case, and
        #66's discipline says an unasked question is not a zero — it is the third answer, which is why
        the two ledger columns are NULL rather than counting every ordinary queue wait.
        """
        if entry.displaced == 0 and entry.displaced_times == 0:
            return None
        return QueueDisplacement(displacements=entry.displaced,
                                 times_displaced=entry.displaced_times,
                                 pushed_by_rank=entry.pushed_by_rank)

    def refused(exc: OpenAIAPIError) -> OpenAIAPIError:
        """#315: hand the refusal this waiter ended the verdict that was recorded about it.

        Only the refusals that **waited** reach here, which is the set that can carry a verdict: a
        waiter holding `shadow` was either passed over for a slot it was entitled to (`idle_fill`) or
        reached a dispatch whose shared backlog preferred another waiter. A waiter with nothing
        recorded gets the error unchanged, so a row written by a deployment with the shadow off, or a
        waiter that recorded no allowed-server rule, stays NULL rather than gaining a verdict nobody
        weighed (#66). Since #513 the displacement facts ride the same channel and the same rule: they
        are carried when something happened, and a waiter that neither took nor lost a place gets the
        plain error exactly as it did before.
        """
        displacement = facts()
        if entry.shadow is None and displacement is None:
            return exc
        return QueueRefusal(exc.status, exc.message, exc.err_type, exc.code, exc.param,
                            exc.headers, shadow=entry.shadow, displacement=displacement)

    def timeout_hint() -> dict[str, str] | None:
        """#805: the wait that ran out names when the line it waited in may have drained.

        A caller refused by the queue's own ceiling used to be sent away with no number at all, so the
        only thing it could do with the wait it had just paid was what #730 measured on the live ledger:
        retry five seconds later and pay exactly the same wait again, six times over. This is the same
        figure #362 publishes at a fleet-depth `queue_full` — the waiters still ahead of this one times
        this machine's measured mean served time, clamped to `[1, queue_wait_timeout_s]` — read here
        after `cancel_waiter`, so the depth is the line this caller would rejoin **at the back of** if it
        retried now. Which is the honest clock: a retry pays fresh (SPEC-Q1's single order, the ruling
        that closed #805), so the wait ahead of it is the whole line, not what was left of its own place.

        Published only when something was measured to project from. A machine with no served request yet,
        or a line this caller was the last of, answers with #362's one-second floor, and `Retry-After: 1`
        at the end of a `queue_wait_timeout_s` wait is an invitation to do the storm #338 counted. #642's
        rule for a hint that is not the clock blocking you — say nothing rather than invent a number —
        covers a hint that has nothing behind it: absence is the third answer (#66).

        The machine whose mean is used is the one this wait ended on, which is the machine
        `admission_note` names on the row; #497's fleet award can have been serving this line from
        elsewhere, but aggregating the candidates' estimates into one number is #548's open question, not
        this refusal's to answer.
        """
        hint, measured = queue_full_hint(sched, depth_ahead=scheduler_registry.global_queued())
        return {"retry-after": str(hint)} if measured else None

    try:
        if hold_wait is not None:
            # #473 item 1: the caller pays its residency hold here, with its place in the line already taken.
            # Everything below — the disconnect poller, #386's queue timeout, the grant — starts when the hold
            # ends, so the wait the caller pays for the pair and the wait it pays for a slot stay the two
            # separate windows §11 counts them as, and a hold never spends the queue's own ceiling.
            await hold_wait()
        # #616 option A: the window this wait may take, and which clock will have spoken if it ends.
        # Clamped **after** the hold above, which is what keeps #473 item 1 standing: a caller pays its
        # residency hold from the ceiling over its whole life — it is waiting, and that is what the
        # ceiling bounds — but the queue's own patience still starts when the hold ends rather than being
        # spent on the hold. `queue_ends_at` is recorded before the clamp precisely so the two clocks can
        # be told apart afterwards: whichever of them is earlier is the one that ended this wait.
        window = settings.queue_wait_timeout_s
        queue_ends_at = time.monotonic() + window
        if patience is not None:
            window = patience.window_s(window)

        def ran_out() -> OpenAIAPIError:
            """The refusal for a wait that ended at its limit, naming the limit that ended it (#616).

            The caller's ceiling, when that is what expires first — including the tie, because a caller
            whose patience runs out on the same tick as the queue's limit has still been told the truth by
            `request_timeout`, and would have been told a half-truth by a `queue_timeout` whose remedy is
            a shorter line. The queue's limit otherwise, with #805's projection of the line still in front
            of a retry. The two refusals differ in that header too, and that difference is the ruling: a
            caller cut short by its own patience is not waiting behind a drain it can outlast, so it is
            sent with no number at all (#642's rule for a hint that is not the clock holding you).
            """
            if patience is not None and patience.deadline <= queue_ends_at:
                return patience.refusal()
            return OpenAIAPIError(
                504, "Timed out waiting for a free slot", "server_error", code="queue_timeout",
                # #805: the wait that ran out is the one refusal in this fleet that tells the caller
                # nothing it can act on unless it says how long the line is. A 499 says nothing for the
                # opposite reason: nobody is left to receive it.
                headers=timeout_hint(),
            )

        if patience is not None and patience.left_s() <= 0:
            # Nothing left of this caller's patience, so it is not made to wait to be told: leave the
            # line now. The test is the caller's own clock, not the window: a fleet that sets
            # `queue_wait_timeout_s = 0` keeps its old behaviour exactly (a zero-length `wait_for`, which
            # still returns a future the dispatcher had already settled), because there the zero is the
            # queue's, not the caller's. It also keeps the waits below honest — `asyncio.wait` rejects a
            # negative timeout outright, and `wait_for` would report an overdrawn patience as a queue
            # timeout of zero length, which is the misattribution the ruling exists to prevent. The case
            # this reaches in practice is a residency hold that outlasted the ceiling: the caller joined
            # with patience to spare, spent it during the hold above, and is refused at its own clock.
            sched.cancel_waiter(entry)
            entry.future.cancel()
            raise refused(ran_out())
        try:
            if disconnect_check is None:
                await asyncio.wait_for(entry.future, timeout=window)
            else:
                poller = asyncio.ensure_future(
                    watch_client_disconnect(disconnect_check, entry.future)
                )
                done, _ = await asyncio.wait(
                    (entry.future, poller), timeout=window,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if poller in done and poller.result() and not entry.future.done():
                    # The client vanished while still queued: drop the waiter now — its queue
                    # depth frees for connected clients, and no slot/warm-up effort is spent
                    # on a response nobody awaits (#169). No engine attempt, no pin or
                    # last-used side effect: those follow a dispatch, never a cancellation.
                    sched.cancel_waiter(entry)
                    entry.future.cancel()
                    raise refused(OpenAIAPIError(
                        499, "Client disconnected while queued", "server_error",
                        code=CLIENT_CANCELLED,
                    ))
                if entry.future not in done:
                    sched.cancel_waiter(entry)
                    entry.future.cancel()
                    raise refused(ran_out())
                # Slot granted first — it outranks a simultaneous disconnect by the rule in
                # the docstring. .result() propagates fail_all's ConnectionError (or an
                # external cancellation) exactly as the plain wait_for path above does.
                entry.future.result()
        except TimeoutError as exc:
            sched.cancel_waiter(entry)
            entry.future.cancel()
            # The same refusal as the polled path above, from the same helper: both arms end one wait, and
            # a caller that happens to arrive with `cancel_queued_on_disconnect` off would otherwise get
            # #805's projection only when that switch is on. Which of the two clocks spoke is decided in
            # `ran_out`, once, rather than by two copies of the comparison drifting.
            raise refused(ran_out()) from exc
        except asyncio.CancelledError:
            sched.cancel_waiter(entry)
            raise
        except ConnectionError as exc:
            raise refused(OpenAIAPIError(
                503, "Server became unavailable while queued", "server_error",
                code="server_offline",
            )) from exc
        return Slot(sched, model, entry.shadow,
                    # #497: the machine that granted it, if it was granted elsewhere. `peek` returns None
                    # for a machine with no scheduler, and the Slot then falls back to the admitting one —
                    # the same slot the caller has always held.
                    granted=scheduler_registry.peek(entry.granted_by),
                    # #513: what this wait cost somebody else's place, and what it cost in its own.
                    displacement=facts(),
                    # #763: the account this slot belongs to. The increment happened on the granting
                    # machine's dispatcher, which is the scheduler `granted` resolves to, so the two
                    # meet on the same object exactly as `active` does.
                    user_id=entry.user_id)
    finally:
        if poller is not None:
            poller.cancel()
        if watcher is not None:
            watcher.cancel()
        if row_id:
            # The wait is over however it ended — served locally, awarded across the fleet, refused
            # or cancelled — and its row goes with it. Both verbs are state-guarded, so the pair
            # retires the row exactly once no matter which state a concurrent award left it in.
            _spawn_shared(_retire_row(backend, row_id))
