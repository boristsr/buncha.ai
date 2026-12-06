"""The start-now / wait-for-warm trade, measured and never acted on (#475, SPEC-Q2's blind spot).

SPEC-Q2 (#314) says a request is queued only where no eligible candidate can begin it this instant,
and `proxy/router.py::_prefer_startable` implements that literally: the candidates are re-grouped into
"could this machine start this request this instant", the startable group goes first, and each group
keeps its own ranked order. A **resident-but-busy** machine therefore loses to a
**loadable-but-idle** one every time, and the grouping never asks what the idle machine's start costs,
because the rule was written for a different object — its own comment carries #312's premise, "the
alternative to queueing behind a warm server is paying a load, and a load dwarfs generation speed". A
**model load** is minutes. A **prefix re-prefill** on a machine that already has the model resident is
a different quantity again, and today's rule cannot tell the two apart.

The maintainer named that gap on 2026-11-26, reviewing `docs/routing-principles.md`: "Waiting 1 turn
might be better than paying a prefill on another machine. Not sure how to balance this." #475 holds it,
and the ruling of 2026-11-28 is to **measure it and change nothing**: at each admission where a warm
but busy candidate was passed over for a startable one, record both sides of that choice, and print how
many admissions paid a start to avoid a wait, and how many of those waits were shorter than the cost
paid to avoid them. That number — not this module — is what decides whether `SPEC-Q2` gains a second
sentence or a sibling principle. Nothing here reorders, delays or dispatches differently: the ordering
commit is #314's and this reads its output.

What the two sides are, and how far each can be trusted. Both are estimates, and their errors run in
**opposite directions**, which is why the printed number is a direction-finder and not a price:

* **The wait** (`warm_wait_ms`) is #362's own drain estimate for the machine being passed over —
  `routing/scheduler.py::queue_full_hint` read with that machine's own queue depth (its first figure is
  what `queue_full_retry_after` publishes to a refused caller). It is reused rather than re-derived
  because it is the figure the router already puts in `Retry-After`, and a shadow that disagreed with the
  hint a client was given would be measuring a fleet the router is not
  running. It counts the work queued ahead and not the turn already in flight, so it is **optimistic
  about waiting**. Whole seconds, because that is this estimate's resolution. The estimate also says
  whether anything was measured to produce it — a machine with nobody queued ahead of it, or one that has
  never served a request, answers with #362's one-second floor rather than a projection — and that answer
  is stored too (`warm_wait_drain_measured`), because a comparison against the shortest wait the estimate
  is allowed to claim is not the same evidence as a comparison against a measured drain.
* **The cost** (`warm_wait_cost_ms`) is #165's prefill rate over the chain the conversation instrument
  measured — the same `_prefix_cost_ms` the residency, displacement and chain shadows quote, so all four
  price a rebuild from one fleet number. That constant is the known weak half: #438 measured it 4.7× too
  cheap for one box and `conv_prefill_ms_per_kchar` remains one global figure, so it is **optimistic
  about starting**. #438 and #466 are what would make it a price.

The model load that the other half of #475's item 1 asks about is zero by construction here and gets no
column: `_prefer_startable` puts a candidate first only when `_can_start_now` says the model is
`ready` on it, so the machine an admission chose never pays a load at that instant. The load case is the
one the rule already handles, and it is #397's `startability` read, not this one, that carries it.
"""
from __future__ import annotations

from dataclasses import dataclass

# The three answers this module gives, stored as `RequestLog.warm_wait_verdict`. NULL on a row means no
# trade was observed at that dispatch — the switch is off, fewer than two candidates were eligible, the
# first candidate could not start this request anyway, or nothing that was passed over had this model
# resident — which is "not evaluated" rather than "the order was right" (#66: absent is not a verdict).
VERDICT_START_CHEAPER = "start-cheaper"
"""Waiting on the warm machine would have cost more than the start this admission paid. Today's order is
the cheap one, and this is what most rows say until #438 makes the rebuild price real."""
VERDICT_WAIT_CHEAPER = "wait-cheaper"
"""The warm machine was projected to free up sooner than the cost of the start chosen instead of it —
this is SPEC-Q2's blind spot in the ledger: an admission that bought nothing with the time it saved.
The ratio of these to all priced rows is the number #475 asks to be printed."""
VERDICT_UNPRICED = "unpriced"
"""The trade happened and the warm machine's wait was read, but there was nothing to compare it with —
the conversation instrument is off, or this was not a chat request with a chain to price. Kept as its
own verdict rather than folded into either side, because a population counted without this column would
read the ratio over a subset nobody chose."""

VERDICTS: tuple[str, ...] = (
    VERDICT_START_CHEAPER, VERDICT_WAIT_CHEAPER, VERDICT_UNPRICED,
)


@dataclass(frozen=True)
class WarmWaitObservation:
    """One observed trade. `spared_server_id` is the warm machine that was passed over — never the row's
    own `server_id`, which is the machine the admission chose — so a reader can count the machines the
    fleet keeps idle-filling past. `wait_ms` is the spared machine's projected drain and `cost_ms` the
    rebuild the chosen machine pays. Either may be None, and if either is the verdict is `unpriced`: a
    side that was not read is stored as absent rather than as zero (#66).

    `drain_measured` says what kind of figure `wait_ms` is. True means it came from the spared machine's
    own queue depth times its measured mean served time; False means it is #362's one-second floor, which
    is what the router says when that machine has nobody queued ahead of it or has never served anything —
    an honest floor, but not a measurement, and a comparison against it is a comparison against the
    shortest wait the estimate is allowed to claim.
    """

    verdict: str
    spared_server_id: int
    wait_ms: int | None
    cost_ms: int | None
    drain_measured: bool


def observe(*, spared_server_id: int, wait_ms: int | None, cost_ms: int | None,
            drain_measured: bool) -> WarmWaitObservation:
    """Classify one observed trade.

    Pure read, and the only thing it does: it holds no clock, no window and no per-pair state, so there
    is nothing to reset and nothing a restart loses. The caller has already filtered to a real trade —
    a candidate the order passed over, with this model resident on it — so this function never returns
    None. Two verdicts are not offered, deliberately: a `too-close` band around equal estimates would be
    a policy about how much estimation error to tolerate, and #475 asked for a count, not a judgement.
    If the near-equal cases turn out to dominate the population, that is a finding to read off the two
    columns, which stay unbinned.
    """
    if cost_ms is None or wait_ms is None:
        return WarmWaitObservation(VERDICT_UNPRICED, spared_server_id, wait_ms, cost_ms, drain_measured)
    return WarmWaitObservation(
        VERDICT_WAIT_CHEAPER if wait_ms < cost_ms else VERDICT_START_CHEAPER,
        spared_server_id, wait_ms, cost_ms, drain_measured,
    )
