"""Queueing **design** guards over the live fleet's ledger (#467, #386 comment 14113).

The simulated-fleet corpus in `tests/test_design_*.py` asks whether the router does what the
maintainer ruled, on traffic built to make each rule bite. That answers "is the design implemented"
but not "is the fleet behaving the way it did when we checked" — the real fleet has traffic shapes
nobody would think to encode, and a fix to one rule can quietly move another. This is the second
form of each test: the same ruled behaviours, measured against the request ledger of a running
router, on demand.

Run it when you want a number, not on a schedule:

    python -m scripts.queue_guard --data-dir ~/router-data                  # last 24 h, text
    python -m scripts.queue_guard --base https://router.example --token-file tok   # remote
    python -m scripts.queue_guard --window 7d --json out.json               # machine-readable
    python -m scripts.queue_guard --baseline out.json                       # what moved since then
    python -m scripts.queue_guard --strict                                  # exit 1 on any gap

Always the module form. Running this file by path puts `scripts/` at the front of `sys.path`, where the
message-catalog package `scripts/locale` (#353, #498) resolves as the standard library's `locale`; Python
3.14 removed `locale.normalize`, which `argparse` reaches through `gettext` to build its help text, so the
run dies on the first line of `main()` with a traceback that names argparse rather than the shadow (#527).
`python -m scripts.locale` is how that package's own examples run, for the same reason.

Fifteen checks, one per ruled behaviour, sharing their ids with the corpus and with
`docs/routing-spec.md` so a ticket, a test and a live number all name the same thing:

  SPEC-Q1  one global queue feeding the machines as slots free up
  SPEC-Q2  what the start-now order gives up on a machine that already holds the model (#475)
  SPEC-P1  the ladder: owner lifts a request one tier and no further, decided award by award
           from the rival #315 recorded beside it (#801)
  SPEC-M1  model lease: a machine keeps its model for a lease, not for one request (SPEC-M4's
           ping-pong prevention is measured in the same check, from the service side)
  SPEC-C1  prefill thrash: a conversation keeps its prefix, and a chain survives its box; and the
           pin-flip shadow's census — the verdict on keeping a caller pinned, and the outranking
           count that splits `no_alt` into merely late and starved with nowhere to move (#352, #673)
  SPEC-H1  a residency hold ends when the machine stops changing hands: the row now says what bounded
           the wait and how many others were standing for that pair (#446)
  SPEC-H2  a declined hold names the arrival's own reason
  SPEC-H3  the price gate sees the holds it exists to price, and the window is read in both currencies:
           the wait the holds cost (patience) and the work the served turns did (the ruling) (#610)
  SPEC-H4  the machine that serves is the machine the residency question is asked of, including when
           the fleet award moves the request to another one (#531, #532; the live count #541)
  SPEC-F1  fairness: conversations wanting one warm machine take it in bounded slices (the unit of a
           slice is ruled — #480 — and this check says which half of it bound a run first)
  SPEC-F3  whether that ruled unit can bind at all on a machine whose replies are longer than the
           clock, and what a cut costs (#480's pre-flight read)
  SPEC-F2  priority decides, and a residency hold does not cancel it
  SPEC-F4  a full queue refuses the weakest: rank now answers admission, and the waiter it displaced
           keeps waiting (#513)
  SPEC-R1  refusal posture: only the fleet bound turns a caller away
  SPEC-S1  what a boot still costs, now that the routing scores survive it (#490, #491)

`SPEC-H1`–`H3` are the residency rule's three measured defects (#446, #465, #466). The ruling they are
measured against has no verbatim record yet — see the residency section of `docs/routing-spec.md` — so
they report what the mechanism did, and the tickets carry what to do about it. `SPEC-F1`–`F2` do have a
verbatim ruling (#472); #480 gave a slice its units and #664 ruled how they combine — a run ends at 60 s
of ownership **and** 3 replies, both spent, never at whichever comes first. What is still open there is
what a boundary **costs** — the
re-prefill price of cutting a run short (#438, #466) — which is why a rotation can be shipped and not
yet tuned.

Each check states the ruling, the measurement, and a verdict:

  `match` the fleet is behaving as ruled;
  `gap`   the fleet is not — this is the design expectation failing on real traffic;
  `info`  a number worth tracking: the ruling names no bound to check against, or names one the code
          does not implement yet, so there is no behaviour to compare it with (`SPEC-F3`);
  `nodata` this instance's ledger cannot answer it, with the reason.

Two data paths, because the two ways to reach a router see different amounts. The **ledger** path
(`--data-dir`) reads SQLite directly, as `scripts/thrash_report.py` does, and gets every column. The
**API** path reads `GET /admin/api/v1/analytics/requests`, which works against a remote router and
needs only an admin token. Since #471 the two agree about **who asked** — the key's tier, the asked
priority, and whether the caller owns the machine — and #315's rival rank (`backlog_alt_rank`) rides both,
so the ladder's two checks (`SPEC-P1`, `SPEC-F2`) are measured against a remote router as well. A `nodata`
there names a build older than those columns, never a path that cannot see them (#801 replaced SPEC-P1's
reasoning; it reads the award, and the award is on both paths).
Three facts stay ledger-only, and each is a ruling about what may be published rather than a missing
column: the machine #475's start-vs-wait shadow left warm (`warm_wait_spared_server_id` — the
counterfactual machine is one the router chose not to use, and naming it is #206's line to decide), the
machine a displacement left (`monitor/analytics.py` withholds it on another account's row), and #314's hop
walk (the `server_id`s it passed, masked the same way). That is why `SPEC-Q2` states on its own line that
its machine count is a ledger-path number, and why the hop count says the same.

Nothing here writes anything: ledger reads, and four admin GETs on the API path — the request window,
the server list (for `single_model_mode`), `/analytics/live` (for #470's startability projection, which
is the read that tells an idle-fill `unknown` that was avoidable from one the engine never taught), and
`/settings` (so a threshold is quoted from the router being measured rather than assumed). The ledger
path reads the persisted `Setting` rows for the same purpose, and says when a number is a shipped
default rather than a live one.
"""
from __future__ import annotations

import argparse
import asyncio
import itertools
import json
import os
import re
import statistics
from bisect import bisect_left
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlmodel import select

from buncha_ai.db import dispose_engine, get_session_factory
from buncha_ai.models import KeyPriority, RequestLog, Server, Setting, User, utcnow
from buncha_ai.routing.priority import ANONYMOUS_RANK, ladder_band, priority_rank

# Named windows use the same grammar as the analytics API and `thrash_report`, so a reader who
# switches between the two is not translating — with one deliberate difference. `6h` is a fetch
# convenience here, and this tool never sends `window=`: it slices its window into absolute
# `from`/`to` requests under the route's 500-row cap. The API therefore rejects `window=6h` (#463:
# it used to answer 24 h for it) while accepting it here. Harmonising the two would cost the 6 h read
# for a spelling nobody can ask the router for.
_WINDOWS = {"1h": 1, "6h": 6, "24h": 24, "7d": 168, "30d": 720}

# The API route cuts at 500 rows and has no offset, so a long window is fetched as slices. A slice
# that comes back exactly full is truncated; halving until one returns short is the only honest way
# to know a chunk was read completely.
_API_LIMIT = 500
_API_MIN_SLICE_S = 30

# The rulings' numbers, as defaults rather than read from settings: a guard is a statement about
# what was asked for, so it must not quietly follow a Save on the Settings page. Pass them on the
# command line to ask "what if the bound were different".
DEFAULT_MIN_TURNS_PER_SWAP = 2.0     # the corpus floor: a slice is a run of turns, not one request
DEFAULT_MAX_SWAPS_PER_HOUR = 30.0    # 2-3 minute slices, back to back, cannot exceed this
DEFAULT_COLD_RESUME_MS = 1500.0      # a prefix a chain lost re-prefills; this says "it cost"
DEFAULT_HOLD_CAP_S = 300.0           # conv_residency_hold_cap_s, when the reader cannot see the router's
# Both are settings since #478 (`model_lease_s`, `model_lease_idle_release_s`), so these two are a
# reader fallback, quoted only where the guard cannot see the router's own: the ledger path reads
# runtime overrides, which is an empty set on a router nobody has tuned, and a build that predates
# #478 publishes neither name. Every check says which of the two it is reading.
DEFAULT_MODEL_LEASE_S = 180.0         # #478 / SPEC-M1: "a model is loaded for 3 minutes"
DEFAULT_MODEL_LEASE_RELEASE_S = 60.0  # …and Y: it may be yielded early after 60 s of nobody asking for it
# SPEC-F3's ruled units (#480, restated as an AND by #664): a conversation's run of service ends at 60 s
# of unbroken ownership **and** 3 replies, both of them spent, and never before the floor. #480's other
# half — the 8-reply cap, "whichever comes first" — is retired: a fast conversation keeps the whole
# window ("if you can get 20 replies in 60 seconds, good for you"), so no reply count in this file
# bounds a run any more, only the floor below.
DEFAULT_SLICE_S = 60.0               # … the clock a run of service ends at …
DEFAULT_SLICE_FLOOR_REPLIES = 3      # … and never before 3 replies, whatever the clock says
# SPEC-F2 compares the waits of two tiers. A wait only says something about rank when there was a
# queue to be ranked in, so a cohort with fewer than this many attempts that actually waited for a
# slot is reported, never compared (#622: 4 out of 5 attempts on `router.example`'s 7 days were admitted
# straight away, which made every tier's median 0 ms and the comparison read `0 >= 0` as a gap).
MIN_QUEUED_PER_TIER = 10

MATCH, GAP, INFO, NODATA = "match", "gap", "info", "nodata"


# --------------------------------------------------------------------------- row shape
@dataclass
class Row:
    """One ledger attempt, in the columns the guards read.

    Three of them — `key_priority`, `request_priority`, `caller_is_owner` — are the ownership
    ladder's inputs (#471). Both paths carry them now, so a `None` here means what it always meant,
    "this row recorded nothing", and not "this reader is blind": a tier is NULL on a row an older
    router wrote or a keyless request (#208), and `caller_is_owner` is NULL where no machine was
    resolved, which is #133's silence on a refusal, not a verdict about the caller.
    """

    id: int
    ts: datetime
    server_id: int | None
    server_name: str | None
    model_resolved: str | None
    status: int
    error_class: str | None
    queue_wait_ms: int | None
    residency_wait_ms: int | None
    residency_saved_ms: int | None
    warm_gate_ms: int | None
    latency_ms: int | None
    backlog_verdict: str | None
    backlog_alt_startable: str | None
    admission_note: str | None
    pin_state: str | None
    conversation_id: str | None
    # `residency_declined_by` sits with the optional-read fields because it is the one column here
    # that a reader may find missing on both paths: a row that consulted residency and refused a hold
    # names the rule, and #465 is about what that name means.
    residency_declined_by: str | None = None
    # #532's two residency machines. #572 needs both: SPEC-Q1's fleet award can grant a slot on a box
    # the walk never asked, and "did this hold defend the machine that actually served?" is not a
    # question the wait figure can answer — 3,482 s of `router.example`'s 6,910 hold seconds on 2026-12-05 were
    # paid against one box by requests another box served, and the rows read as ordinary waits. Read with
    # a default like the column above, and read `_defended_by` for what a NULL in one of them means: on
    # a current build it is usually "this hop was never asked, because that box has residency off", not
    # "nothing was recorded", and treating it as the latter under-reads the waste by a factor of four.
    residency_asked_server_id: int | None = None
    residency_reask_server_id: int | None = None
    # #532's Q1 ruling split the hold wait into one column per ask: the ledger's `residency_wait_ms` is
    # now only the first, and this is the second's. Both readers fill both, and code that wants what the
    # caller waited reads `hold_wait_ms` below rather than either column, so a dispatch the fleet award
    # moved cannot be under-counted by a guard — the mistake this script exists to catch. A None here
    # means what it always meant on an optional read: the router that wrote the row predates the split
    # and put both asks in the one column.
    residency_reask_wait_ms: int | None = None
    # #532's Q1 ruling split the hold wait into one column per ask, each read against the machine id above
    # it. Read with a default like the others — a router older than the split answers None, which means
    # "this build put both asks in one column", not "the second ask owed nothing" — and use `hold_ms`
    # anywhere a figure is what the caller waited, so a guard does not quietly halve a moved row.
    residency_reask_wait_ms: int | None = None
    # #569: whose warm claim a hold was defending, as two relations rather than an account. Read with
    # `.get` like the optional columns around them — a router older than #569 answers None, and that is
    # "this build recorded nothing", which is a different reading from "the holder was unknown to a
    # router that did ask". The ledger path sees a holder only where that router recorded one; both
    # readers keep NULL apart from False, because the share #570's ruled cap is sized from is a share
    # of *classifiable* holds and quietly wrong if unknown holds are counted as stranger-held ones.
    residency_holder_same_account: bool | None = None
    residency_holder_owns_asked: bool | None = None
    # #765: the caller's own relation to the machine the residency question was asked about, which is
    # what makes the two above a population rather than a coincidence. Read with `.get` like them: a
    # router older than it answers None, and the reading has to be "this build could not classify the
    # row", never "the caller was a stranger".
    residency_caller_owns_asked: bool | None = None
    # The model the shared backlog preferred (#315). #470 needs it: an `idle_fill` row does not name
    # the machine whose slot went unused — the verdict rides the passed-over waiter's row — so the
    # startability projection can only be paired by model, and this is the model to pair it with.
    # Defaulted with the other optional reads: a router that has not written it answers None, which
    # means "this build recorded nothing", not "no model was preferred".
    backlog_alt_model: str | None = None
    # #315's rival rank: the rank of the waiter the shared backlog preferred over this row, recorded on
    # the award the shadow evaluated. SPEC-P1 (#801) needs it — it is the only column that says what the
    # ladder passed over, so the ruling can be checked award by award rather than inferred from two
    # cohorts' median waits. Defaulted like the optional reads around it: a router that wrote no verdict
    # answers None, and the reading is "this award cannot be classified", never "no rival existed".
    backlog_alt_rank: int | None = None
    key_priority: str | None = None
    request_priority: str | None = None
    caller_is_owner: bool | None = None
    router_work: bool = False
    # #475: the two sides of one start-now admission, as the dispatcher recorded them. Read with
    # `.get`-style defaults like the #471 trio above: a router older than #475 answers None, and the
    # honest reading of that is "this build recorded nothing", not "no warm machine was starved".
    # `warm_wait_spared_server_id` is carried by the ledger path only — see `_read_api` for why.
    warm_wait_verdict: str | None = None
    warm_wait_spared_server_id: int | None = None
    warm_wait_ms: int | None = None
    warm_wait_cost_ms: int | None = None
    warm_wait_drain_measured: bool | None = None
    # #355: the body a chained turn carried, and the pair that says the ruling **acted** — the machine
    # a chain left and why it could not serve the turn. Read with defaults like the optional columns
    # above: a router older than #355 answers None, which reads "this build recorded nothing", not
    # "no chain could move". `chain_reconstructable` is what lets the guard tell a chain death it is
    # ruled to refuse (the body carried nothing to replay) from one it is ruled to move.
    chain_reconstructable: str | None = None
    chain_alt_count: int | None = None
    chain_replay_cost_ms: int | None = None
    chain_rehome_server_id: int | None = None
    chain_rehome_reason: str | None = None
    # #513: the two directions of one queue-rank displacement. Read with defaults like the optional
    # columns above — a router older than #513 answers None, which means "this build recorded nothing",
    # not "nobody was displaced". `queue_displacements` is what this request's admission took from
    # somebody else; `queue_times_displaced` is how many times this request was itself sent back to the
    # tail; `queue_pushed_by_rank` is the rank of the arrival that last pushed it, which is the only
    # half that says whether the pushes ran down the ladder as ruled.
    queue_displacements: int | None = None
    queue_times_displaced: int | None = None
    queue_pushed_by_rank: int | None = None
    # #609: #314's hop, on the row the hop produced — the `server_id`s this request's candidate walk was
    # refused at with `queue_full` and then walked past, as a bounded space-separated list. Read with the
    # same defaults as the optional columns above: a router older than #609 answers None, which means "this
    # build recorded nothing", not "no request hopped". Before this column the hop was the only routing
    # decision of its size the ledger could not count: the request a hop saved wrote a row identical to one
    # that never tried the full machine.
    queue_full_skipped_ids: str | None = None
    # #642: which depth bound refused this caller — `fleet` for `queue_global_depth`, `per_key` for
    # #342's `queue_per_key_depth`. Read with the same default as the optional columns above: a router
    # older than #642 answers None, which means "this build recorded nothing", not "the fleet bound
    # spoke". The guard needs it because SPEC-R1's ruling says refusals should be rare, and the two
    # bounds refusing the same class answer two different questions — one credential holding its share
    # of the line is not the fleet at its depth, and the operator's fix is nothing alike.
    queue_bound: str | None = None
    # #446: what bounded a residency hold, and how many others were standing for the same pair. Read
    # with defaults like the optional columns above — a router older than #446 answers None, which means
    # "this build recorded nothing", not "nothing bounded it". `residency_wait_bound` is what turns a
    # cap-length wait into a diagnosis: `hold-cap` means no measurement was in front of the caller, and
    # a short wait with `turn` is the bound doing its job. `residency_pair_waiters` is the read the
    # ruling asked for: a hold at the ceiling with 0 behind it is a machine the router could not price,
    # and with 3 it is traffic starved by a warm prefix — the same number, two different tickets.
    residency_wait_bound: str | None = None
    residency_pair_waiters: int | None = None
    # #610: the engine-work columns, because the ruling says residency is priced in them and a guard
    # that cannot see them can only report the patience reading. Read with the same defaults as the
    # optional columns above — an engine that reports no usage answers None, and that means "this box
    # cannot be measured here", not "this box did no work". `cached_tokens` is NULL on an engine that
    # reports no prompt cache at all, which is why `_work_reading` treats a NULL as 0 and says so.
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    cached_tokens: int | None = None
    # #641: the model its caller **asked for**, which is not always the one that served. Needed because
    # the population this file was missing a read for — the requests a depth bound turned away — is
    # precisely the population with no machine, and so no `model_resolved` (#133's silence). Reading
    # exposure off the resolved name would drop every refusal from its own denominator. Defaulted like
    # the optional columns above, since the API path spells this column `model` and a reader built
    # before this read has no value for it; None then means "this reader carried nothing", not "the
    # caller named no model", which `model_requested` is not nullable for anyway.
    model_requested: str | None = None
    # #673: the pin-flip shadow's verdict, and the count it was weighed against. Read with the same
    # defaults as the optional columns above, and the two NULLs mean different things: a router older
    # than #352 answers None for the verdict, and older than #673 for the count. A NULL count on a
    # verdict row is "the count was never taken" — a pre-#673 build, or the `chain` verdict, whose
    # door answers before any rank question — never "nobody outranked them", which is what a 0 says
    # (#66). Both are facts about the router's own decision rather than identities, so both readers
    # see them on another account's row too (#471's line, drawn where `backlog_alt_count` is).
    flip_verdict: str | None = None
    flip_outranking: int | None = None

    @property
    def served(self) -> bool:
        return self.status < 400 and self.server_id is not None

    @property
    def start_s(self) -> float:
        """Service-start, not the completion stamp `ts` is.

        Sorting a window by `ts` orders it by who finished first, which is not the order admission
        decided: two overlapping turns on one machine come out of a `ts` sort in the wrong order.
        """
        return self.ts.timestamp() - (self.latency_ms or 0) / 1000.0

    @property
    def hold_wait_ms(self) -> int:
        """What the residency gate held this caller, counting **both** asks (#532's split).

        The ledger stores one figure per machine so a reader can attribute each term; every check in this
        script reads a hold as the seconds the caller carried, so it reads this. A moved request pays
        twice, and adding only the first column would report #531's correction as a saving.
        """
        return (self.residency_wait_ms or 0) + (self.residency_reask_wait_ms or 0)

    @property
    def waited_ms(self) -> int:
        """What the caller paid before the engine started: the queue wait plus any residency hold.

        #439 moved a hold *before* the slot, so the two windows are consecutive, not alternative.
        Reading only `queue_wait_ms` under-reports a fleet with residency on.
        """
        return (self.queue_wait_ms or 0) + self.hold_wait_ms


@dataclass
class Check:
    """One ruled behaviour, measured."""

    spec: str
    title: str
    ruling: str
    how: str
    verdict: str
    summary: str
    metrics: dict[str, Any] = field(default_factory=dict)
    hints: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"spec": self.spec, "title": self.title, "ruling": self.ruling, "how": self.how,
                "verdict": self.verdict, "summary": self.summary, "metrics": self.metrics,
                "hints": self.hints}


# --------------------------------------------------------------------------- time helpers
def parse_window(window: str) -> timedelta:
    hours = _WINDOWS.get(window.lower())
    if hours is None:
        try:
            hours = int(window)
        except (TypeError, ValueError):
            raise SystemExit(
                f"unrecognised window {window!r} (try 1h, 24h, 7d, or a number of hours)") from None
    return timedelta(hours=max(1, min(hours, 720)))


def _aware(value: Any) -> datetime:
    """Parse a stamp to aware UTC, accepting the naive stamps the ledger itself carries (#155)."""
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).replace("Z", "+00:00")
        dt = datetime.fromisoformat(text)
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _pct(rows: Iterable[Row], take) -> dict[str, float | None]:
    vals = [float(take(r)) for r in rows if take(r) is not None]
    if not vals:
        return {"n": 0, "mean": None, "p50": None, "max": None}
    return {"n": len(vals), "mean": round(statistics.fmean(vals), 1),
            "p50": round(statistics.median(vals), 1), "max": round(max(vals), 1)}


def _share(part: int, whole: int) -> float | None:
    return round(part / whole, 4) if whole else None


def _fmt_ms(value: float | None) -> str:
    """Milliseconds with separators: `63,846 ms` reads on a tablet, `63846.0` does not."""
    return "n/a" if value is None else f"{value:,.0f} ms"


# --------------------------------------------------------------------------- ledger path
async def _read_db(since: datetime, until: datetime, server_ids: list[int] | None) -> list[Row]:
    factory = get_session_factory()
    async with factory() as session:
        # The owner column is the ladder's other half, so the server row is joined rather than the
        # id being taken on faith: an account asking through a shared machine is not an owner.
        stmt = (
            select(RequestLog, Server.name, Server.owner_id, User.username)
            .outerjoin(Server, RequestLog.server_id == Server.id)
            .outerjoin(User, RequestLog.user_id == User.id)
            .where(RequestLog.ts >= since, RequestLog.ts <= until)
            .order_by(RequestLog.id)
        )
        if server_ids:
            stmt = stmt.where(RequestLog.server_id.in_(server_ids))
        out: list[Row] = []
        for log, server_name, owner_id, _ in (await session.exec(stmt)).all():
            out.append(Row(
                id=int(log.id or 0), ts=_aware(log.ts), server_id=log.server_id,
                server_name=server_name, model_resolved=log.model_resolved, status=log.status,
                error_class=log.error_class, queue_wait_ms=log.queue_wait_ms,
                # #641: the name the caller asked for, straight off the row. The ledger always has it —
                # the column is not nullable — so unlike the API path this reader never answers None for
                # a current build, and the refusal concentration this feeds is complete here.
                model_requested=log.model_requested,
                residency_wait_ms=log.residency_wait_ms, residency_saved_ms=log.residency_saved_ms,
                residency_reask_wait_ms=log.residency_reask_wait_ms,
                residency_declined_by=log.residency_declined_by,
                residency_asked_server_id=log.residency_asked_server_id,
                residency_reask_server_id=log.residency_reask_server_id,
                # #569: whose warm claim the hold above defended. Straight off the row — unlike the
                # machine ids, these are relations already, so the ledger path needs no join.
                residency_holder_same_account=log.residency_holder_same_account,
                residency_holder_owns_asked=log.residency_holder_owns_asked,
                residency_caller_owns_asked=log.residency_caller_owns_asked,
                # #446: the bound that produced a hold's wait, and who else was standing for the pair.
                residency_wait_bound=log.residency_wait_bound,
                residency_pair_waiters=log.residency_pair_waiters,
                warm_gate_ms=log.warm_gate_ms, latency_ms=log.latency_ms,
                backlog_verdict=log.backlog_verdict,
                backlog_alt_startable=log.backlog_alt_startable,
                backlog_alt_model=log.backlog_alt_model,
                backlog_alt_rank=log.backlog_alt_rank,
                admission_note=log.admission_note, pin_state=log.pin_state,
                conversation_id=log.conversation_id,
                key_priority=log.key_priority.value if log.key_priority else None,
                request_priority=log.request_priority.value if log.request_priority else None,
                caller_is_owner=(log.user_id is not None and owner_id is not None
                                 and log.user_id == owner_id) if owner_id is not None else None,
                # #475: both sides of one start-now admission, and which kind of wait figure the drain
                # is. The ledger is the only place the spared machine's own id lives.
                warm_wait_verdict=log.warm_wait_verdict,
                warm_wait_spared_server_id=log.warm_wait_spared_server_id,
                warm_wait_ms=log.warm_wait_ms, warm_wait_cost_ms=log.warm_wait_cost_ms,
                warm_wait_drain_measured=log.warm_wait_drain_measured,
                # #355: the body verdict, and the pair that says a chain moved. The ledger is again the
                # only reader that sees the machine left — the listing view withholds it from another
                # account's row, like the pin's.
                chain_reconstructable=log.chain_reconstructable,
                chain_alt_count=log.chain_alt_count,
                chain_replay_cost_ms=log.chain_replay_cost_ms,
                chain_rehome_server_id=log.chain_rehome_server_id,
                chain_rehome_reason=log.chain_rehome_reason,
                # #513: who took a place, who had one taken, and the rank that did it.
                queue_displacements=log.queue_displacements,
                queue_times_displaced=log.queue_times_displaced,
                queue_pushed_by_rank=log.queue_pushed_by_rank,
                # #609: the machines a hop walked past. The ledger is again the only reader that sees
                # them on a served row — the listing view masks them on another account's row (#206).
                queue_full_skipped_ids=log.queue_full_skipped_ids,
                # #642: which depth bound refused, on the refusal row it produced.
                queue_bound=log.queue_bound,
                # The router's own housekeeping is not traffic: a pre-warm load would otherwise look
                # like a caller that paid a load and waited for nothing.
                router_work=log.error_class == "prewarm_load",
                # #610: the work columns, so SPEC-H3's work reading can be computed from the ledger
                # rather than asserted from a settings constant.
                prompt_tokens=log.prompt_tokens, completion_tokens=log.completion_tokens,
                cached_tokens=log.cached_tokens,
                # #673: the pin-flip verdict and the count it was weighed against, straight off the
                # row. Neither names a machine — the pinned server's id is the one identity on this
                # family, and it is not carried here.
                flip_verdict=log.flip_verdict,
                flip_outranking=log.flip_outranking,
            ))
        return out


async def _resolve_servers(names: list[str]) -> list[int]:
    ids: list[int] = []
    factory = get_session_factory()
    async with factory() as session:
        for value in names:
            if value.isdigit():
                ids.append(int(value))
                continue
            row = (await session.exec(select(Server).where(Server.name == value))).first()
            if row is None:
                raise SystemExit(f"no server named {value}")
            ids.append(int(row.id))
    return ids


# --------------------------------------------------------------------------- API path
async def _read_api(base: str, token: str, since: datetime, until: datetime,
                    server_ids: list[int] | None) -> list[Row]:
    """Slice the window into chunks under the route's 500-row cap, halving any truncated chunk."""
    import httpx

    rows: dict[int, Row] = {}
    async with httpx.AsyncClient(timeout=60.0) as client:
        async def _fetch(lo: datetime, hi: datetime) -> None:
            if hi - lo < timedelta(seconds=_API_MIN_SLICE_S):
                return
            query = {"from": lo.astimezone(UTC).isoformat(),
                     "to": hi.astimezone(UTC).isoformat(), "limit": _API_LIMIT}
            if server_ids:
                # The route has no server filter of its own; scoping is by viewer, so this path
                # fetches the fleet window and filters locally rather than pretending otherwise.
                pass
            r = await client.get(f"{base.rstrip('/')}/admin/api/v1/analytics/requests",
                                 params=query, headers={"Authorization": f"Bearer {token}"})
            r.raise_for_status()
            batch = r.json()
            if len(batch) >= _API_LIMIT:
                mid = lo + (hi - lo) / 2
                await _fetch(lo, mid)
                await _fetch(mid, hi)
                return
            for item in batch:
                row = Row(
                    id=int(item["id"]), ts=_aware(item["ts"]), server_id=item.get("server_id"),
                    server_name=item.get("server_name"), model_resolved=item.get("model_resolved"),
                    # #641: the listing spells this column `model` (the name the request line carried),
                    # not `model_requested`, so the key differs from the column it comes from. Read with
                    # `.get` like the others: a router older than this read answers None, and that is
                    # "this reader carried nothing", never "the caller asked for no model".
                    model_requested=item.get("model"),
                    status=int(item["status"]), error_class=item.get("error_class"),
                    queue_wait_ms=item.get("queue_wait_ms"),
                    residency_wait_ms=item.get("residency_wait_ms"),
                    # #532's second term, read with `.get` like the optional columns around it: a router
                    # older than the split answers None, and that is "both asks were in one column",
                    # never "the second ask owed nothing" — which is why `hold_wait_ms` adds rather than
                    # assumes, and why the sum stays right for a row this reader cannot split.
                    residency_reask_wait_ms=item.get("residency_reask_wait_ms"),
                    residency_saved_ms=item.get("residency_saved_ms"),
                    residency_declined_by=item.get("residency_declined_by"),
                    # #532's ids, read with `.get` like the optional columns around them: a router older
                    # than them answers None, and that is "recorded nothing", not "defended nothing".
                    residency_asked_server_id=item.get("residency_asked_server_id"),
                    residency_reask_server_id=item.get("residency_reask_server_id"),
                    # #569: read with `.get` like the optional columns around them. A router older than
                    # this answers None, and the reading the guard has to give is "this build recorded
                    # nothing about who held the pair" — not "every hold was held by a stranger", which
                    # is what a default of False would have it report.
                    residency_holder_same_account=item.get("residency_holder_same_account"),
                    residency_holder_owns_asked=item.get("residency_holder_owns_asked"),
                    residency_caller_owns_asked=item.get("residency_caller_owns_asked"),
                    # #446: read with `.get` like the optional columns around it — a router older than
                    # #446 answers without them, and "this build recorded nothing" is the reading the
                    # missing key must give, not "the hold was bounded by nothing".
                    residency_wait_bound=item.get("residency_wait_bound"),
                    residency_pair_waiters=item.get("residency_pair_waiters"),
                    warm_gate_ms=item.get("warm_gate_ms"), latency_ms=item.get("latency_ms"),
                    backlog_verdict=item.get("backlog_verdict"),
                    backlog_alt_startable=item.get("backlog_alt_startable"),
                    backlog_alt_model=item.get("backlog_alt_model"),
                    backlog_alt_rank=item.get("backlog_alt_rank"),
                    admission_note=item.get("admission_note"), pin_state=item.get("pin_state"),
                    conversation_id=item.get("conversation_id"),
                    # #471 landed these three on the row, so both readers measure the ladder. They are
                    # read with `.get` rather than indexed: a router older than #471 answers without
                    # them, and the honest reading of a missing key is "this build recorded nothing",
                    # which is the same verdict the missing column always gave.
                    key_priority=item.get("key_priority"),
                    request_priority=item.get("request_priority"),
                    caller_is_owner=item.get("caller_is_owner"),
                    router_work=bool(item.get("router_work")),
                    # #475's four figures, read like the #471 trio: absent means "this build recorded
                    # nothing". The spared machine's id is deliberately not on this listing — the
                    # counterfactual machine is one the router chose not to use, and naming a second
                    # machine's identity is #206's line to decide, not a shadow's — so the guard's
                    # machine count is a ledger-path number and says so.
                    warm_wait_verdict=item.get("warm_wait_verdict"),
                    warm_wait_ms=item.get("warm_wait_ms"),
                    warm_wait_cost_ms=item.get("warm_wait_cost_ms"),
                    warm_wait_drain_measured=item.get("warm_wait_drain_measured"),
                    # #355's five, read like the rest: absent means "this build recorded nothing". The
                    # reason word is what the check counts, and the listing always carries it; the
                    # machine left is withheld from another account's row (#206), so the guard's
                    # re-home count never depends on it.
                    chain_reconstructable=item.get("chain_reconstructable"),
                    chain_alt_count=item.get("chain_alt_count"),
                    chain_replay_cost_ms=item.get("chain_replay_cost_ms"),
                    chain_rehome_server_id=item.get("chain_rehome_server_id"),
                    chain_rehome_reason=item.get("chain_rehome_reason"),
                    # #513's three, read the same way. A rank is not an identity, so unlike the machine
                    # a chain left, these are on the listing for another account's row too (#206).
                    queue_displacements=item.get("queue_displacements"),
                    queue_times_displaced=item.get("queue_times_displaced"),
                    queue_pushed_by_rank=item.get("queue_pushed_by_rank"),
                    # #609: #314's hop. The API masks this on another account's row (the machines named
                    # are not that row's server), so a guard run as a grantee sees the hops on its own
                    # rows only — which is why the hop count is read from the ledger path when the guard
                    # can reach it.
                    queue_full_skipped_ids=item.get("queue_full_skipped_ids"),
                    # #642: read like the rest — a missing key means this build recorded nothing, which
                    # is not the same reading as "the fleet's bound spoke". The bound names no machine and
                    # no identity, so unlike the hop list above it is not masked on another account's row.
                    queue_bound=item.get("queue_bound"),
                    # #610's three, read like the rest: a missing key means "this build, or this engine,
                    # reported nothing", which `_work_reading` says plainly instead of counting the
                    # machine's work as zero.
                    prompt_tokens=item.get("prompt_tokens"),
                    completion_tokens=item.get("completion_tokens"),
                    cached_tokens=item.get("cached_tokens"),
                    # #673's two, read the same way. Both are facts about the router's own decision and
                    # the queue's shape rather than identities, so unlike the pinned machine's id they
                    # ride the listing on another account's row too (#471's line, drawn where
                    # `backlog_alt_count` is) — the guard's census never depends on whose row it is.
                    flip_verdict=item.get("flip_verdict"),
                    flip_outranking=item.get("flip_outranking"),
                )
                if row.router_work:
                    continue
                rows[row.id] = row

        # Coarse first: a day of a quiet router is a handful of slices, and a storm halves itself
        # down to the pieces that are actually complete.
        step = timedelta(hours=1)
        cursor = since
        while cursor < until:
            await _fetch(cursor, min(cursor + step, until))
            cursor += step
    if server_ids:
        return [r for r in rows.values() if r.server_id in server_ids]
    return sorted(rows.values(), key=lambda r: r.id)


async def _api_server_meta(base: str, token: str) -> dict[int, dict[str, Any]]:
    """`single_model_mode` and `residency_enabled` per server.

    The first is the model-thrash check's denominator; the second is SPEC-H4's population (#541): the
    rule is about the machine that **serves** being the machine that is asked, and the only place that
    says which machines can be asked at all is the server's own residency checkbox. Reading it from the
    ledger is not possible — a row records whether it was asked, not whether it could have been.
    """
    import httpx

    async with httpx.AsyncClient(timeout=60.0) as client:
        r = await client.get(f"{base.rstrip('/')}/admin/api/v1/servers",
                             headers={"Authorization": f"Bearer {token}"})
        r.raise_for_status()
        data = r.json()
    items = data if isinstance(data, list) else data.get("servers", [])
    return {int(s["id"]): {"name": s.get("name"), "single_model_mode": bool(s.get("single_model_mode")),
                           "residency_enabled": bool(s.get("residency_enabled"))}
            for s in items if s.get("id") is not None}


async def _api_startability(base: str, token: str) -> dict[int, dict[str, dict[str, Any]]]:
    """The live startability projection per machine, from `GET /analytics/live` (#470).

    #397 wrote `backlog_alt_startable` to separate "reachable by rule" from "ready to run", and on the
    live fleet it answered `unknown` for 100 % of the idle-fill cases (#470: 73 rows, then 76 on a
    second window) — which priced nothing, because `unknown` covers "this engine publishes no load
    state at all" and "the shadow asked about another machine" with the same word. This is the read
    that separates them: the projection's whole claim map per machine, as the dispatcher reads it.

    Empty is a finding, not a miss. A machine that served traffic in the window while its map is empty
    is the blind case #397 was added to close; a machine with claims reads the states the award would
    have seen today. The two are never collapsed: `None` (this fetch did not run, or the router is
    older than #470) says the pairing was not measured.
    """
    import httpx

    async with httpx.AsyncClient(timeout=60.0) as client:
        r = await client.get(f"{base.rstrip('/')}/admin/api/v1/analytics/live",
                             headers={"Authorization": f"Bearer {token}"})
        r.raise_for_status()
        data = r.json()
    items = data if isinstance(data, list) else data.get("servers", [])
    return {int(s["id"]): dict(s["startability"] or {}) for s in items
            if s.get("id") is not None and isinstance(s.get("startability"), dict)}


_KNOBS = ("conv_residency_enabled", "conv_residency_hold_cap_s", "conv_residency_grace_s",
          "conv_residency_window_s", "conv_residency_floor_chars", "conv_residency_enforce_ratio",
          # #480's reply minimum — the reply half that survives #664. A guard that could not read it had
          # to assume the ruling's number and say so; a router that has tuned it would otherwise be
          # measured against the wrong bound, so the name is asked for whenever the router publishes it.
          # `conv_residency_slice_floor_replies` is that knob's name before #668 renamed it: a router
          # built before the rename still publishes only the old name, and a report has to say which
          # spelling the floor it is measuring came from.
          "conv_residency_min_replies", "conv_residency_slice_floor_replies",
          # `conv_residency_slice_replies` is the cap #480 paired with that minimum and #664 retired: no
          # field, no card, and no bound this guard applies. It is still asked for, for the same reason
          # #478 still reads `model_swap_quiet_period_s` below — so a report can tell a pre-#664 router's
          # reply-capped runs from a current build's clock-bounded ones instead of silently disagreeing
          # with the rows it is reading.
          "conv_residency_slice_replies",
          "queue_global_depth", "queue_per_key_depth",
          "queue_wait_timeout_s", "backlog_shadow_enabled",
          # #513's displacement switch. SPEC-F4's `nodata` verdict has to say whether the mechanism is
          # off or the fleet simply never answered at the depth, and those are different readings of the
          # same empty count (#528) — which only the router itself can answer.
          "queue_displacement_enabled",
          # #352's pin-flip shadow switch. SPEC-C1's pin-flip census has the same three causes for an
          # empty one as SPEC-F4's count (#528's shape): an older build, the switch off, or a fleet
          # whose pins never contended — and only the router says which.
          "pin_flip_shadow_enabled",
          "model_swap_cooldown_max_swaps", "model_swap_cooldown_window_s", "model_swap_cooldown_s",
          # #478's lease: the ceiling, and the grace that is now bounded by it. Both are settings, so a
          # router an operator has tuned is measured against what it actually enforces rather than
          # against the ruling's numbers. `model_swap_quiet_period_s` is the name #400 shipped the grace
          # under and #478 retired it — still read from a stored row and the boot environment, no longer
          # writable — so it is asked for only to tell a pre-#478 router's grace from an absent one.
          "model_lease_s", "model_lease_idle_release_s", "model_swap_quiet_period_s")


async def _api_settings(base: str, token: str) -> dict[str, Any]:
    """The running router's own settings, so the guard quotes its numbers instead of guessing.

    Read-only. Only `_KNOBS` are kept: a guard that dumped the whole settings map would be one
    `--json` away from printing a masked credential, and none of the rest changes a verdict.
    """
    import httpx

    async with httpx.AsyncClient(timeout=60.0) as client:
        r = await client.get(f"{base.rstrip('/')}/admin/api/v1/settings",
                             headers={"Authorization": f"Bearer {token}"})
        r.raise_for_status()
        data = r.json()
    effective = data.get("effective") or {}
    return {k: effective[k] for k in _KNOBS if k in effective}


async def _db_settings() -> dict[str, Any]:
    """Persisted runtime overrides, from the same data directory the ledger came from.

    Only what was changed at runtime is in the `Setting` table; everything else this returns nothing
    for, and the checks say they assumed the shipped default rather than pretending to know.
    """
    import json

    factory = get_session_factory()
    out: dict[str, Any] = {}
    async with factory() as session:
        for row in (await session.exec(select(Setting))).all():
            if row.key in _KNOBS:
                try:
                    out[row.key] = json.loads(row.value_json)
                except json.JSONDecodeError:
                    continue
    return out


async def _db_server_meta(server_ids: Iterable[int]) -> dict[int, dict[str, Any]]:
    factory = get_session_factory()
    out: dict[int, dict[str, Any]] = {}
    async with factory() as session:
        for sid in set(server_ids):
            row = (await session.exec(select(Server).where(Server.id == sid))).first()
            if row is not None:
                out[sid] = {"name": row.name, "single_model_mode": bool(row.single_model_mode),
                            "residency_enabled": bool(row.residency_enabled)}
    return out


# --------------------------------------------------------------------------- SPEC-Q1
def check_queue_shape(rows: list[Row], meta: dict[int, dict[str, Any]]) -> Check:
    """SPEC-Q1: the fleet's one queue feeds any machine whose slot frees (#497 shipped it).

    The router compares its own pick against what one fleet-wide queue would have chosen (#315's
    shadow) and writes the answer on the row, so this is not an estimate built from timings: it is the
    counterfactual the dispatcher computed at the instant of the award. **What the two verdicts mean
    changed with #497.** `cross_server` and `idle_fill` described a queue in the wrong place — a
    better-ranked waiter sitting in another machine's queue, or a slot left empty while a waiter
    elsewhere in the fleet was entitled to this machine. Under the fleet award both are impossible:
    the pop and the counterfactual now search the same population and apply the same allowed-machine
    rule, and where this machine cannot *start* the model both decline it for the same reason (#315
    keeps capability in both queues).

    That is why a window showing either verdict needs the two cut-offs said out loud, and why #526's ruling
    is that the **report** does not say which one it is. The summary states the share and what the rows
    carry; the hint carries the history and tells the operator to narrow the window. An unconditional
    "this window reaches back past #497" was measured doing harm: a 1-hour window written entirely by the
    #497 build still got it, on a fleet where 6 of 17 awards were the deployed dispatcher disagreeing with
    the single-queue model — a `gap` verdict read as an excuse, and the operator moves on. #606 is the
    second cut-off because the pops held back a waiter paying a residency hold on the machine being asked
    (`_stand_owed`) and the counterfactual never asked, so on every build between #497 and #606 a slot this
    machine deliberately declined to hold for longer than one turn (#473's price bound) booked `idle_fill`
    on the row of the caller it was waiting for, and a rival that won that turn booked `cross_server` on its
    own. `router.example` measured 343 of 990 evaluated awards as `idle_fill` in 24 h, 342 naming a model resident on
    the very machine: the residency pair, not capacity that went unused. Without build provenance on the row
    (#605) the ledger cannot say which cut-off a row fell on, and a guard that guesses is the clause this
    ticket removed. The `locality_with_residency_wait` figure is the tie-breaker a window can take on its
    own: a locality row that also carries a residency wait is the #606 shape, one that carries none is
    pre-#497 history.

    What the shadow still measures is the other kind of disagreement, the one the design *keeps*:
    `owner_pass` (SPEC-P1's rung), `batch` (#98's in-flight model first) and `affinity` (#154's family
    preference) are each a rule today's dispatcher applies and the counterfactual drops, and `same` is
    the fleet's steady state. Those counts are what a live window can now say about SPEC-Q1: with the
    award fleet-wide, a queue-shape disagreement can only be an order disagreement.
    """
    evaluated = [r for r in rows if r.backlog_verdict]
    if not evaluated:
        return Check(
            spec="SPEC-Q1", title="one queue feeds every machine",
            ruling="One global queue feeding machines as slots free up (#386 ruling 1, built by #497).",
            how="count of #315's shared-backlog shadow verdicts, which compare the award made with "
                "one fleet-wide queue's pick",
            verdict=NODATA,
            summary="no row carries a shared-backlog verdict, so nothing in this window weighed its "
                    "award against the fleet queue's",
            hints=["turn on `backlog_shadow_enabled` (it changes nothing and measures the "
                   "counterfactual), or widen the window: with the award fleet-wide a served row that "
                   "waited for a slot normally reads `same`"],
        )
    counts: dict[str, int] = {}
    for r in evaluated:
        counts[r.backlog_verdict] = counts.get(r.backlog_verdict, 0) + 1
    # Verdicts the current dispatcher is not meant to produce: both name a queue in the wrong place, and
    # #497 removed that shape. They stay in the vocabulary because the ledger column holds them for rows
    # written before the change — and because a residency hold kept writing them until #606 screened the
    # parked waiter out of the counterfactual.
    locality = counts.get("cross_server", 0) + counts.get("idle_fill", 0)
    locality_rows = [r for r in evaluated if r.backlog_verdict in ("cross_server", "idle_fill")]
    # The one thing a window can ask of these rows without knowing which build wrote them: did this row
    # also pay a residency wait? A yes is the #606 shape (the caller the machine was parked for, or the
    # rival that took the turn it would not hold); a no is pre-#497 history. Neither is proof — the
    # columns say a hold happened on this row, not that the hold is why the verdict was booked — so the
    # split is reported as a reading and not as a diagnosis.
    locality_with_hold = sum(1 for r in locality_rows if r.hold_wait_ms > 0)
    # `idle_fill` with a startable alternative was the sharpest form of the old gap: the machine had
    # nothing to run, and what was waiting elsewhere was not merely permitted here but able to begin.
    # `unknown` is neither: the startability projection held no fact for that (machine, model) pair, so
    # those rows proved a missed award without saying whether the miss was avoidable — #470 is about
    # exactly that, and it is why this breakdown is still printed for a straddling window.
    idle_rows = [r for r in evaluated if r.backlog_verdict == "idle_fill"]
    idle_startable = sum(1 for r in idle_rows if r.backlog_alt_startable in {"resident", "loading",
                                                                            "loadable"})
    idle_startable_by_state: dict[str, int] = {}
    for r in idle_rows:
        key = r.backlog_alt_startable or "not_recorded"
        idle_startable_by_state[key] = idle_startable_by_state.get(key, 0) + 1
    starved = idle_rows
    # #470: the projection read, reported beside the verdicts it can price. An `idle_fill` row names
    # the model that was wanted (`backlog_alt_model`) but **not** the machine whose slot went unused —
    # the verdict rides the passed-over waiter's row, and that waiter's own `server_id` is where it
    # eventually ran. So the pairing is by model, across the machines the fleet has facts for: it
    # answers #470's actual question, "does this projection hold anything for this model at all?",
    # which is the line between reading 1 (the engine never teaches it, so `unknown` is permanent and
    # the miss is unpriceable) and reading 2 (it does hold facts, so the `unknown` was about another
    # pair or an expired claim, and the old misses were avoidable). Absent rather than empty when no
    # projection was read at all — a `--data-dir` run has no live router to ask, and silence is not a
    # finding about the fleet.
    projection: dict[str, Any] | None = None
    alt_models = sorted({r.backlog_alt_model for r in idle_rows if r.backlog_alt_model})
    machines = [(sid, m) for sid, m in meta.items() if isinstance(m.get("startability"), dict)]
    if alt_models and machines:
        by_model: dict[str, dict[str, Any]] = {}
        for model in alt_models:
            states: dict[str, int] = {}
            for _sid, m in machines:
                fact = m["startability"].get(model)
                if isinstance(fact, dict) and fact.get("state"):
                    states[str(fact["state"])] = states.get(str(fact["state"]), 0) + 1
            by_model[model] = {
                "machines_with_a_fact": sum(states.values()),
                "states": states,
                "machines_claiming_now": sum(n for s, n in states.items()
                                             if s in {"resident", "loading", "loadable"}),
            }
        blind = [m.get("name") or sid for sid, m in machines if not m["startability"]]
        projection = {
            "machines_read": len(machines),
            "machines_with_no_claim": sorted(str(x) for x in blind),
            "alt_models": by_model,
        }
    order = {v: counts.get(v, 0) for v in ("owner_pass", "batch", "affinity")}
    metrics = {
        "evaluated": len(evaluated),
        "by_verdict": counts,
        "locality_verdicts": locality,
        "locality_share": _share(locality, len(evaluated)),
        "locality_by_verdict": {k: counts[k] for k in ("cross_server", "idle_fill") if k in counts},
        "locality_with_residency_wait": locality_with_hold,
        "order_verdicts": sum(order.values()),
        "order_by_verdict": {k: v for k, v in order.items() if v},
        "same": counts.get("same", 0),
        "idle_fill_with_startable_alt": idle_startable,
        "idle_fill_alt_startable_by_state": idle_startable_by_state,
        "waited_ms_when_idle_filled": _pct(starved, lambda r: r.waited_ms),
        # #470: only present when the projection was actually read. `None` would be a claim that the
        # fleet holds no facts; absence says this run had no live router to ask.
        **({"idle_fill_projection": projection} if projection else {}),
    }
    hints = ([f"the {locality} locality row(s) ({_share(locality, len(evaluated))} of the window) are "
              f"rows the current dispatcher is not meant to write: either they predate #497, or they "
              f"predate #606 and are residency holds mislabelled as under-used capacity "
              f"({locality_with_hold} of them also carry a residency wait; {locality - locality_with_hold} "
              f"carry none). Narrow the window to after #606's deploy to see which — and a row cannot "
              f"speak for its own build until #605 gives the ledger build provenance"] if locality else
             [f"{sum(order.values())} disagreement(s) are the rules the design keeps (SPEC-P1's rung, "
              f"#98's batch, #154's family), not the queue shape SPEC-Q1 ruled away"] +
             ([] if counts.get("same", 0) else [
                 # No `same` row means no award was weighed against the fleet queue and agreed with it,
                 # which on a warm fleet reads as a window with no queued awards rather than as a gap.
                 "no `same` row here: every evaluated award disagreed, or the window held no served "
                 "award that waited for a slot"
             ]))
    # #470: the startability half of the story. The ledger column said `unknown` for every idle-fill
    # case and could not say which of two things it meant; the projection read tells them apart, and
    # they lead to different work — one is a learning gap on that engine family, the other is a miss
    # that was avoidable and only the row's missing machine id hides it.
    if projection is not None:
        for model, fact in sorted(projection["alt_models"].items()):
            if fact["machines_with_a_fact"]:
                hints.append(
                    f"idle_fill asked `unknown` while the projection holds {fact['states']} for "
                    f"{model} on {fact['machines_with_a_fact']} machine(s) now: #470's reading 2 — the "
                    f"fact is learnable, so the verdict was about a pair the row does not name or a "
                    f"claim that had expired, and the miss was avoidable in principle")
            else:
                hints.append(
                    f"idle_fill asked `unknown` and the projection still holds nothing anywhere for "
                    f"{model}: #470's reading 1 — the engine teaches the projection no residency, so "
                    f"the old miss cannot be priced, and an award order built on that read would be "
                    f"built on the same blindness")
        if projection["machines_with_no_claim"]:
            hints.append(
                f"{len(projection['machines_with_no_claim'])} machine(s) carry traffic but no "
                f"startability claim at all "
                f"({', '.join(projection['machines_with_no_claim'])[:200]}): residency is not being "
                f"learned on them")
        else:
            hints.append("every machine read carries at least one startability claim")
    return Check(
        spec="SPEC-Q1", title="one queue feeds every machine",
        ruling="One global queue feeding machines as slots free up (#386 ruling 1, built by #497).",
        how="count of #315's shared-backlog shadow verdicts: the award made, against the one a single "
            "fleet queue would have made",
        verdict=GAP if locality else MATCH,
        summary=(f"{locality} of {len(evaluated)} evaluated awards ({_share(locality, len(evaluated))}) "
                 f"carry a queue-shape verdict (`cross_server`/`idle_fill`) this dispatcher is not meant "
                 f"to write, and {locality_with_hold} of those rows carry a residency wait"
                 if locality else
                 f"all {len(evaluated)} evaluated awards are of a shape #497 can produce: "
                 f"{counts.get('same', 0)} `same`, {sum(order.values())} order disagreement(s)"),
        metrics=metrics,
        hints=hints,
    )


# --------------------------------------------------------------------------- SPEC-Q2
def check_start_or_wait(rows: list[Row]) -> Check:
    """SPEC-Q2: what the start-now order gives up on a machine that already holds the model.

    #314's rule answers *can this machine begin the request this instant* and never asks *what does
    beginning here cost*, so a box holding the model resident while it finishes someone else's turn
    always loses to an idle one. That is sound when the alternative is a model load — #312's premise —
    and unexamined when the alternative is **one turn**. #475 is the examination: on every admission
    that passed such a machine over, the row carries that machine's projected drain beside the expected
    cost of rebuilding this request's prompt on the machine that was chosen. Nothing is dispatched
    differently; the two figures are only recorded.

    Which side won is the column `warm_wait_verdict`, and the check counts it. The two figures are
    estimates whose errors run in **opposite** directions, so the share below is read as a direction and
    never as a price: the wait is #362's own `Retry-After` estimate read with the spared machine's own
    queue depth — it counts what is queued ahead and not the turn already running, so it is optimistic
    about waiting — and the rebuild is #165's one fleet-wide `conv_prefill_ms_per_kchar`, which #438
    measured 4.7× too cheap for one box, so it is optimistic about starting. `warm_wait_drain_measured`
    separates the two kinds of wait figure: `true` is that box's depth times its measured mean served
    time, `false` is #362's one-second floor, which is what a box with nobody queued ahead of it answers
    with. A ratio computed over floors is a ratio against the shortest wait the estimate may claim, so
    the measured and floor populations are reported apart, and the `wait-cheaper` count is a **lower
    bound** on how often waiting was the cheap side.

    `unpriced` is kept as its own class: a request the conversation instrument could not price (telemetry
    off, or a body that carried no chain) was still an admission that passed a warm machine over, and
    folding those rows into either verdict would make the share a number over a subset nobody chose.

    The ruling names no bound to compare against — #475's balance half is open, and it waits on #397's
    startability projection and #438's measured prefill rate — so a window that answers this is `info`,
    not `match`. The spared machine's **id** rides the ledger only: the admin listing publishes the four
    figures and not a second machine's identity, because the counterfactual machine is one the router
    deliberately did not use, and naming it would say something about sharing that the row's own
    `server_id` does not (#206). So the machine count appears on the ledger path and is absent on the
    API path, which is stated in the summary rather than left as a missing key.
    """
    traded = [r for r in rows if r.warm_wait_verdict]
    if not traded:
        return Check(
            spec="SPEC-Q2", title="waiting on a warm box, against starting on an idle one",
            ruling="never park a request another candidate could start now (#314); #475 ruled that what "
                   "that order costs on a resident-but-busy machine is measured before it is balanced.",
            how="count of #475's start-vs-wait shadow verdicts, each carrying the spared machine's "
                "projected drain and the rebuild price the chosen machine paid",
            verdict=NODATA,
            summary="no row in this window passed a warm machine over, so the trade was never offered",
            hints=["`warm_wait_shadow_enabled` is on by default — if the fleet has no rows at all the "
                   "build predates #475 or the switch was turned off",
                   "the shape this measures is narrow by design: a request had to be sent to a machine "
                   "that could start it while another one already held the model and was mid-turn"],
        )
    counts: dict[str, int] = {}
    for r in traded:
        counts[r.warm_wait_verdict] = counts.get(r.warm_wait_verdict, 0) + 1
    priced = [r for r in traded if r.warm_wait_cost_ms is not None]
    waited = sum(1 for r in traded if r.warm_wait_verdict == "wait-cheaper")
    measured = [r for r in traded if r.warm_wait_drain_measured]
    floored = [r for r in traded if r.warm_wait_drain_measured is False]
    spared = {r.warm_wait_spared_server_id for r in traded if r.warm_wait_spared_server_id is not None}
    metrics = {
        "rows_in_window": len(rows),
        "admissions_that_spared_a_warm_box": len(traded),
        "share_of_rows": _share(len(traded), len(rows)),
        "verdicts": counts,
        "wait_cheaper_share": _share(waited, len(priced)),
        "unpriced": counts.get("unpriced", 0),
        "drain_measured": len(measured),
        "drain_floor": len(floored),
        "waited_ms_measured_drain": _pct(measured, lambda r: r.warm_wait_ms),
        "waited_ms_floor_drain": _pct(floored, lambda r: r.warm_wait_ms),
        "rebuild_cost_ms": _pct(priced, lambda r: r.warm_wait_cost_ms),
    }
    if spared:
        metrics["machines_left_warm_and_idle"] = len(spared)
    hints: list[str] = []
    if not measured:
        hints.append("every wait figure here is #362's one-second floor, so `wait_cheaper_share` is "
                     "counting comparisons against the shortest wait the estimate may claim: read the "
                     "measured population before drawing anything from the ratio")
    if floored and measured:
        hints.append(f"{len(measured)} projection(s) against {len(floored)} floor(s): the ratio over the "
                     f"measured ones is the number worth baselining")
    if counts.get("unpriced") and not priced:
        hints.append("no row carried a rebuild price — `conv_telemetry_enabled` off, or no chain on the "
                     "request — so this window says nothing about which side was cheaper")
    if len(spared) > 1:
        hints.append(f"{len(spared)} machines were passed over while warm: this is how often the order "
                     f"left a resident box standing, which is the count #475's balance half needs")
    return Check(
        spec="SPEC-Q2", title="waiting on a warm box, against starting on an idle one",
        ruling="never park a request another candidate could start now (#314); #475 ruled that what that "
               "order costs on a resident-but-busy machine is measured before it is balanced, because "
               "both figures are estimates and #438/#397 have to become measurements first.",
        how="count of #475's start-vs-wait verdicts, with the spared machine's projected drain "
            "(#362's estimate) against the rebuild price #165's rate puts on the chosen machine",
        verdict=INFO,
        summary=(f"{len(traded)} of {len(rows)} rows passed a warm machine over: {waited} read "
                 f"`wait-cheaper`, {counts.get('start-cheaper', 0)} read `start-cheaper`, "
                 f"{counts.get('unpriced', 0)} could not be priced; {len(measured)} wait figure(s) are "
                 f"projections and {len(floored)} are the one-second floor"
                 + ("" if spared else "; the spared machines themselves are named on the ledger only")),
        metrics=metrics,
        hints=hints,
    )


# --------------------------------------------------------------------------- SPEC-R1
def _model_exposure(rows: list[Row]) -> dict[str, Any]:
    """How much of the fleet's line one asked-for model holds, and whether the read can say (#641).

    SPEC-R1's retirement of the per-machine cap said what replaces it for **exposure**: `config.py`'s
    `queue_global_depth` block reads *"The bound that replaces it for exposure is `queue_per_key_depth`
    below; what remains open is the per-model bound, which gets its own ticket and its own name."* That
    ticket is #641, and no gate anywhere reads a model's depth — so this is the instrument, not the
    gate. The number has to exist before a bound is worth arguing about, and #473's monopoly read is the
    precedent for measuring a shape the admission path does not enforce.

    Counted by **requested** name, for the reason that column was added to `Row`: a refusal at a depth
    bound resolved no machine, so `model_resolved` is NULL on exactly this population (#133's silence),
    and measuring exposure on the resolved name would drop every refusal out of its own denominator. The
    cost of that choice is not hidden here: a virtual profile is its own bucket, so a fleet whose traffic
    arrives under a profile measures the *profile's* line — which is the thing a caller can flood, and so
    the thing a per-model bound would have to bound. #641 is the ticket that rules which unit counts.

    `with_a_requested_model` is the denominator's health, and the number a reader must check before
    believing `top_model_share`. A router older than this read carries no requested name on the API path,
    and a share built from it would read as "no model dominates" when the truth is "this reader is blind" —
    the #66 discipline every other optional column in this file follows.
    """
    attributed = [r for r in rows if r.model_requested]
    by_model: dict[str, int] = {}
    for r in attributed:
        by_model[r.model_requested] = by_model.get(r.model_requested, 0) + 1
    top_model, top_count = max(by_model.items(), key=lambda kv: kv[1], default=(None, 0))
    return {
        "depth_refusals": len(rows),
        "with_a_requested_model": len(attributed),
        "models": len(by_model),
        "top_model": top_model,
        "top_model_refusals": top_count,
        # None, never 0: a window whose rows carry no model name did not measure a model taking 0 % of the
        # refusals, it measured nothing at all, and the two read the same way on a tablet if the second is
        # written as the first (#66). `_share` only answers None for an empty denominator, which is the
        # wrong denominator here — the refusals exist, the attribution does not.
        "top_model_share": _share(top_count, len(rows)) if top_model is not None else None,
    }


def _deepest_pair(rows: list[Row]) -> dict[str, Any]:
    """The most others ever standing for one machine and model together (#446's column, read for #641).

    No ledger column records a queue's length. A refusal row says a bound was reached and not how far
    past it the crowd was, and `queued` is a live counter that never survives into a row. The one place
    the admission path *did* write down a simultaneous depth is #446's `residency_pair_waiters`: the
    count of other callers standing for the same pair at the instant a hold was priced, taken while the
    queue was in front of it. That makes it the only direct depth figure the ledger has, and the closest
    witness to what #641's missing bound would have bounded.

    Attributed by **resolved** engine model, which is deliberately the opposite unit to
    `_model_exposure`: a residency pair is (machine, engine model), so a virtual profile that fans onto
    two machines has its depth split across them here. That is the unit a gate would have to count, and
    the two reads disagreeing about the unit is the finding, not a mistake to average away — it is why
    this returns the unit it counted.

    A fleet with residency switched off answers `rows_with_the_sample: 0`, which means "not measured",
    never "nobody queued": the sample is only taken on a hold, so this read is blind to exactly the
    machines #473's monopoly read was written for.
    """
    seen = [r for r in rows if r.residency_pair_waiters]
    if not seen:
        return {"rows_with_the_sample": 0}
    deepest = max(seen, key=lambda r: r.residency_pair_waiters)
    return {
        "rows_with_the_sample": len(seen),
        "deepest_pair_others": int(deepest.residency_pair_waiters),
        "deepest_pair_model": deepest.model_resolved,
        "deepest_pair_median_others": round(statistics.median(
            [r.residency_pair_waiters for r in seen]), 1),
    }


def check_refusals(rows: list[Row]) -> Check:
    """SPEC-R1: a caller should be turned away only when an admitted bound is reached.

    Ruled 2026-11-25 (#386 comment 14113, ruling 6) and **built 2026-11-27** (#393 comment 14939):
    the per-machine cap `queue_per_server_factor × max_concurrent` is retired, so this check no longer
    treats a `queue_full` refusal as evidence against the ruling. Two bounds answer admission now —
    `queue_global_depth` for the fleet's line, and #342's `queue_per_key_depth` for how much of it one
    credential may hold — and both are the depth the ruling accepts. What is still worth watching is
    **which class refuses and how often**, because the ruling's first sentence is "refusals are rare":
    a window where `queue_full` dominates is a fleet at its depth, and a window where
    `queue_timeout` dominates is callers waiting out patience, which are different operator problems
    even though neither contradicts SPEC-R1 any more.
    """
    refusals = [r for r in rows if r.status >= 400]
    if not refusals:
        return Check(
            spec="SPEC-R1", title="only an admitted bound refuses",
            ruling="the fleet depth and the per-key depth are the knobs; a machine's own queue depth "
                   "is not a fleet-wide refusal rule (#386 ruling 6, built #393 comment 14939).",
            how="refusals grouped by error_class", verdict=INFO,
            summary="no refusals in the window — nothing to posture against",
        )
    by_class: dict[str, int] = {}
    for r in refusals:
        key = r.error_class or "unclassified"
        by_class[key] = by_class.get(key, 0) + 1
    depth_refusals = [r for r in refusals if r.error_class == "queue_full"]
    timeout_refusals = [r for r in refusals if r.error_class == "queue_timeout"]
    # #341's note names which hosts admission ruled out and under which rule. Since the retirement a
    # `queue_full` in that note means the *fleet* bound or #342's per-key bound answered while the
    # request was walking candidates — it no longer says anything about one machine's line.
    noted = sum(1 for r in refusals if r.admission_note and "queue_full" in r.admission_note)
    exposure = _model_exposure(depth_refusals)
    deepest = _deepest_pair(rows)
    # #642: the two bounds behind that one class, now readable on the row. `queue_full` alone cannot say
    # whether the fleet is out of slots or one credential is holding its own share of the line, and the
    # operator's fix differs completely — so the guard reports the split rather than the merged count,
    # with `unrecorded` kept visible because a window that mixes builds is a measurement about the
    # instrument, not about the fleet (#66).
    fleet_bound = sum(1 for r in depth_refusals if r.queue_bound == "fleet")
    key_bound = sum(1 for r in depth_refusals if r.queue_bound == "per_key")
    bound_unrecorded = len(depth_refusals) - fleet_bound - key_bound
    metrics = {
        "refusals": len(refusals),
        "by_error_class": by_class,
        "queue_full_at_a_depth_bound": len(depth_refusals),
        "queue_full_fleet_bound": fleet_bound,
        "queue_full_per_key_bound": key_bound,
        "queue_full_bound_unrecorded": bound_unrecorded,
        "queue_full_share": _share(len(depth_refusals), len(refusals)),
        "queue_timeout": len(timeout_refusals),
        "rows_naming_a_depth_refusal": noted,
        "waited_ms_on_depth_refusal": _pct(depth_refusals, lambda r: r.waited_ms),
        # #641: the exposure the two admitted bounds do not bound. Read-only, and reported whatever the
        # posture is, because the ruling that would set a bound has not arrived and the number is the
        # only thing that can arrive first.
        "model_exposure_on_depth_refusal": exposure,
        "deepest_pair_as_residency_saw_it": deepest,
    }
    # MATCH is the shipped posture, not a claim about this window: the mechanism the ruling objected to
    # is gone, so no number read out of the ledger can put it back. A non-trivial refusal rate is
    # still worth an operator's eye, so it is said out loud rather than coloured as a gap.
    return Check(
        spec="SPEC-R1", title="only an admitted bound refuses",
        ruling="the fleet depth and the per-key depth are the knobs; a machine's own queue depth is "
               "not a fleet-wide refusal rule (#386 ruling 6, built #393 comment 14939).",
        how="refusals by error_class: `queue_full` is a depth bound answering and `RequestLog.queue_bound` "
            "says which one (`fleet` / `per_key`, #642), `queue_timeout` is the patience bound answering",
        verdict=MATCH,
        summary=(f"{len(refusals)} refusals, {len(depth_refusals)} at a depth bound and "
                 f"{len(timeout_refusals)} at the patience bound; the per-machine cap that once "
                 f"answered here is retired"
                 # #642: which of the two surviving bounds answered, on the same line the operator
                 # already reads. Before this the depth number was one figure for two rules, so a window
                 # refusing on one hammering key read as a fleet out of slots — and the remedy printed
                 # next to it ("add capacity") was the wrong one.
                 + (f"; of those depth refusals, {fleet_bound} were the fleet's own line and "
                    f"{key_bound} one credential's share of it"
                    + (f" ({bound_unrecorded} written by a router that did not record which)"
                       if bound_unrecorded else "")
                    if fleet_bound or key_bound else "")
                 # #641: and then the question the two surviving bounds do not answer. Said on the same
                 # line the operator already reads, because an instrument nobody sees is the same as no
                 # instrument, and this one exists to make #641's ruling an easy call rather than a
                 # speculative one.
                 + (f". Nothing bounds one model's share of those {len(depth_refusals)}: "
                    f"{exposure['top_model']} took {exposure['top_model_refusals']} "
                    f"({exposure['top_model_share'] * 100:.1f} %) of them across "
                    f"{exposure['models']} model(s) that were refused at all"
                    if exposure["top_model"] is not None else
                    ". No depth refusal in this window carried a model name the guard could read, so "
                      "the per-model exposure this file cannot yet measure stays unmeasured")
                 + (f"; the deepest residency-sized crowd for one pair was "
                    f"{deepest['deepest_pair_others']} other caller(s) standing for {deepest['deepest_pair_model']}"
                    if deepest["rows_with_the_sample"] else "")),
        metrics=metrics,
        hints=([f"{by_class} by class"] if len(by_class) > 1 else [])
              + (["#641: no bound counts one model's waiting depth — `queue_global_depth` is the whole "
                  "fleet's line and `queue_per_key_depth` one credential's share of it, so one warm "
                  "model's crowd spends the fleet bound and every other model's traffic is refused "
                  "beside it. The share above is what that unbounded exposure measured this window; "
                  "whether it should be bounded, and per model fleet-wide or per model-on-machine "
                  "(the unit #473 measures and SPEC-R1 retired as a cap), is the ruling #641 asks for"
                  if depth_refusals else []]),
    )


# --------------------------------------------------------------------------- SPEC-F4
def _row_rank(row: Row) -> int:
    """The ladder rank the row's own traffic carried, from the two priority columns.

    Keyless rows (#208) record neither priority, and their rank is the keyless tier whatever the
    client asked for — which is the same computation `priority_rank` makes at admission, so the guard
    and the dispatcher cannot disagree about who was higher. `ladder_band` is imported from the module
    that defines the rung boundary for the same reason.
    """
    key = None
    if row.key_priority:
        try:
            key = KeyPriority(row.key_priority)
        except ValueError:
            return ANONYMOUS_RANK
    try:
        requested = KeyPriority(row.request_priority) if row.request_priority else KeyPriority.medium
    except ValueError:
        requested = KeyPriority.medium
    return priority_rank(key, requested)


def _displacement_switch(knobs: dict[str, Any]) -> tuple[bool | None, str]:
    """Whether #513's displacement mechanism is switched on, and **where that answer came from** (#528).

    SPEC-F4's no-data verdict is three different situations wearing one face, and only the router says
    which: an older build writes none of the columns, a build with the switch off records nothing, and a
    build with the switch on records nothing only because no arrival reached the depth against a waiter it
    outranked. The first two mean the mechanism is not running, the third means it is running and idle —
    and the hint that used to be printed for all three told the reader the switch was off. Same shape as
    `_slice_knobs` and `_lease_knobs`: ask the router, and name where the number came from. `None` is the
    honest answer when the read does not carry the setting.
    """
    raw = knobs.get("queue_displacement_enabled")
    if raw is None:
        return None, "`queue_displacement_enabled` is not on this read (a router older than #513)"
    return bool(raw), "the router's own `queue_displacement_enabled`"


def check_displacement(rows: list[Row], knobs: dict[str, Any]) -> Check:
    """SPEC-F4: a full queue refuses the *weakest*, and who is displaced keeps waiting.

    Ruled 2026-11-29 (#513): at `queue_global_depth`, an arrival that strictly outranks the weakest
    waiter on that machine's line takes its place, and that waiter goes back to the tail rather than
    being refused. What this measures is the two claims the ruling makes about the trade — that it ran
    **down** the ladder, and that the victim was **re-queued and not refused** — because both are
    facts a live fleet records and no simulated run can stand in for: the bound is only reached under
    real offered load.

    The band comparison is the checkable half of "down the ladder". A victim in the upper band and an
    arrival in the low tier is the shape the ruling forbids (a low-rank arrival pushing urgent
    traffic), and it is decidable from the two ranks alone. A same-band push is *not* automatically a
    violation: #386 ruling 2 puts an owner's Medium above a stranger's High, so the arrival's rank can
    be numerically worse and the push still be ruled — which is why the rank comparison is reported as
    a population and only the band crossing, and a victim refused out of the queue, are gaps. The
    ownership relation at the instant of the push is not on the row (`caller_is_owner` names the
    relation to the row's *resolved* server, and under #497 a waiter can be granted elsewhere), so the
    guard does not claim what it cannot see.

    The switch state is read from the router (#528) because an empty count has three causes and the
    ledger cannot tell them apart: a build older than #513 that writes none of the columns, a build with
    `queue_displacement_enabled` off, and a build with it on whose fleet never reached the depth bound
    against a waiter it outranked. The first two are a mechanism that is not running; the third is the
    mechanism idle. Saying the wrong one invites the reader to switch a knob that is already switched on.
    """
    enabled, switch_source = _displacement_switch(knobs)
    carrying = [r for r in rows if r.queue_displacements is not None
                or r.queue_times_displaced is not None]
    if not carrying:
        refused_at_depth = sum(1 for r in rows
                               if r.status >= 400 and r.error_class == "queue_full")
        hints = ["a router older than #513 writes none of these columns, so this is also what an "
                 "older build looks like"]
        if enabled is None:
            hints.append(
                f"{switch_source}: this run cannot tell a disabled mechanism from an idle fleet, so "
                "read the setting on the router before acting on this verdict (#528)")
        elif enabled:
            hints.append(
                "`queue_displacement_enabled` is **on** here: with the columns being written and no row "
                "carrying a count, this fleet never answered at the depth bound against a waiter it "
                "outranked — the mechanism is idle, not disabled (#528)")
        else:
            hints.append(
                "`queue_displacement_enabled` is **off** here: the mechanism records nothing, so an "
                "empty count is the switch rather than an idle fleet")
        hints.append("the bound is only reached under load — run a `scripts/loadtest stress` pass above "
                     "the fleet's summed `max_concurrent` to make the fleet answer at the depth")
        return Check(
            spec="SPEC-F4", title="a full queue refuses the weakest, who keeps waiting",
            ruling="a higher-ranked arrival displaces the lowest-ranked waiter in its line; the "
                   "displaced waiter is re-queued to the tail, never refused, and bounded by the "
                   "patience it has already paid (#513).",
            how="rows carrying `queue_displacements` / `queue_times_displaced` / "
                "`queue_pushed_by_rank`, their terminal refusal class, and the band of the rank "
                "that pushed versus the band of the rank that was pushed",
            verdict=NODATA,
            summary=("no row in this window carries a displacement count"
                     + (f", and {refused_at_depth} refusal(s) did reach the depth bound"
                        if refused_at_depth else ", and no refusal reached the depth bound either")),
            metrics={"displacement_enabled": enabled, "switch_source": switch_source},
            hints=hints,
        )

    pushed = [r for r in rows if (r.queue_times_displaced or 0) > 0]
    pushers = [r for r in rows if (r.queue_displacements or 0) > 0]
    total_pushes = sum(r.queue_times_displaced or 0 for r in pushed)
    max_pushes = max((r.queue_times_displaced or 0) for r in pushed) if pushed else 0
    terminal: dict[str, int] = {}
    for r in pushed:
        label = f"{r.status}/{r.error_class or 'served'}"
        terminal[label] = terminal.get(label, 0) + 1
    # The two forbidden shapes, both decidable from one row.
    band_crossings = [r for r in pushed
                      if r.queue_pushed_by_rank is not None
                      and ladder_band(_row_rank(r)) < ladder_band(r.queue_pushed_by_rank)]
    refused_out_of_the_queue = [r for r in pushed if r.error_class == "queue_full"]
    ranks: dict[str, int] = {}
    for r in pushed:
        if r.queue_pushed_by_rank is None:
            continue
        label = f"by_rank_{r.queue_pushed_by_rank}"
        ranks[label] = ranks.get(label, 0) + 1
    down_ladder = sum(1 for r in pushed
                      if r.queue_pushed_by_rank is not None
                      and r.queue_pushed_by_rank < _row_rank(r))
    metrics = {
        "rows_carrying_the_counts": len(carrying),
        "admissions_that_took_a_place": len(pushers),
        "waiters_pushed": len(pushed),
        "pushes_recorded": total_pushes,
        "max_pushes_one_caller": max_pushes,
        "pushes_ranked_below_the_pushed": down_ladder,
        "pushes_by_arrival_rank": ranks,
        "pushed_then": terminal,
        "waited_ms_pushed": _pct(pushed, lambda r: r.waited_ms),
        "waited_ms_queued_but_never_pushed": _pct(
            [r for r in rows if r.queue_wait_ms and not (r.queue_times_displaced or 0)],
            lambda r: r.waited_ms),
        "violations_low_tier_pushing_upper_band": len(band_crossings),
        "violations_displaced_then_refused_queue_full": len(refused_out_of_the_queue),
        "displacement_enabled": enabled, "switch_source": switch_source,
    }
    if band_crossings or refused_out_of_the_queue:
        return Check(
            spec="SPEC-F4", title="a full queue refuses the weakest, who keeps waiting",
            ruling="a higher-ranked arrival displaces the lowest-ranked waiter in its line; the "
                   "displaced waiter is re-queued to the tail, never refused, and bounded by the "
                   "patience it has already paid (#513).",
            how="the pushed row's own rank against the rank that pushed it, and the class of the "
                "refusal that ended its wait",
            verdict=GAP,
            summary=(f"{len(band_crossings)} push(es) came from traffic in a lower band than the "
                     f"waiter it pushed, and {len(refused_out_of_the_queue)} pushed waiter(s) ended "
                     f"refused with `queue_full` — either is the mechanism taking a place from "
                     f"traffic it does not outrank, or refusing a waiter the ruling says must keep "
                     f"waiting"),
            metrics=metrics,
            hints=["a `queue_full` on a pushed row means the victim was refused rather than "
                   "re-queued, which the ruling forbids outright",
                   "a band crossing means low-tier traffic pushed upper-tier traffic; the ladder "
                   "never allows that direction"],
        )
    if not pushed and not pushers:
        return Check(
            spec="SPEC-F4", title="a full queue refuses the weakest, who keeps waiting",
            ruling="a higher-ranked arrival displaces the lowest-ranked waiter in its line; the "
                   "displaced waiter is re-queued to the tail, never refused, and bounded by the "
                   "patience it has already paid (#513).",
            how="rows carrying the three counts, which this build writes as NULL when nothing moved",
            verdict=INFO,
            summary=("the build records displacement and nothing was displaced: no admission in this "
                     "window arrived at the depth bound against a waiter it outranked"),
            metrics=metrics,
            hints=["NULL on every row means 'not asked', not 'asked and refused nobody' (#66)",
                   (f"the switch is on here ({switch_source}), so the fleet has simply never been "
                    "driven to the bound: drive `scripts/loadtest stress` above its summed "
                    "`max_concurrent` to make the fleet answer at it"
                    if enabled else
                    "to make the fleet answer at the bound, drive `scripts/loadtest stress` above its "
                    "summed `max_concurrent` with `queue_displacement_enabled` on")],
        )
    return Check(
        spec="SPEC-F4", title="a full queue refuses the weakest, who keeps waiting",
        ruling="a higher-ranked arrival displaces the lowest-ranked waiter in its line; the "
               "displaced waiter is re-queued to the tail, never refused, and bounded by the "
               "patience it has already paid (#513).",
        how=f"{len(pushed)} waiter(s) pushed {total_pushes} time(s) by {len(pushers)} admission(s); "
            "the rank that pushed against the rank that was pushed, and the class of the refusal "
            "that ended each pushed wait",
        verdict=MATCH,
        summary=(f"{total_pushes} displacement(s) across {len(pushed)} waiter(s), max "
                 f"{max_pushes} for one caller, all from traffic the ladder ranks above the waiter it "
                 f"pushed; no displaced waiter was refused out of the queue"),
        metrics=metrics,
        hints=[f"terminal state of the pushed: {terminal}",
               "a pushed waiter's patience clock is not restarted, so many pushes on one caller ends "
               "in `queue_timeout`: that is the bound working, not a gap"
               if max_pushes > 1 else "no caller was pushed more than once in this window"],
    )


# #609's truncation tail, as `proxy/admission.AdmissionTrace.ids_for` writes it: `(+4 more)`. Read as a
# pattern rather than by splitting on spaces, because the tail is two tokens and a reader that walked the
# list piece-by-piece would report the word `more)` as an unreadable server id.
_HOP_TAIL_RE = re.compile(r"\(\+(\d+)\s+more\)")


def _hop_ids(value: str | None) -> tuple[list[int], int] | None:
    """Parse #609's `server_id` list into ids, plus how many the bound truncated away.

    ``None`` when the column says nothing at all — which is the column's own "no hop happened, or a
    router that did not record one" (#66), not an empty list. A leftover piece that is not an id is
    reported as such by the caller rather than dropped: an id this script cannot read is a gap in the
    record, not noise.
    """
    if not value:
        return None
    dropped = sum(int(m) for m in _HOP_TAIL_RE.findall(value))
    ids: list[int] = []
    for piece in _HOP_TAIL_RE.sub(" ", value).split():
        if piece.isdigit():
            ids.append(int(piece))
        else:
            return ([], -1)  # unparseable: the caller reports it as a gap
    return (ids, dropped)


def check_queue_full_hops(rows: list[Row]) -> Check:
    """SPEC-Q2's fall-through (#314): a request a hop saved, and the machine it hopped past (#609).

    #314 rules that a full queue is a hop rather than an answer, and #341 gave the *refusal* its note. The
    request the hop **saved** recorded nothing: `proxy/router.py` read `queue_full_skipped` only on the
    terminal path, and a served row carries no admission note, so its row was identical to one that never
    tried the full machine. #609 added `requestlog.queue_full_skipped_ids`, and this is the read that
    column exists for — the hop rate, and which machines callers are being refused at while the fleet
    serves them elsewhere.

    Three readings, and the first two are not the same fact: a window with no `queue_full` anywhere had a
    fleet that never filled; a window whose refusals name `queue_full` while no served row does is a router
    that predates #609, or a fleet whose every hop ended in *every* candidate being full. The column's
    presence on at least one row is what separates them, so the refusals' own notes are read alongside it.

    What this cannot measure is stated rather than guessed at: `queue_wait_ms` on a hop row is the wait at
    the machine that **took** the request, so the failed admission at the other machine has no price on the
    row. Whether a hop costs the caller anything is #609's open half, and no reading here pretends to know.

    Since #876 a hop id does not necessarily mean the machine named *refused*. The park-point fall-through
    steps past a machine that had no slot without ever being refused by it, and records it in the same
    column because it is the same operator fact — this box was full when I arrived, and the fleet served me
    elsewhere. So read `hops_total` as "machines stepped past at a full queue", of which
    `all_full_refusals` is the part that ended in a `queue_full`. Both kinds honour the one hard rule this
    check asserts: the machine a row names is never the machine that served it.
    """
    served = [r for r in rows if r.status < 400 and r.server_id is not None]
    hop_rows = [r for r in served if r.queue_full_skipped_ids]
    malformed = [r for r in hop_rows if _hop_ids(r.queue_full_skipped_ids) is None
                 or _hop_ids(r.queue_full_skipped_ids)[1] < 0]
    named: dict[int, int] = {}
    truncations = 0
    self_named: list[Row] = []
    for r in hop_rows:
        parsed = _hop_ids(r.queue_full_skipped_ids)
        if parsed is None or parsed[1] < 0:
            continue
        ids, dropped = parsed
        truncations += dropped
        for sid in ids:
            named[sid] = named.get(sid, 0) + 1
            if sid == r.server_id:
                self_named.append(r)
    all_full = [r for r in rows
                if r.error_class == "queue_full" and r.admission_note
                and "queue_full" in r.admission_note]
    total_hops = sum(named.values()) + truncations

    if malformed:
        return Check(
            spec="SPEC-Q2", title="the hop past a full queue is countable",
            ruling="a `queue_full` at one candidate is a hop to the next, not an answer; the request it "
                   "saved names the machine it skipped (#314, recorded by #609).",
            how="parsing `requestlog.queue_full_skipped_ids` on every served row in the window",
            verdict=GAP,
            summary=(f"{len(malformed)} served row(s) carry a `queue_full_skipped_ids` value this guard "
                     "cannot read as `server_id`s — the record itself is broken, so no hop figure below "
                     "is trustworthy"),
            metrics={"malformed_rows": len(malformed),
                     "samples": [{"id": r.id, "value": r.queue_full_skipped_ids}
                                 for r in malformed[:3]]},
            hints=["the column is written by `proxy/admission.AdmissionTrace.ids_for`; a value that is "
                   "neither ids nor the `(+N more)` tail is a bug in the writer, not in this reader"],
        )

    metrics = {
        "served_rows": len(served),
        "hop_rows": len(hop_rows),
        "hops_total": total_hops,
        "hops_truncated": truncations,
        "all_full_refusals": len(all_full),
        "hop_rate_pct": round(100 * len(hop_rows) / len(served), 2) if served else 0.0,
        "skipped_by_machine": [{"server_id": sid, "hops": n}
                               for sid, n in sorted(named.items(), key=lambda kv: (-kv[1], kv[0]))][:10],
    }
    ruling = ("a `queue_full` at one candidate is a hop to the next, not an answer; the request it saved "
              "names the machine it skipped (#314, recorded by #609).")
    if self_named:
        return Check(
            spec="SPEC-Q2", title="the hop past a full queue is countable",
            ruling=ruling,
            how="the ids on each hop row, compared with that row's own `server_id`",
            verdict=GAP,
            summary=(f"{len(self_named)} row(s) name a machine as hopped past that is also the machine "
                     "that served them — #314 walks *past* the candidate it refused, so a row cannot "
                     "honestly say both"),
            metrics=metrics,
            hints=[f"read row {r.id}: server_id={r.server_id} skipped={r.queue_full_skipped_ids}"
                   for r in self_named[:3]],
        )
    if not hop_rows and not all_full:
        return Check(
            spec="SPEC-Q2", title="the hop past a full queue is countable",
            ruling=ruling,
            how="served rows carrying `queue_full_skipped_ids`, and refusal notes naming `queue_full`",
            verdict=NODATA,
            summary=("no served row in this window hopped, and no refusal was caused by a full queue "
                     "either: this fleet never answered `queue_full`, so #314's hop had nothing to do"),
            metrics=metrics,
            hints=["a `scripts/loadtest stress` run with `--concurrency` above the fleet's summed "
                   "`max_concurrent` is what makes a fleet answer at a full queue",
                   "a router older than #609 writes no such column, so this is also what an older build "
                   "looks like — read `GET /admin/api/v1/version` (#605) before believing either reading"],
        )
    if not hop_rows:
        return Check(
            spec="SPEC-Q2", title="the hop past a full queue is countable",
            ruling=ruling,
            how="served rows carrying `queue_full_skipped_ids`, and refusal notes naming `queue_full`",
            verdict=NODATA,
            summary=(f"{len(all_full)} refusal(s) name a full queue in their admission note, and no "
                     "served row in this window carries a hop — every full queue this window met ended "
                     "with every candidate full, or the router predates #609's column"),
            metrics=metrics,
            hints=["a refusal whose note names `queue_full` is #314 running out of candidates, which is "
                   "the same mechanism this column counts on the rows that survived it",
                   "the two readings are separable only from the build, which `GET /admin/api/v1/version` "
                   "does not yet identify (#605)"],
        )
    busiest = max(named.values()) if named else 0
    return Check(
        spec="SPEC-Q2", title="the hop past a full queue is countable",
        ruling=ruling,
        how=f"{len(hop_rows)} of {len(served)} served row(s) name a machine they were refused at and "
            "walked past; the ids are grouped per machine and compared with each row's own `server_id`",
        verdict=MATCH,
        summary=(f"{total_hops} hop(s) across {len(hop_rows)} served row(s) — "
                 f"{metrics['hop_rate_pct']} % of served traffic was refused at one machine and admitted "
                 f"by another; {len(all_full)} refusal(s) ended with every candidate full"),
        metrics=metrics,
        hints=[f"the machine callers are refused at most often is server {max(named, key=lambda s: named[s])} "
               f"({busiest} hop(s)) — that machine's capacity, not its health, is what the fleet is routing "
               "around" if named else "no machine named",
               "a hop row's `queue_wait_ms` is the wait at the machine that **took** the request: what a "
               "hop costs the caller is still unmeasured (#609)",
               (f"{truncations} hop(s) were beyond the column's `(+N more)` bound — the machines behind "
                "them are named only in the router's log line" if truncations else
                "no hop list in this window hit the column's bound")],
    )


# --------------------------------------------------------------------------- SPEC-P1
def check_priority(rows: list[Row], meta: dict[int, dict[str, Any]]) -> Check:
    """SPEC-P1: ownership should lift a request one rung and no further.

    The ruling has an instrument of its own, and it is the pair #315 books on every award it
    evaluated: the row that took the slot, and the rival a plain-rank queue would have preferred
    (`backlog_alt_rank`). Read together they answer the ruling award by award — an owner awarded ahead
    of a rival **inside its own band** is exactly what #386 ruling 2 asked for, and an owner awarded
    ahead of a rival in a **better** band is the one thing it forbids. That comparison is the verdict
    now (#801).

    Before it, the check decided `gap` or `match` from the median wait of two cohorts. Owners on the
    bottom tier and strangers on the top one arrive at different machines at different moments, so a
    cohort that is mostly admitted straight away has a median of 0 ms and the comparison becomes a
    reading of traffic shape. On `router.example`'s 48 h read the medians were 0 ms against 2,694 ms and the
    guard reported the ladder not holding, while the same fleet's verdict column showed the owner rung
    deciding 453 awards with only three of them naming a rival in a better band. #622 had already made
    this argument for SPEC-F2 and given that check a `MIN_QUEUED_PER_TIER` floor; the wait figures stay
    here as the context they really are, measured on the **queue** wait rather than `waited_ms` — a
    residency hold is not the ladder's decision (#570) — and only where both cohorts actually queued.

    One caveat the summary carries rather than hides: `owner_pass` comes from `_pick_reason`, which
    reports that the winner **is** the machine's owner, not that the owner rung was decisive (#405). A
    crossing award is therefore a question about that one dispatch, and the capability screens the pop
    applies and the counterfactual does not (#98's in-flight order, #103's probe window, #473's stand)
    are the other candidates for how it won.
    """
    owner_pass = [r for r in rows if r.backlog_verdict == "owner_pass"]
    known_owner = [r for r in rows if r.caller_is_owner is not None]
    evaluated = [r for r in rows if r.backlog_verdict]
    # A zero count is only evidence when the instrument was running: with the shared-backlog shadow
    # off there are no `owner_pass` verdicts to find, and reporting "no award was decided by the
    # owner pass" as a match would credit the fleet with behaviour it never measured.
    if not evaluated and not known_owner:
        return Check(
            spec="SPEC-P1", title="ownership lifts one tier, no further",
            ruling="Owner High > Owner Medium > Other High > Other Medium > Owner Low > Other Low "
                   "(#386 ruling 2, superseding §11 and #393).",
            how="the award's own pair — `backlog_verdict=owner_pass` beside `backlog_alt_rank` — read "
                "band against band, with queued waits by tier and ownership as context",
            verdict=NODATA, summary="no owner-pass verdicts and no row resolving an owner",
            hints=["a router older than #471 answers the requests read without `caller_is_owner`",
                   "turn on `backlog_shadow_enabled` to see the owner-pass verdicts",
                   "a window of keyless traffic (#208) resolves no owner either way"],
        )

    # The award-level read: an owner award whose row says what the counterfactual preferred. A row
    # without the rival's rank is not a clean award — it is one this check cannot classify, and
    # counting it as "no crossing" would turn a missing column into a finding of compliance (#66).
    classifiable = [r for r in owner_pass if r.backlog_alt_rank is not None and r.key_priority]
    crossings = [r for r in classifiable
                 if ladder_band(r.backlog_alt_rank) < ladder_band(_row_rank(r))]

    # The wait half, kept as context on the population that was ranked at all: attempts that met a
    # queue, measured on the queue wait, and compared only when each cohort is thick enough (#622).
    queued = [r for r in rows if r.key_priority and (r.queue_wait_ms or 0) > 0]
    owner_low = [r for r in queued if r.caller_is_owner and r.key_priority == "low"]
    other_high = [r for r in queued if r.caller_is_owner is False and r.key_priority == "high"]
    cohort: dict[str, Any] | None = None
    if len(owner_low) >= MIN_QUEUED_PER_TIER and len(other_high) >= MIN_QUEUED_PER_TIER:
        cohort = {
            "owner_low_queued": _pct(owner_low, lambda r: r.queue_wait_ms),
            "other_high_queued": _pct(other_high, lambda r: r.queue_wait_ms),
            "stranger_high_waits_longer": (
                statistics.median([r.queue_wait_ms for r in other_high])
                > statistics.median([r.queue_wait_ms for r in owner_low])),
        }
    else:
        cohort = {"owner_low_queued_n": len(owner_low), "other_high_queued_n": len(other_high),
                  "comparable": False,
                  "why": f"each cohort needs {MIN_QUEUED_PER_TIER} attempts that actually queued (#622)"}

    metrics = {
        "owner_pass_verdicts": len(owner_pass),
        "owner_pass_share_of_evaluated": _share(
            len(owner_pass), sum(1 for r in rows if r.backlog_verdict)) or 0,
        "owner_awards_with_rival_rank": len(classifiable),
        "owner_awards_ahead_of_a_better_band": len(crossings),
        "crossing_rows": [{"id": r.id, "server_id": r.server_id, "model": r.model_resolved,
                           "rank": _row_rank(r), "alt_rank": r.backlog_alt_rank,
                           "alt_model": r.backlog_alt_model,
                           "alt_startable": r.backlog_alt_startable} for r in crossings[:10]],
        "queued_cohort_comparison": cohort,
        "waited_ms_owner": _pct([r for r in known_owner if r.caller_is_owner], lambda r: r.waited_ms)
        if known_owner else None,
        "waited_ms_other": _pct([r for r in known_owner if r.caller_is_owner is False],
                                lambda r: r.waited_ms) if known_owner else None,
    }

    hints = []
    if crossings:
        hints.append(
            f"{len(crossings)} award(s) handed the slot to the machine's owner while a rival in a "
            f"better band was waiting: rows {', '.join(str(r.id) for r in crossings[:10])}. "
            "`owner_pass` names the winner's account, not the decisive branch (#405), so read the "
            "capability screens the pop applies (#98's in-flight order, #103's probe window, #473's "
            "stand) before reading it as a lift across a rung")
    elif classifiable:
        hints.append("no owner award in this window was handed a slot ahead of a rival in a better "
                     "band; the queued-wait figures beside it are traffic shape, not the ruling (#801)")
    elif owner_pass:
        hints.append("the owner awards in this window carry no `backlog_alt_rank`, so the award-level "
                     "read could not run — a router older than #315, or a build that stopped writing "
                     "the rival's rank")
    elif evaluated:
        hints.append(f"the shared-backlog shadow evaluated {len(evaluated)} award(s) and none was "
                     "decided by the owner rung: the instrument ran and the rule never had a chance to "
                     "bite, which is neither a violation nor a finding of health")
    else:
        hints.append("turn on `backlog_shadow_enabled` to see the awards the owner rung decided")
    if not rows or not any(r.key_priority for r in rows):
        hints.append("tier columns are not on the requests read, so the queued-wait context has no "
                     "tiers to group by (#471)")

    verdict = GAP if crossings else NODATA if (owner_pass and not classifiable) else MATCH
    return Check(
        spec="SPEC-P1", title="ownership lifts one tier, no further",
        ruling="Owner High > Owner Medium > Other High > Other Medium > Owner Low > Other Low "
               "(#386 ruling 2, shipped as `ServerScheduler._ladder_order` by #494).",
        how="the pair #315 books on each award it evaluated — `owner_pass` beside `backlog_alt_rank` — "
            "compared band against band, with queued waits by tier and ownership as context (#801)",
        verdict=verdict,
        # Each shape says what was measured and what was not. Printing a wait figure where the award
        # pair could not run reads like a finding about the ladder, and reporting "no crossings" where
        # the column is missing reports an absent column as compliance.
        summary=(
            f"{len(crossings)} of {len(classifiable)} owner-rung award(s) took the slot ahead of a "
            f"rival in a better band ({_row_rank(crossings[0])} vs alt {crossings[0].backlog_alt_rank} "
            f"on row {crossings[0].id})"
            if crossings else
            f"all {len(classifiable)} owner-rung award(s) lifted inside their own band, as the ruling "
            f"bounds it ({len(owner_pass)} owner verdicts among {len(evaluated)} awards evaluated)"
            if classifiable else
            f"{len(owner_pass)} owner-rung award(s) recorded and none carries the rival's rank, so the "
            f"award-level read could not run"
            if owner_pass else
            f"no award in the window was decided by the owner rung ({len(evaluated)} awards were "
            f"evaluated by the shared-backlog shadow, so the instrument was running)"
            if evaluated else
            "the shared-backlog shadow evaluated no award in this window, so there is no award-level "
            "read of the ladder here"),
        metrics=metrics, hints=hints,
    )


# --------------------------------------------------------------------------- SPEC-M1 / SPEC-M4
def _lease_ruling(lease_s: float, release_s: float) -> str:
    """#478's ruling as the guard states it, with the numbers this run measured against."""
    return (f"A model is loaded for {lease_s:.0f} s, and can be yielded early after {release_s:.0f} s "
            f"of nobody asking (#478); a one-model box runs a slice and drains it (#386 ruling 4); "
            f"ping-pong is prevented, not recorded (SPEC-M4).")


def _lease_knobs(knobs: dict[str, Any], *, lease_s: float,
                 release_s: float) -> tuple[float, float, str, str]:
    """The lease to measure against, and **where each half came from** (#478).

    #478 made both ruling numbers settings, so a router that publishes them is measured against what it
    actually enforces; what the reader could not see is labelled as assumed, as in `_slice_knobs`. The
    distinction matters more here than anywhere else in this file: a build that predates #478 has the
    grace and **no ceiling over it** (#400), so a residence it never re-loaded is not evidence that a
    180 s bound held. A router reporting the retired `model_swap_quiet_period_s` rather than
    `model_lease_idle_release_s` says which build it is, which is why the old name is read.
    """
    lease_knob = knobs.get("model_lease_s")
    release_knob = knobs.get("model_lease_idle_release_s")
    quiet_knob = knobs.get("model_swap_quiet_period_s")
    lease = float(lease_knob) if lease_knob is not None else lease_s
    release = float(release_knob if release_knob is not None else quiet_knob if quiet_knob is not None
                    else release_s)
    lease_source = (f"the router's own `model_lease_s` ({lease:.0f} s)" if lease_knob is not None
                    else f"the ruled {lease:.0f} s (#478): this reader cannot see a `model_lease_s`, so "
                         "the build is either pre-#478, where nothing bounded a residence at all, or an "
                         "untuned default one whose overrides this path does not read")
    if release_knob is not None:
        release_source = (f"the router's own `model_lease_idle_release_s` ({release:.0f} s), the "
                          f"grace #478 bounds with the {lease:.0f} s lease above it")
    elif quiet_knob is not None:
        release_source = (f"the retired `model_swap_quiet_period_s` ({release:.0f} s): this is a "
                          "pre-#478 build's grace (#400), which restarted on every served turn and had "
                          "nothing capping it")
    else:
        release_source = (f"the ruled {release:.0f} s (#478): this reader cannot see "
                          "`model_lease_idle_release_s` or its retired name")
    return lease, release, lease_source, release_source


def _model_runs(rows: list[Row]) -> list[dict[str, Any]]:
    """Unbroken runs of one resident model on one machine, in that machine's own service order.

    A run is the thing a lease is a claim about: `from_s` is when this model started holding the box,
    `until_s` when the box last served it, and the gap to the next run is what justified the hand-over.
    Read off the ledger's service starts (`start_s`, not the completion stamp) for the same reason the
    corpus reads the engine timeline rather than the ledger's `ts`: a residence claim is about when a
    model *started* holding the machine.
    """
    runs: list[dict[str, Any]] = []
    for r in sorted(rows, key=lambda row: row.start_s):
        model = r.model_resolved
        if not model:
            continue
        end_s = r.start_s + (r.latency_ms or 0) / 1000.0
        if runs and runs[-1]["model"] == model:
            run = runs[-1]
            run["turns"] += 1
            run["until_s"] = max(run["until_s"], end_s)
            run["engine_ms"] += r.latency_ms or 0
        else:
            runs.append({"model": model, "turns": 1, "from_s": r.start_s, "until_s": end_s,
                         "engine_ms": r.latency_ms or 0})
    return runs


def _lease_shape(runs: list[dict[str, Any]], *, lease_s: float, release_s: float) -> dict[str, Any]:
    """What each hand-over on this machine was justified by, and what a lease would have done.

    Three readings, because #478's ruling has two halves and `SPEC-M4` names the shape they must stop:

    - `handovers_after_silence` — the machine heard nothing for at least `release_s` before the change.
      That is the ruled release half ("if no requests come in for that model in Y seconds, it can be
      yielded early"), and it is legitimate: `model_lease_idle_release_s` does exactly this, except that
      since #478 its clock stops renewing once the model's `model_lease_s` of ownership is used up.
    - `handovers_under_lease` — the change happened with traffic still moving, after a residence shorter
      than `lease_s`. This is the shape the lease exists to stop: a wanted model holds the machine for a
      **run**, and the other model waits for the lease, not for a gap in the traffic. Since #478 a claim
      the swap guard gives ends at `min(lease taken + model_lease_s, last serve + grace)`, so this count
      reads a live rule on a build that has the lease and reads the absence of one on a build that does
      not — which is why the report names where the bound came from rather than assuming it.
      Read this as an **upper bound** either way: the ledger's service side sees that the box changed
      model, not whether the model it dropped still had a caller queued, nor whether the router was the
      one that moved it — that is why the corpus measures the same shape with the demand known
      (`tests/test_design_thrash.py`), and why a live `gap` here names the machines to go and read
      rather than a final count.
    - `reloads_inside_lease` and `fastest_cycle_s` — `A … B … A`, where `A` came back to the same machine
      less than `lease_s` after it was loaded. The box paid for `A` twice inside the time it was loaded
      for: `SPEC-M4`'s ping-pong, counted from the service side instead of from a refusal. This one needs
      no demand to be certain: a load paid twice inside one lease is a fact about the machine.
    """
    out = {"residences_s": [], "handovers": 0, "handovers_after_silence": 0,
           "handovers_under_lease": 0, "reloads_inside_lease": 0, "fastest_cycle_s": None,
           "longest_silence_before_change_s": 0.0, "shortest_silence_before_change_s": None}
    for run in runs:
        out["residences_s"].append(round(run["until_s"] - run["from_s"], 1))
    for earlier, later in itertools.pairwise(runs):
        silence_s = later["from_s"] - earlier["until_s"]
        out["handovers"] += 1
        out["longest_silence_before_change_s"] = max(out["longest_silence_before_change_s"], silence_s)
        out["shortest_silence_before_change_s"] = (
            silence_s if out["shortest_silence_before_change_s"] is None
            else min(out["shortest_silence_before_change_s"], silence_s))
        if silence_s >= release_s:
            out["handovers_after_silence"] += 1
        elif earlier["until_s"] - earlier["from_s"] < lease_s:
            out["handovers_under_lease"] += 1
    seen: dict[str, list[float]] = {}
    for run in runs:
        seen.setdefault(run["model"], []).append(run["from_s"])
    for starts in seen.values():
        for first, second in itertools.pairwise(starts):
            cycle_s = second - first
            if cycle_s < lease_s:
                out["reloads_inside_lease"] += 1
                out["fastest_cycle_s"] = (round(cycle_s, 1) if out["fastest_cycle_s"] is None
                                          else min(out["fastest_cycle_s"], round(cycle_s, 1)))
    out["residence_s_median"] = round(statistics.median(out["residences_s"]), 1) if runs else None
    out["residence_s_max"] = max(out["residences_s"], default=None)
    out.pop("residences_s")
    return out


def _lease_evidence(unleased: dict[str, dict[str, Any]], lease_s: float, total_reloads: int,
                    lease_source: str) -> list[str]:
    """Per-machine lease evidence, or what a window with no ping-pong reads as.

    The second line is the one that keeps a `match` honest: the lease bounds a residence only where a
    hand-over is actually being decided, and #478's own corpus read is that the swap guard answered
    "no swap here to guard" on 39 of 40 admissions on a one-slot box (`docs/routing-spec.md` SPEC-M1,
    before #375's residency inference made the rival nameable there). So a quiet window is not proof a
    lease held — it may only be proof nothing was ever offered one to hold.
    """
    if not (unleased or total_reloads):
        return ["no machine re-loaded a model inside the lease in this window, which is what a slice "
                "looks like from the ledger",
                f"{lease_source}. Consistent with a {lease_s:.0f} s bound holding, and equally "
                "consistent with no hand-over ever being offered one: the ledger sees the model a box "
                "served, never the decision it did not make"]
    return [*(f"{name}: {s['model_changes']} change(s) over {s['served_turns']} turn(s) "
              f"({s['changes_per_hour']}/h, {s['gate_ms_per_turn']} ms of load per turn served), "
              f"residences median {s['residence_s_median']} s, {s['reloads_inside_lease']} reload(s) "
              f"inside the {lease_s:.0f} s lease"
              for name, s in sorted(unleased.items(),
                                    key=lambda kv: -kv[1]["reloads_inside_lease"])[:8]),
            f"a hand-over the lease was ruled to defer was not deferred: {lease_source}. Where the "
            f"bound acts, a residence ends at `min(lease taken + {lease_s:.0f} s, last serve + the "
            "grace)`, so this is either a pre-#478 build, where a busy resident renewed its own quiet "
            "clock forever and nothing capped it (#386 ruling 4), or a change the lease does not "
            "reach — go and read that machine's ledger"]


def check_model_thrash(rows: list[Row], meta: dict[int, dict[str, Any]], knobs: dict[str, Any], *,
                       min_turns_per_swap: float, max_swaps_per_hour: float,
                       lease_s: float, release_s: float) -> Check:
    """SPEC-M1 / SPEC-M4: a machine should hold its model for a lease, not for one request.

    Two numbers, one per half of the ruling. `turns / loads` is the amortisation read — the same one the
    simulated corpus asserts — from the ledger's own service order, with `warm_gate_ms` saying what the
    changes cost (#211: the load window the router watched itself sit in, not an estimate). The lease read
    is what #478 asked for: how long each residence actually lasted, whether each hand-over was justified
    by silence or happened with traffic still moving, and whether a model came back to the machine it was
    just dropped from inside its own lease.

    The bounds are the router's own when it publishes them and the **ruled** ones otherwise, and the
    report names which (`lease_source`, `release_source`): a guard measures the fleet against the design
    rather than following a Save on the Settings page, but a retuned router is enforcing a different
    number, and measuring against the wrong rule is worse than measuring nothing. #478 made both halves
    settings — `model_lease_s` is the ceiling and `model_lease_idle_release_s` the grace it caps — and
    the retired `model_swap_quiet_period_s` is read only to name a pre-#478 build's grace, which had
    nothing above it (#400).
    """
    lease_s, release_s, lease_source, release_source = _lease_knobs(
        knobs, lease_s=lease_s, release_s=release_s)
    per_server: dict[int, list[Row]] = {}
    for r in rows:
        if r.served and not r.router_work and r.server_id is not None:
            per_server.setdefault(r.server_id, []).append(r)
    single = {sid: rs for sid, rs in per_server.items()
              if meta.get(sid, {}).get("single_model_mode")}
    # Every machine's mix is reported even where the ruling cannot bite, because "did the pattern
    # change" is asked of the whole fleet: a box that stops being one model's and starts being
    # three's is exactly the drift worth seeing, whether or not it pays a load for it.
    shape = {}
    for sid, rs in sorted(per_server.items(), key=lambda kv: -len(kv[1])):
        rs.sort(key=lambda r: r.start_s)
        seq = [r.model_resolved for r in rs if r.model_resolved]
        shape[str(meta.get(sid, {}).get("name") or sid)] = {
            "served_turns": len(rs), "distinct_models": len(set(seq)),
            "model_changes": sum(1 for a, b in itertools.pairwise(seq) if a != b),
            "single_model_mode": bool(meta.get(sid, {}).get("single_model_mode")),
            "warm_gate_ms": sum(r.warm_gate_ms or 0 for r in rs),
        }
    if not single or all(len(rs) < 5 for rs in single.values()):
        return Check(
            spec="SPEC-M1", title="model slices, not model ping-pong",
            ruling=_lease_ruling(lease_s, release_s),
            how="served turns per change of resident model per single-model machine, the wall clock of "
                "each residence, what justified each hand-over, and whether a model was re-loaded inside "
                "its own lease; every machine's model mix is reported beside it",
            verdict=NODATA,
            summary=("no machine in the ruled shape — one resident model while several are wanted — "
                     "served traffic in the window" if not single else
                     "single-model machines served too few turns to measure a lease"),
            metrics={"fleet_shape": shape, "min_turns_to_measure": 5},
            hints=[("the ruling is about a box holding one model while another is wanted. Here "
                    "single-model mode is off on every machine carrying traffic, so live traffic "
                    "cannot show a lease (#470)" if not single else
                    f"{len(single)} machine(s) run in single-model mode but served fewer than 5 turns "
                    "in this window, which is too few to measure a lease: a lease is a claim about a "
                    "run, and a run needs turns"),
                   "`scripts/thrash_report.py` prices the warm-gate loads that do occur, and "
                   "`tests/test_design_thrash.py` (SPEC-M1, SPEC-M4) measures the lease on a simulated "
                   "one-slot box: 40 turns on 40 loads, the resident model changing every 0.252 s "
                   "against a lease scaled to 1.80 s (180 s at 1/100); `docs/routing-spec.md` SPEC-M1 "
                   "records why — the guard answered \"no swap here to guard\" on 39 of 40 admissions",
                   "widen the window, or pass --server to name the machine you care about"],
        )
    servers: dict[str, dict[str, Any]] = {}
    worst_turns, worst_name = None, None
    total_gate_ms = 0
    for sid, rs in single.items():
        rs.sort(key=lambda r: r.start_s)
        seq = [r.model_resolved for r in rs if r.model_resolved]
        swaps = sum(1 for a, b in itertools.pairwise(seq) if a != b)
        hours = max((rs[-1].start_s - rs[0].start_s) / 3600.0, 1e-9)
        gate_ms = sum(r.warm_gate_ms or 0 for r in rs)
        total_gate_ms += gate_ms
        per_load = len(seq) / swaps if swaps else None
        name = str(meta.get(sid, {}).get("name") or sid)
        servers[name] = {
            "served_turns": len(seq), "model_changes": swaps,
            "turns_per_change": round(per_load, 2) if per_load is not None else None,
            "changes_per_hour": round(swaps / hours, 2) if swaps else 0.0,
            "warm_gate_ms": gate_ms,
            "gate_ms_per_turn": round(gate_ms / len(seq), 1) if seq else 0.0,
            "distinct_models": len(set(seq)),
            **_lease_shape(_model_runs(rs), lease_s=lease_s, release_s=release_s),
        }
        if per_load is not None and (worst_turns is None or per_load < worst_turns):
            worst_turns, worst_name = round(per_load, 2), name
    bad = {n: s for n, s in servers.items()
           if s["turns_per_change"] is not None and s["turns_per_change"] < min_turns_per_swap}
    hot = {n: s for n, s in servers.items() if s["changes_per_hour"] > max_swaps_per_hour}
    # The lease's two failure shapes, counted across the machines in the ruled shape.
    unleased = {n: s for n, s in servers.items() if s["handovers_under_lease"]}
    pingpong = {n: s for n, s in servers.items() if s["reloads_inside_lease"]}
    measured = {n: s for n, s in servers.items() if s["turns_per_change"] is not None}
    never_moved = [n for n, s in servers.items() if not s["model_changes"]]
    total_reloads = sum(s["reloads_inside_lease"] for s in servers.values())
    cycles = [s["fastest_cycle_s"] for s in servers.values() if s["fastest_cycle_s"] is not None]
    residences = [s["residence_s_median"] for s in servers.values() if s["residence_s_median"] is not None]
    metrics = {
        "servers": servers,
        "min_turns_per_change": worst_turns,
        "worst_server": worst_name,
        "warm_gate_ms_total": total_gate_ms,
        "bound_turns_per_change": min_turns_per_swap,
        "bound_changes_per_hour": max_swaps_per_hour,
        "bound_lease_s": lease_s, "lease_source": lease_source,
        "bound_release_s": release_s, "release_source": release_source,
        "handovers": sum(s["handovers"] for s in servers.values()),
        "handovers_after_silence": sum(s["handovers_after_silence"] for s in servers.values()),
        "handovers_under_lease": sum(s["handovers_under_lease"] for s in servers.values()),
        "reloads_inside_lease": total_reloads,
        "fastest_reload_cycle_s": min(cycles, default=None),
        "machines_never_changing_model": never_moved,
    }
    verdict = GAP if (bad or hot or pingpong or unleased) else (MATCH if measured or never_moved
                                                                else NODATA)
    if measured:
        tail = f"worst {worst_name} at {worst_turns} turns per change"
    else:
        tail = f"{len(never_moved)} machine(s) never changed model in the window"
    lease_line = (
        f"{total_reloads} model load(s) paid again inside the {lease_s:.0f} s it was loaded for"
        + (f" (fastest cycle {min(cycles):.1f} s)" if cycles else "")
        + f"; {metrics['handovers_under_lease']} of {metrics['handovers']} hand-over(s) happened with "
          f"traffic still moving after a residence under {lease_s:.0f} s, "
          f"{metrics['handovers_after_silence']} after at least {release_s:.0f} s of silence"
    )
    return Check(
        spec="SPEC-M1", title="model slices, not model ping-pong",
        ruling=_lease_ruling(lease_s, release_s),
        how="per single-model machine, from the ledger's own service order: served turns between changes "
            f"of resident model, the **wall clock of each residence**, what justified each hand-over "
            f"(silence of at least {release_s:.0f} s, or nothing), and whether a model came back to the "
            f"machine it was just dropped from inside its own {lease_s:.0f} s lease. `warm_gate_ms` "
            "prices the changes (#211)",
        verdict=verdict,
        summary=(f"{len(bad)} of {len(servers)} single-model machine(s) changed model more often than "
                 f"every {min_turns_per_swap:g} turns; {tail}; {lease_line}; the fleet paid "
                 f"{total_gate_ms} ms of warm-gate load"
                 if bad or hot or pingpong or unleased else
                 f"{len(servers)} single-model machine(s) held at least {min_turns_per_swap:g} turns per "
                 f"model change, and no model was re-loaded inside its {lease_s:.0f} s lease ({tail}; "
                 f"median residence {statistics.median(residences):.1f} s over "
                 f"{metrics['handovers']} hand-over(s): {metrics['handovers_after_silence']} after at "
                 f"least {release_s:.0f} s of silence, "
                 f"{metrics['handovers'] - metrics['handovers_after_silence'] - metrics['handovers_under_lease']} "
                 f"after a residence that had already run past the lease); {total_gate_ms} ms of "
                 f"warm-gate load"),
        metrics=metrics,
        hints=[*_lease_evidence(unleased, lease_s, total_reloads, lease_source),
               f"bound here: lease {lease_s:.0f} s ({lease_source}), release {release_s:.0f} s "
               f"({release_source})"],
    )


# --------------------------------------------------------------------------- SPEC-C1
# The two body shapes `routing/chain_shadow` says carry nothing to replay. #355's ruling lets a chain
# move only when the conversation can be reconstructed from the request in hand, so a chain refused on
# an unavailable holder with one of these on its row is the ruling working, not failing.
_UNMOVABLE_BODIES = frozenset({"turn-only", "referenced"})


def check_prefill_thrash(rows: list[Row], *, cold_resume_ms: float) -> Check:
    """SPEC-C1: a conversation keeps its prefix, and a chain survives the box it was built on.

    Two halves the ruling joins. The cost half is residency's own accounting: a hold is the wait
    bought to protect a prefix, `residency_saved_ms` is the re-prefill it bought back, and the
    refusals named `sticky_target_unavailable` are conversations the router killed because the one
    machine holding their prefix was gone — which is precisely what ruling 3 forbids.

    Since #355 that last count is no longer one thing. The router now re-homes a chained turn whose
    holder cannot serve it at all, when the request body carries the conversation, so the window shows
    three chain numbers instead of one: chains that moved and why, chains still refused because their
    body had nothing to replay (the half the ruling keeps refused), and chains refused whose body the
    row cannot speak about. Only the second and third are gaps, and only the third is unreadable.

    The cache half is readable from turn gaps: how long a conversation actually waits between
    turns decides whether a prefix can still be warm when it comes back. Chaining is only
    profitable on a box that still has it, so a long-gap resumption is reported separately, with
    the load window it paid — that is the number that says whether disk-backed caches are real.
    """
    turns: dict[str, list[Row]] = {}
    for r in rows:
        if r.served and r.conversation_id:
            turns.setdefault(r.conversation_id, []).append(r)
    holds = [r for r in rows if r.hold_wait_ms > 0]
    dead_chains = [r for r in rows if r.error_class == "sticky_target_unavailable"]
    unknown_chain = [r for r in rows if r.error_class == "previous_response_id_not_found"]
    # #355 turned one refusal code into two outcomes, and the count has to split the same way or the
    # window stops being readable. A `sticky_target_unavailable` whose body carried no history is the
    # refusal the ruling *keeps*: there was nothing to replay, so the turn waited for the box holding
    # its state and said so. A refusal whose body did carry history is the gap the ruling is written
    # against — unless the fleet genuinely had nowhere to put it, which the guard cannot see from the
    # refusal alone and so reports as unresolved rather than as fine.
    unmovable_dead = [r for r in dead_chains if r.chain_reconstructable in _UNMOVABLE_BODIES]
    movable_dead = [r for r in dead_chains
                    if r.chain_reconstructable is not None and r.chain_reconstructable
                    not in _UNMOVABLE_BODIES]
    unreadable_dead = [r for r in dead_chains if r.chain_reconstructable is None]
    # A replayable chain that still died has two very different readings, and `chain_alt_count` is the
    # column that separates them: 0 means the guard's own answer is "no other server this key may use
    # could have started this model", which is an availability fact about the fleet rather than a
    # routing failure. Anything above 0 is the gap — a machine existed that could have taken the turn.
    movable_nowhere = [r for r in movable_dead if (r.chain_alt_count or 0) == 0]
    movable_elsewhere = [r for r in movable_dead if (r.chain_alt_count or 0) > 0]
    # The acting half, counted by why the holder failed: `offline` is a box in maintenance,
    # `owner_parked` an account switched off, `availability` an operator's model block. They want
    # different fixes, and a single "chains moved" number would hide which one is happening.
    rehomes = [r for r in rows if r.chain_rehome_reason]
    rehome_reasons: dict[str, int] = {}
    for r in rehomes:
        rehome_reasons[r.chain_rehome_reason or "?"] = rehome_reasons.get(
            r.chain_rehome_reason or "?", 0) + 1
    # What the moves cost, from the same column that prices a replay whether or not one happened. This
    # is an estimate of the re-prefill (`conv_prefill_ms_per_kchar`), not an engine's measurement, so it
    # is reported beside its own name rather than as a latency.
    rehome_cost = _pct([r for r in rehomes if r.chain_replay_cost_ms is not None],
                       lambda r: r.chain_replay_cost_ms or 0)
    # §6.4's four states, counted rather than one of them picked out: `hit` is a request served by the
    # machine already pinned (the pin holding), `renewed` is a pin that moved (failover, expiry, or a
    # machine that could not take it), `created` is a first turn, `sticky` is a turn routed by
    # previous_response_id instead of the pin table. A single one of these printed alone reads as
    # "pinning is not happening" when it only means a different state was in the vocabulary.
    pin_states: dict[str, int] = {}
    for r in rows:
        key = r.pin_state or "not_recorded"
        pin_states[key] = pin_states.get(key, 0) + 1
    # #315/#446's other half: the rule that refused a hold the router considered. Since #465 each
    # reason says whose conversation it measured, so a count of `resident-below-floor` is a count of
    # pairs whose resident was too small to defend — and a row still reading `below-floor` is one an
    # older build wrote, which the H2 check below separates from a live mis-attribution.
    declined: dict[str, int] = {}
    for r in rows:
        if r.residency_declined_by:
            declined[r.residency_declined_by] = declined.get(r.residency_declined_by, 0) + 1
    if not turns and not holds and not dead_chains and not rehomes:
        return Check(
            spec="SPEC-C1", title="prefill thrash, and chains that outlive their box",
            ruling="`previous_response_id` is a hint, not a hard route; chains resume days later on "
                   "disk-backed caches (#386 ruling 3).",
            how="residency holds and what they saved, chains moved and chains refused, and the gap "
                "between a conversation's own turns against the load each resumption paid",
            verdict=NODATA, summary="no conversation identity, holds or chain decisions in the window",
            hints=["widen the window, or check that conversation telemetry is on"],
        )
    # Gaps between successive turns of one conversation, and the load window the resumption paid:
    # a turn that comes back after minutes and still pays a warm-gate load is a prefix that was lost.
    gaps = [b.start_s - a.start_s for seq in turns.values() for a, b in zip(
        sorted(seq, key=lambda r: r.start_s), sorted(seq, key=lambda r: r.start_s)[1:], strict=False)]
    far = [g for g in gaps if g > 60.0]
    # `residency_wait_ms` is NULL when the rule was never consulted and 0 when it was consulted and
    # the arrival went straight through, so "no holds" means two very different things depending on
    # which of the two the window is full of. #532 split the wait one column per ask, so this reads the
    # same `_residency_consulted` the SPEC-H4 check uses: either column, or a named decline, proves the
    # box was asked.
    consulted = sum(1 for r in rows if _residency_consulted(r))
    paid_resume = [r for r in rows if r.served and (r.warm_gate_ms or 0) > cold_resume_ms]
    sum(1 for r in paid_resume if r.conversation_id in turns)
    metrics = {
        "conversations": len(turns),
        "turns_in_a_run": sum(1 for seq in turns.values() if len(seq) > 1),
        "residency_consulted_rows": consulted,
        "turn_gaps_s": _pct(gaps, lambda g: g),
        "gaps_over_60s": len(far),
        "gaps_over_1h": sum(1 for g in gaps if g > 3600.0),
        "holds": len(holds),
        "hold_wait_ms": _pct(holds, lambda r: r.hold_wait_ms),
        # A hold's credit is booked on the turn the hold *enabled*, not on the turn that waited for it,
        # so the two sums differ by an order of magnitude and only the second one is the mechanism's
        # earnings. #438 is an argument about which of these a price gate is allowed to see.
        "saved_ms_on_holding_rows": sum(r.residency_saved_ms or 0 for r in holds),
        "saved_ms_credited_rows": sum(r.residency_saved_ms or 0 for r in rows if r.residency_saved_ms),
        "credited_rows": sum(1 for r in rows if r.residency_saved_ms),
        "declined_by": declined,
        "dead_chain_refusals": len(dead_chains),
        # The split #355 makes real: a chain refused because its body carried nothing to replay is the
        # ruling holding, one refused though its body carried everything is the ruling failing, and a
        # refusal with no body verdict on its row is a build too old to have recorded it. Only the
        # middle one is a gap on its own; the last is a gap the window cannot read.
        "chains_refused_nothing_to_replay": len(unmovable_dead),
        "chains_refused_though_replayable": len(movable_dead),
        "chains_refused_and_nothing_else_had_it": len(movable_nowhere),
        "chains_refused_though_another_could_start": len(movable_elsewhere),
        "chain_refusals_with_no_body_verdict": len(unreadable_dead),
        "chains_re_homed": len(rehomes),
        "re_home_reasons": rehome_reasons,
        "re_home_replay_cost_ms": rehome_cost,
        "unknown_chain_refusals": len(unknown_chain),
        "pin_states": pin_states,
        "resumptions_paying_a_cold_load": len(paid_resume),
        "cold_load_per_served_turn": _pct([r for r in rows if r.served],
                                          lambda r: r.warm_gate_ms or 0),
    }
    hints = []
    if rehomes:
        reasons = ", ".join(f"{k} {v}" for k, v in sorted(rehome_reasons.items()))
        hints.append(f"{len(rehomes)} chained turn(s) continued on another machine because the one "
                     f"holding their prefix could not serve them ({reasons}), at a median estimated "
                     f"re-prefill of {rehome_cost['p50']} ms — #355's ruling acting. That price is the "
                     f"modelled rate, not an engine's measurement, and it is what the priced half of "
                     f"the rule has to be judged against")
    if movable_elsewhere:
        hints.append(f"{len(movable_elsewhere)} chain(s) carried their own conversation, another "
                     f"server this key may use could have started the model, and the turn was still "
                     f"refused — the gap ruling 3 is written against")
    if movable_nowhere:
        hints.append(f"{len(movable_nowhere)} replayable chain(s) died because no other server the key "
                     f"may use could start the model: an availability fact about the fleet, not a "
                     f"routing failure")
    if unmovable_dead:
        hints.append(f"{len(unmovable_dead)} chain(s) were refused because their body carried nothing "
                     f"to replay — the half of #355 that stays pinned by choice, not a death to fix")
    if unreadable_dead:
        hints.append(f"{len(unreadable_dead)} chain refusal(s) name no body shape: written before "
                     f"#355's columns, or by a build with `chain_shadow_enabled` off")
    if far and paid_resume:
        hints.append(f"{len(far)} turn(s) came back more than a minute later and {len(paid_resume)} "
                     f"paid a cold load window: a prefix that did not survive the gap")
    if holds:
        hold_wait_total = sum(r.hold_wait_ms for r in holds)
        hints.append(f"the holds in this window cost {hold_wait_total / 1000.0:.0f} s of caller wait "
                     f"and were credited {metrics['saved_ms_credited_rows'] / 1000.0:.0f} s of "
                     f"re-prefill — read #466 and #438 before treating that ratio as the gate's work")
    if pin_states.get("renewed"):
        hints.append(f"{pin_states['renewed']} turn(s) had a pin and were served elsewhere (§6.4 "
                     f"`renewed`): failover, expiry, or a pinned machine that could not take them")
    # Since #355 a chain death is only a gap when the turn could have been continued and was not. The
    # other deaths are the ruling holding (nothing to replay) or a fact about the fleet (nothing else
    # could start the model), and reporting either as a GAP would train a reader to ignore the check.
    verdict = GAP if movable_elsewhere else (
        INFO if (movable_dead or unreadable_dead or far) else MATCH)
    return Check(
        spec="SPEC-C1", title="prefill thrash, and chains that outlive their box",
        ruling="`previous_response_id` is a hint, not a hard route; chains resume days later on "
               "disk-backed caches (#386 ruling 3).",
        how="residency holds against what they saved, chains re-homed and chains refused and why, and "
            "each conversation's own turn gaps against the warm-gate window a resumption paid",
        verdict=verdict,
        summary=(f"{len(holds)} hold(s) waited {metrics['hold_wait_ms']['p50']} ms median, "
                 f"{metrics['credited_rows']} row(s) credit {metrics['saved_ms_credited_rows']} ms of "
                 f"re-prefill, {len(rehomes)} chain(s) re-homed off a holder that could not serve them "
                 f"and {len(movable_elsewhere)} died though another machine could have taken them, and "
                 f"{len(far)} turn(s) resumed after more than a minute"
                 if turns else "no conversation turns to measure"),
        metrics=metrics, hints=hints,
    )


def _pin_flip_switch(knobs: dict[str, Any]) -> tuple[bool | None, str]:
    """Whether #352's pin-flip shadow is switched on, and **where that answer came from** (#528).

    The pin-flip census's empty verdict has the same three causes as SPEC-F4's displacement count, and
    the ledger cannot tell them apart: a build older than #352 that writes none of the columns, a build
    with the switch off that records nothing by design, and a build with the switch on whose fleet
    never put a pin in contention. The first two mean the shadow is not running, the third means it is
    running and idle. Same shape as `_displacement_switch`: ask the router, and name where the number
    came from. `None` is the honest answer when the read does not carry the setting.
    """
    raw = knobs.get("pin_flip_shadow_enabled")
    if raw is None:
        return None, "`pin_flip_shadow_enabled` is not on this read (a router older than #352)"
    return bool(raw), "the router's own `pin_flip_shadow_enabled`"


def check_pin_flip(rows: list[Row], knobs: dict[str, Any]) -> Check:
    """SPEC-C1: the pin-flip shadow's census — and the count that makes a silent verdict readable.

    #673's ruling (option B) left one piece of open work, and this is it. The guard had no pin-flip
    check because on a fleet where each model lives on exactly one authorized machine `displaced` and
    `cooldown` are unreachable by construction: a census of verdicts alone cannot tell "the rule
    almost never fires" from "the rule is never asked". `flip_outranking` is the population that was
    missing — how many waiters on the pinned machine held a strictly better rank than this request
    when the verdict was weighed — so `no_alt` with `0` reads as a caller who is merely late and
    `no_alt` with a non-zero count as a starved caller with nowhere to move, the case the rule exists
    for. The ratio between them is a fleet figure, measurable on exactly the fleets where the verdict
    column is silent.

    The check reads the instrument, it does not stand in for it: #673 rejected a `nodata`-only check
    as the answer to that ticket, and this reads the column #673 added beside the verdict. The
    readings it keeps apart are the ones the column was written for:

    * `no_alt` with `0` — nobody outranked the caller, and no other machine could start the model
      either. A caller who is merely late.
    * `no_alt` with a non-zero count — waiters ahead of it on the pinned machine and nowhere else the
      request could go. A starved caller with nowhere to move.
    * `NULL` — neither: the count was never taken. The switch off, no pin at dispatch, the pin
      startable, or the `chain` verdict, whose door answers before any rank question. Folding NULLs
      into either answer is wrong in the direction that hides the rule (#66), and a non-`chain`
      verdict row with a NULL count is a build older than #673, which the census names rather than
      counts as late.

    The ruling names no bound to check against — it chose to make the population readable, and a
    starved caller with nowhere to move is an availability fact about the fleet (one machine may be
    authorized for this model), not a routing failure. So the verdict is `info` whenever the census
    exists, and `nodata`, with the switch's own state named, when nothing in the window carries it.
    """
    enabled, switch_source = _pin_flip_switch(knobs)
    weighing = [r for r in rows if r.flip_verdict is not None]
    carrying = [r for r in rows if r.flip_verdict is not None or r.flip_outranking is not None]
    if not carrying:
        hints = ["a router older than #352 writes none of these columns, so this is also what an "
                 "older build looks like"]
        if enabled is None:
            hints.append(
                f"{switch_source}: this run cannot tell a disabled shadow from an idle fleet, so "
                "read the setting on the router before acting on this verdict (#528's shape)")
        elif enabled:
            hints.append(
                "`pin_flip_shadow_enabled` is **on** here: with the columns present and no verdict "
                "in the window, the pin-flip question never arose — every pinned request's machine "
                "could start it at dispatch, or no pin was present at all. The shadow is idle, not "
                "disabled")
        else:
            hints.append(
                "`pin_flip_shadow_enabled` is **off** here: the shadow records nothing, so an "
                "empty census is the switch rather than an idle fleet")
        hints.append("the census fills only when a pinned request's machine cannot start it at "
                     "dispatch — a `scripts/loadtest stress` pass above the fleet's summed "
                     "`max_concurrent` makes pins contend")
        return Check(
            spec="SPEC-C1", title="the pin-flip census: starved with nowhere to move, or merely late",
            ruling="the verdict on keeping a caller pinned is weighed against how many waiters "
                   "outranked it, and the count rides on the row beside it: NULL means the count was "
                   "never taken, and 0 is a finding (#673)",
            how="rows carrying `flip_verdict` / `flip_outranking`: the verdict census, and the "
                "`no_alt` rows split by that count into merely-late and starved-with-nowhere-to-move",
            verdict=NODATA,
            summary="no row in this window carries a pin-flip verdict",
            metrics={"pin_flip_shadow_enabled": enabled, "switch_source": switch_source},
            hints=hints,
        )
    # The census, and the split #673's count exists for. `no_alt` is the verdict a one-machine-per-
    # model fleet produces for every pinned request it cannot start now, so the split is the whole
    # reading there: how many of those callers were merely late, and how many had waiters outranking
    # them with nowhere else the model could run.
    verdicts: dict[str, int] = {}
    for r in weighing:
        verdicts[r.flip_verdict or "?"] = verdicts.get(r.flip_verdict or "?", 0) + 1
    no_alt = [r for r in weighing if r.flip_verdict == "no_alt"]
    no_alt_late = [r for r in no_alt if r.flip_outranking == 0]
    no_alt_starved = [r for r in no_alt if (r.flip_outranking or 0) > 0]
    # A NULL count means "never taken", and a verdict row can carry one for two different reasons:
    # `chain` answers before any rank question by design, and any other verdict with a NULL count is
    # a build older than #673, which wrote the verdict before the column existed. The census keeps
    # both apart from the 0 and the non-zero, which are answers.
    chain_rows = sum(1 for r in weighing if r.flip_verdict == "chain")
    uncounted = [r for r in weighing
                 if r.flip_outranking is None and r.flip_verdict != "chain"]
    counted = [r for r in weighing if r.flip_outranking is not None]
    metrics = {
        "rows_carrying_a_verdict": len(weighing),
        "verdicts": dict(sorted(verdicts.items())),
        "no_alt_late": len(no_alt_late),
        "no_alt_starved_nowhere_to_move": len(no_alt_starved),
        # Over the rows #673's count can answer for, not over `no_alt` entire: an uncounted row is
        # neither late nor starved, and counting it in the denominator would pull the share toward 0 and
        # read as "no starved callers" on a window whose rows predate the count (#66). Same denominator
        # as `/analytics/flips` and `/analytics/cooldowns` print (#864).
        "no_alt_starved_share": _share(len(no_alt_starved), len(no_alt_late) + len(no_alt_starved)),
        "outranking_waiters": _pct(counted, lambda r: r.flip_outranking or 0),
        "chain_verdict_rows": chain_rows,
        "verdict_rows_without_a_count": len(uncounted),
        "pin_flip_shadow_enabled": enabled,
        "switch_source": switch_source,
    }
    hints = []
    if no_alt_starved:
        hints.append(
            f"{len(no_alt_starved)} row(s) were `no_alt` with waiters outranking them on the pinned "
            "machine and no other machine that could start the model — a starved caller with nowhere "
            "to move, the case #673's count exists to make visible. It is an availability fact about "
            "the fleet, not a routing failure: what answers it is another machine authorized for "
            "that model, not a knob")
    if uncounted:
        hints.append(
            f"{len(uncounted)} verdict row(s) carry no count: written by a build older than #673, "
            "which recorded the verdict before the column existed. They are neither late nor "
            "starved, and the census keeps them apart from both")
    if weighing and not no_alt:
        hints.append(
            "no `no_alt` row in this window: every pinned request either started on its own machine "
            "or had somewhere to move, so the split #673's count reads has nothing to split")
    return Check(
        spec="SPEC-C1", title="the pin-flip census: starved with nowhere to move, or merely late",
        ruling="the verdict on keeping a caller pinned is weighed against how many waiters "
               "outranked it, and the count rides on the row beside it: NULL means the count was "
               "never taken, and 0 is a finding (#673)",
        how="rows carrying `flip_verdict` / `flip_outranking`: the verdict census, and the `no_alt` "
            "rows split by that count into merely-late and starved-with-nowhere-to-move",
        verdict=INFO,
        summary=(f"{len(weighing)} row(s) carry a pin-flip verdict — "
                 + ", ".join(f"{k} {v}" for k, v in sorted(verdicts.items()))
                 + (f"; of {len(no_alt)} `no_alt` row(s), {len(no_alt_late)} were merely late and "
                    f"{len(no_alt_starved)} were starved with waiters ahead and nowhere to move"
                    if no_alt else "; no `no_alt` row to split")),
        metrics=metrics, hints=hints,
    )


# --------------------------------------------------------------------------- SPEC-H1 / H2 / H3
def _defended_by(r: Row) -> set[int]:
    """Which machines this row's residency wait could have defended, from the two ids #532 writes.

    `residency_asked_server_id` is the box the candidate walk queued against, `residency_reask_server_id`
    (#531) the box SPEC-Q1's fleet award handed the slot from. #532 files each ask's wait in its own column
    and this script reads them added (`Row.hold_wait_ms`), so a set with two machines in it is a row whose
    wait was priced against both. A NULL is not a hole in the evidence the way it is for most
    columns here: a first hop onto a box with `residency_enabled` off is never asked at all —
    `_residency_hold_for` returns before the planner is consulted — so every second of such a row belongs
    to its re-ask box. Reading `asked = NULL` as "unrecorded, exclude me" is what made `router.example`'s
    2026-12-05 window report 13 holds / 13 % of its hold time instead of the 68 holds / 50 % the ledger
    shows. Only a row with **both** ids NULL carries no defended machine at all: a privacy mode masking
    them as `analytics` does, or a row older than #532.
    """
    return {i for i in (r.residency_asked_server_id, r.residency_reask_server_id) if i is not None}


def _work_reading(rows: list[Row]) -> dict[str, Any] | None:
    """The currency #610 rules residency is priced in: the work a box does, and what it produced.

    Every residency figure this script has ever reported is milliseconds against milliseconds — the
    wait a hold imposed, against the re-prefill *time* the planner estimated it avoided. #610 ruled
    on 2026-12-08 that such a ratio cannot decide the question it is quoted as answering: on a
    machine with one slot a hold costs the box no work at all, because the box was going to run the
    resident's turn regardless, while the work the mechanism saves is large and physical. So the
    patience reading stays, named as what it is, and this is the other reading:

    - **uncached prefill tokens** — `prompt_tokens - cached_tokens`: the tokens an engine had to
      compute rather than read out of a prefix it already held;
    - **output tokens** — what the box actually produced;
    - **output tokens per box-minute** — what a machine earned while it was on the clock: its output over
      the span it was seen serving, summed across boxes for the fleet figure. This is the ruling's first
      number. It is a span and not engine busy time — a box idle for half the window is charged for that
      half — because busy time belongs to another check's measurement, and this figure only ever gets
      compared with itself, across two windows on the same boxes;
    - **tokens processed per token produced** — `(uncached + output) / output`, a unit of output priced
      in the only thing a machine spends. Lower is better, and this is the figure residency moves;
    - **continuity** — how often the turn after a turn came from the same conversation, and how much
      uncached prefill same-chain turns paid against chain-changing ones. That split is the mechanism
      itself: on `box-anon` on 2026-12-08, chain-changing turns paid **14.6×** the uncached
      prefill of same-chain turns, and clearing the box's residency flag took continuity from 71 % of
      turns to **none**, which is what turned its work-per-output from 18.6 to 30.3. The two halves have
      different denominators on purpose: continuity is an identity reading and counts every served turn
      with a conversation behind it, while the token split can only see a pair whose later turn reported
      usage, so both counts are reported instead of one ratio built on a guessed turn.

    A row reporting no usage is excluded, not counted as zero, and the excluded count is reported — an
    engine that reports nothing is unmeasurable here, and reading that as "did no work" would repeat
    the patience reading's error by omission. `cached_tokens` NULL is taken as 0: an engine reporting
    no prompt cache has every prompt token charged as computed, which flatters the cost side of that
    box, so `cache_reporting_rows` says how much of the window was measured at all.
    """
    served = [r for r in rows if r.served and r.conversation_id]
    if not served:
        return None
    out: dict[str, Any] = {
        "rows_measured": 0, "rows_without_usage": 0, "cache_reporting_rows": 0,
        "uncached_prefill_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0,
        "same_chain_turns": 0, "chain_change_turns": 0,
        "same_chain_uncached_tokens": 0, "chain_change_uncached_tokens": 0,
        "by_server": [],
    }
    total_span_min = 0.0
    by_server: dict[int | None, list[Row]] = {}
    for r in served:
        by_server.setdefault(r.server_id, []).append(r)
    for sid, sub in sorted(by_server.items(), key=lambda kv: (kv[0] is None, kv[0])):
        sub.sort(key=lambda r: r.start_s)
        s_unc = s_out = s_cache = 0
        s_same = s_other = s_same_unc = s_other_unc = 0
        s_no_usage = s_cache_rows = 0
        prev_conv: str | None = None
        for r in sub:
            # Continuity is an identity reading: it asks whether the next turn on this box came from the
            # same conversation, and a turn whose engine reports no usage still answers that. The token
            # split below is a work reading, so it only ever sees a pair whose later turn reported usage —
            # which is why `same_chain_uncached_tokens` can cover fewer pairs than `continuity_share`
            # counted, and why both counts are reported instead of one ratio built from a guess.
            same_chain = prev_conv is not None and prev_conv == r.conversation_id
            if prev_conv is not None:
                if same_chain:
                    s_same += 1
                else:
                    s_other += 1
            if r.prompt_tokens is None or r.completion_tokens is None:
                s_no_usage += 1
                prev_conv = r.conversation_id
                continue
            unc = max(r.prompt_tokens - (r.cached_tokens or 0), 0)
            if r.cached_tokens is not None:
                s_cache_rows += 1
            s_unc += unc
            s_out += r.completion_tokens
            s_cache += min(r.cached_tokens or 0, r.prompt_tokens)
            if prev_conv is not None:
                if same_chain:
                    s_same_unc += unc
                else:
                    s_other_unc += unc
            prev_conv = r.conversation_id
        # The span a box was seen serving, in minutes: the denominator of the ruling's throughput figure.
        span_min = (sub[-1].start_s - sub[0].start_s) / 60.0
        total_span_min += span_min
        entry = {
            "server_id": sid, "server_name": sub[0].server_name,
            "rows_measured": len(sub) - s_no_usage, "rows_without_usage": s_no_usage,
            "cache_reporting_rows": s_cache_rows,
            "uncached_prefill_tokens": s_unc, "output_tokens": s_out, "cache_read_tokens": s_cache,
            "same_chain_turns": s_same, "chain_change_turns": s_other,
            "same_chain_uncached_tokens": s_same_unc, "chain_change_uncached_tokens": s_other_unc,
            # A one-slot box that never serves the same chain twice has a cache it cannot use; this is
            # that claim as a number, and it is the one that decides residency on such a machine.
            "continuity_share": round(s_same / (s_same + s_other), 3) if (s_same + s_other) else None,
            "work_per_output": round((s_unc + s_out) / s_out, 1) if s_out else None,
            "observed_minutes": round(span_min, 2),
            "output_tokens_per_min": round(s_out / span_min, 1) if span_min > 0 and s_out else None,
        }
        out["by_server"].append(entry)
        for key in ("rows_measured", "rows_without_usage", "cache_reporting_rows",
                    "uncached_prefill_tokens", "output_tokens", "cache_read_tokens",
                    "same_chain_turns", "chain_change_turns",
                    "same_chain_uncached_tokens", "chain_change_uncached_tokens"):
            out[key] += entry[key]
    if not out["rows_measured"]:
        return None
    pairs = out["same_chain_turns"] + out["chain_change_turns"]
    out["continuity_share"] = round(out["same_chain_turns"] / pairs, 3) if pairs else None
    produced = out["output_tokens"]
    out["work_per_output"] = (round((out["uncached_prefill_tokens"] + produced) / produced, 1)
                              if produced else None)
    # Box-minutes, summed per box rather than taken off the wall clock: a fleet figure built on one
    # window's elapsed time would credit a box that never received a request with production it did not
    # do, which is the same class of error the patience reading made. The rate divides the unrounded
    # span, so a window of short-lived boxes does not lose the figure to four display roundings.
    out["box_minutes"] = round(total_span_min, 2)
    out["output_tokens_per_box_min"] = (round(produced / total_span_min, 1)
                                        if total_span_min > 0 else None)
    out["by_server"].sort(key=lambda e: -(e["uncached_prefill_tokens"] + e["output_tokens"]))
    return out


def check_residency_rules(rows: list[Row], knobs: dict[str, Any]) -> list[Check]:
    """The residency rule's three measured defects (#446, #465, #466), as monitors.

    `docs/routing-spec.md` states the maintainer's residency intent — a machine holding a model stays
    with it long enough to serve the requests that want it, and nobody waits for a load another machine
    could skip — and the three entries below are the ways the mechanism has been measured missing it.
    Each is a ledger read the router already makes, because all three findings were found by reading
    these columns and being misled by them. #446 was ruled on 2026-11-29 and its build puts two new
    columns on the row to make its own check answerable — `residency_wait_bound` and
    `residency_pair_waiters` — so this check reads those and says plainly when the rows carry neither.
    """
    cap_s = float(knobs.get("conv_residency_hold_cap_s") or DEFAULT_HOLD_CAP_S)
    cap_ms = cap_s * 1000.0
    holds = [r for r in rows if r.hold_wait_ms > 0]
    consulted = [r for r in rows if _residency_consulted(r)]
    declined: dict[str, int] = {}
    for r in rows:
        if r.residency_declined_by:
            declined[r.residency_declined_by] = declined.get(r.residency_declined_by, 0) + 1
    # #473 item 2 made this a read rather than an inference: a hold that ran out its own ceiling now
    # answers `hold-cap-reached`. The timing read stays beside the verdict as a cross-check, because a
    # window full of holds at the cap with no verdict recorded means the rows were written by an older
    # build — which is exactly the state this check used to have to report as "22 holds at the cap,
    # `cap-spent` 0 times" and could not distinguish from a mechanism that never had a chance to fire.
    cap_verdicts = [r for r in holds if r.residency_declined_by == "hold-cap-reached"]
    at_cap_timing = [r for r in holds if r.hold_wait_ms >= cap_ms * 0.98]
    at_cap = cap_verdicts or at_cap_timing
    total_hold_wait = sum(r.hold_wait_ms for r in holds)
    # #466's ruling ¶4 put the price test on the in-flight class as well, and gave that refusal its own
    # name, so the verdict counts both: a window that has refused only grace-class holds has not priced the
    # class this ticket measured, and reading that as "the gate works" is the exact confusion #438 reported
    # when it found 0 `price` declines and could not tell an unpriced half from a fleet worth no refusals.
    gate_fired = declined.get("price", 0) + declined.get("price-in-flight", 0)
    source = ("live settings" if knobs.get("conv_residency_hold_cap_s")
              else "assumed default (this reader cannot see the running router's settings)")

    # -- H1: a hold ends when the pair stops being worth defending, and the bound says what held it ---
    # Since #664 one value can appear here: `window-elapsed`, the clock ending a run that had its floor.
    # Two of the names below are **legacy vocabulary** — this build never writes them, and a count beside
    # either one means the ledger spans an older build rather than that a rule is firing:
    # `turns-elapsed` (#480's `conv_residency_slice_replies`, retired when the yield became an AND, because
    # a run of short replies is now expected to keep its whole window) and `pair-contended` (#446's queue
    # ending a claim at the floor, reversed by the same ruling — a wait a caller pays is now bounded by the
    # window plus the turn in flight, not by whoever happened to knock). They stay in the list because a
    # 24 h window on a fleet that upgraded mid-window mixes both vocabularies, and a guard that dropped the
    # names would silently drop those rows out of the endings column.
    ends = {k: declined.get(k, 0) for k in
            ("grace-elapsed", "window-elapsed", "turns-elapsed", "cap-spent", "hold-cap-reached",
             "pair-contended", "award-elsewhere", "borrower-cap-spent")}
    legacy_ends = {k: v for k, v in ends.items() if k in ("turns-elapsed", "pair-contended") and v}
    # #624 (Option A, ruled 2026-12-13): the run that reached its boundary and *knew* it. This is deliberately
    # not in `ends` above. That dictionary counts how a **hold** ended, and a `claim-expired` row paid no hold
    # at all — it is the former resident's own arrival, answered "you are no longer this pair's resident", with
    # `residency_wait_ms` 0 and its wait moved to the queue where the ruling says it belongs (#439 keeps the
    # two windows apart). Counting it among the endings would say a caller waited on a residency hold that
    # never happened, which is the reading error #66 exists to prevent. What the count is for is the mechanism's
    # own yield rate: #624 measured a residency box whose boundary produced 1 verdict and 98 silent
    # continuations in 24 h, so a window with many boundary-crossing runs and no `claim-expired` rows is that
    # same box on a build without the rule, and a window with them is the yield firing. `…_that_queued` is the
    # second half: the ruling hands the freed pair to the conversation waiting longest, so an expiry whose row
    # then took a free slot without waiting is the half that does not reach the queue (a same-rung arrival that
    # `try_acquire` let through) rather than the hand-over.
    claim_expiries = [r for r in rows if r.residency_declined_by == "claim-expired"]
    claim_expiry_queued = [r for r in claim_expiries if (r.queue_wait_ms or 0) > 0]
    claim_expiry_wait_ms = sum(r.queue_wait_ms or 0 for r in claim_expiry_queued)
    # #896 (maintainer, 2026-12-17, Option B): the answer a residency box with **slots** is meant to give. A
    # stand reserves the execution slot its conversation is warm on rather than the machine's whole capacity,
    # so an arrival the box can put in a different slot is served and reads `spare-slot`. This is the only
    # read here of what the ruling changed, and it has to be a count of its own: the traffic it affects never
    # appears in a wait column at all, because it was never held — before the ruling a defended pair made a
    # two-slot box serialise new conversations whatever `max_concurrent` said, and `holds` alone reads the
    # same either way. `…_that_also_paid_a_hold` is the population the column cannot state by itself: the
    # decline is written by the answer that last spoke, and #572 rules that a caller the fleet award moved is
    # asked twice, so a row can pay seconds defending one box and then be answered `spare-slot` by the box
    # that granted. Those seconds are real and the wait column keeps them; the count exists so a reader sees
    # the two-sided rows rather than reading them as a rule that held and released in the same instant.
    spare_slots = [r for r in rows if r.residency_declined_by == "spare-slot"]
    spare_slots_paying = [r for r in spare_slots if r.hold_wait_ms > 0]
    # #632 (#570's ruled cap): how many holds this window actually ended at the borrower bound, and what
    # that saved. `ends` alone cannot say — a capped hold is a *short* hold, so it shows up as one fewer
    # long one rather than as anything, and the mechanism's own evidence is the wait that did not happen.
    # `borrower_left_ms` is not on the ledger (no new column: #632 reuses `residency_wait_ms` and the two
    # #569 relations), so the sparing is measured the way #570 measured the cost it capped — the row's own
    # wait, against the borrower bound the router was configured with at the time of the read.
    borrower_ended = [r for r in holds if r.residency_declined_by == "borrower-cap-spent"]
    borrower_ms = sum(r.hold_wait_ms for r in borrower_ended)
    borrower_cap_ms = int(float(knobs.get("conv_residency_borrower_cap_s") or 0) * 1000)
    # #572: how much of this window's hold time was paid against a machine that **did not serve** the
    # request. SPEC-Q1's fleet award can grant a slot on a box the walk never asked, and until #572 the
    # caller finished the hold it was paying on the box it had asked and then walked away from it. A hold
    # counts here when none of the machines named by `_defended_by` is the one that served — which, on
    # `router.example`'s 2026-12-05 window, is half of all hold time, not the 13 % an earlier version of this
    # read reported by treating a NULL `asked` id as unread (see that helper). A row whose wait belongs to
    # no recorded machine at all is counted apart, never as waste. #532's split means the seconds spent on
    # the machine that did not serve are now separable from the rest of the same row's hold; this figure
    # deliberately keeps the row-level total so it stays comparable with the windows #541 read, and the
    # per-term reading is `residency_wait_ms` against `residency_asked_server_id` on the row itself.
    elsewhere = [r for r in holds
                 if r.server_id is not None and _defended_by(r)
                 and r.server_id not in _defended_by(r)]
    unattributed = [r for r in holds if not _defended_by(r)]
    elsewhere_ms = sum(r.hold_wait_ms for r in elsewhere)
    # Named on the row by #572's `award-elsewhere`: the request was **still in the hold** when a fleet
    # award handed it a slot on another box. This is the number that makes the count above readable
    # rather than alarming, and it only exists on a build with #572. Waste with no name beside it is not
    # the release failing to fire — it is a wait that had already run its own length (bound `turn`,
    # `window` or `grace`) before the award went elsewhere, and #439's rule that the slot is given back
    # for the duration of a hold means the caller's claim on the residency box ends with the wait, not
    # with the request. On `router.example`'s pre-#572 window the two are visible apart only by shape: 11 holds /
    # 747 s waited against the box the walk itself had asked, and 57 holds / 2,735 s won apoc through the
    # award, paid its hold, gave the slot back, and lost the award afterwards. Once #572 is deployed the
    # named count separates them directly.
    elsewhere_named = len([r for r in elsewhere
                           if r.residency_declined_by == "award-elsewhere"])
    elsewhere_note = (
        f"{elsewhere_named} of them carry #572's `award-elsewhere` verdict — the request was still in its "
        f"hold when another box's slot reached it, which is the half the release ends. The "
        f"{len(elsewhere) - elsewhere_named} that do not had already run their hold's own length before "
        f"the award went elsewhere, and no release shortens a wait that is already over."
        if elsewhere_named
        else "none of them carries #572's `award-elsewhere` verdict, which is exactly what a build "
             "without #572 writes: there, every request moved by an award finished the hold it was "
             "paying, so the figure above is the whole waste and cannot yet be split into moves made "
             "during a hold and moves made after one ended"
    )
    # #446: the distribution of *what bounded* each wait. This is not the same question as "did a hold
    # reach the cap" — `hold-cap` on a row that waited 40 s means nothing the router measured stood in
    # front of it and only the ceiling did, which #438's per-machine re-prefill is the fix for, whereas a
    # window whose holds are all bounded by `turn` is a mechanism reading the machine it runs on.
    bounds: dict[str, int] = {}
    for r in holds:
        key = r.residency_wait_bound or "unrecorded"
        bounds[key] = bounds.get(key, 0) + 1
    # Whose queue a cap-length hold was sitting in front of — the read #446's ruling exists to make
    # possible, because "22 holds reached the cap" is two different faults and only one of them is a
    # queue being starved by a warm prefix. `unknown` is deliberate: a row from before #446 carries
    # NULL, and counting that as "nobody was waiting" would let the fault the ruling forbids read as the
    # innocent one.
    behind = {"contended": 0, "alone": 0, "unknown": 0}
    for r in at_cap:
        if r.residency_pair_waiters is None:
            behind["unknown"] += 1
        elif r.residency_pair_waiters > 0:
            behind["contended"] += 1
        else:
            behind["alone"] += 1
    # #569: **whose** warm claim these holds were defending. A residency hold is owner-blind by ruling
    # (#570 comment 16107): the box's owner waits behind a stranger's conversation exactly like anybody
    # else, and what was ruled instead of the router caring is a 20 s cap on a *different* account's
    # claim against the machine's owner. That ruling was sized by reconstruction — the ledger could not
    # say who held a pair, so the derivation found other rows served by that machine whose caller was
    # its owner and inferred the holder from them. These two columns are the recorded fact, so this is
    # the read that replaces the derivation and sizes the cap from the ledger instead of a guess.
    # `unknown` is kept apart rather than folded into "a stranger": on a router that predates #569 every
    # hold is unknown, and counting those as stranger-held would report the capped population as the
    # whole of it — which is precisely the reading error #66 exists to prevent.
    holders = {"same_account": 0, "other_account": 0, "unknown": 0}
    holder_owner = {"machine_owner": 0, "not_machine_owner": 0, "unknown": 0}
    for r in holds:
        if r.residency_holder_same_account is None:
            holders["unknown"] += 1
        elif r.residency_holder_same_account:
            holders["same_account"] += 1
        else:
            holders["other_account"] += 1
        if r.residency_holder_owns_asked is None:
            holder_owner["unknown"] += 1
        elif r.residency_holder_owns_asked:
            holder_owner["machine_owner"] += 1
        else:
            holder_owner["not_machine_owner"] += 1
    holder_owner_ms = sum(r.hold_wait_ms for r in holds
                          if r.residency_holder_owns_asked is False)
    # #765: the two holder relations above are **not** the capped population, and the guard said they
    # were until this. `_borrower_left_ms` tests three facts, and the first is about the caller: is it
    # the owner of the machine the question was asked about. A stranger waiting behind *another* stranger
    # on somebody else's box reads `holder_same_account is False, holder_owns_asked is False` too, and
    # #570 ¶3 leaves that pair explicitly on today's rules. So `not_machine_owner` above is a superset,
    # and before this column the extra rows inside it were unnameable — which is why a 7-day live read of
    # 11,331 holds could not say whether the cap had ever been in play, only that it fired 42 times.
    # The population is now three relations read together, all with `is`-comparisons so an unknown is
    # never a no (#66): rows where any of the three was not recorded are counted apart.
    capped_population = [r for r in holds
                         if r.residency_caller_owns_asked is True
                         and r.residency_holder_same_account is False
                         and r.residency_holder_owns_asked is False]
    # How much of that population the cap actually ended, as opposed to being in play and running out
    # some other way (the resident released, the window elapsed, an award moved the caller elsewhere).
    # The distinction is the measurement #632's ruling asked for and #765 found unobtainable.
    capped_ended = [r for r in capped_population if r.residency_declined_by == "borrower-cap-spent"]
    capped_bounded = [r for r in capped_population if r.residency_wait_bound == "borrower-cap"]
    h1_metrics = {
        "holds": len(holds),
        "hold_wait_ms": _pct(holds, lambda r: r.hold_wait_ms),
        "holds_at_cap": len(at_cap),
        "holds_at_cap_recorded": len(cap_verdicts),
        "holds_at_cap_by_timing": len(at_cap_timing),
        "cap_s": cap_s, "cap_source": source,
        "hold_endings": ends,
        "hold_bounds": bounds,
        "holds_at_cap_behind_a_queue": behind["contended"],
        "holds_at_cap_with_nobody_waiting": behind["alone"],
        "holds_at_cap_waiter_count_unrecorded": behind["unknown"],
        "total_hold_wait_ms": total_hold_wait,
        # #572: how much of that total bought nothing for the request that paid it, because none of the
        # machines its wait was against is the machine that served, and how many of those rows carry
        # #572's own name for it. `holds_with_no_residency_machine_recorded` is neither: a privacy mode
        # or a pre-#532 row, excluded from the waste figures rather than counted into them.
        "holds_served_a_different_machine": len(elsewhere),
        "hold_wait_ms_on_a_machine_that_did_not_serve": elsewhere_ms,
        "holds_served_a_different_machine_named": elsewhere_named,
        "holds_with_no_residency_machine_recorded": len(unattributed),
        # #569: whose claim the holds in this window were defending. `other_account` is holds paid while
        # a *different* account's conversation held the pair; `not_machine_owner` is the subset of those
        # where the holder was also not the box's own owner. That is **not** the population #570's ruled
        # 20 s cap applies to, and this file claimed it was until #765: the cap's predicate starts with
        # the caller's own relation to the box, and a stranger behind another stranger on somebody
        # else's engine reads identically across the two holder relations. It is kept because it is a
        # true reading of the holder, just not a sizing of the cap. Unknown rows are counted apart, never
        # into either, so a pre-#569 window reads "nothing recorded" rather than "every hold's".
        "holds_behind_same_account": holders["same_account"],
        "holds_behind_other_account": holders["other_account"],
        "holds_holder_unrecorded": holders["unknown"],
        "holds_defending_the_machine_owner": holder_owner["machine_owner"],
        "holds_defending_a_stranger_on_anothers_box": holder_owner["not_machine_owner"],
        "holds_holder_ownership_unrecorded": holder_owner["unknown"],
        "hold_wait_ms_defending_a_stranger_on_anothers_box": holder_owner_ms,
        # #765: the population as the cap's own predicate defines it — the caller owns the machine it was
        # asked about, the holder is a different known account, and the holder is not that machine's
        # owner. `holds_holder_ownership_unrecorded` plus rows whose caller relation is unknown are
        # excluded rather than guessed at, so a window on a router older than #765 reports 0 in play
        # alongside the number it can actually read, `holds_cap_ended`, rather than dressing the
        # superset above up as the population. `holds_cap_bounded` is holds the cap was the *narrowest*
        # bound on: it was in play, and something else ended the wait first.
        "holds_borrower_cap_population": len(capped_population),
        "hold_wait_ms_borrower_cap_population": sum(r.hold_wait_ms
                                                    for r in capped_population),
        "holds_borrower_cap_ended": len(capped_ended),
        "holds_borrower_cap_bounded": len(capped_bounded),
        # #624: the yield the ruling asked for, counted on the runs' own rows instead of inferred from the
        # absence of a queue. `…_that_queued` is the hand-over the ruling is about — the freed pair going to
        # the conversation standing for it — and the difference between the two figures is an expiry whose
        # arrival then took a free slot out of order, which is exactly the half #624 measured and Option A's
        # `must_queue` removes. Both read 0 on a router older than #624, which is why the summary says so
        # rather than reporting a mechanism that never fires.
        "claim_expiries": len(claim_expiries),
        "claim_expiries_that_queued": len(claim_expiry_queued),
        "queue_wait_ms_after_claim_expiry": claim_expiry_wait_ms,
        # #896: the box's slots used rather than defended. `…_that_also_paid_a_hold` is the instrument's own
        # contradiction — the decline means the caller was never held — so a non-zero figure is a router
        # writing the name in the wrong branch, not a fleet result to interpret.
        "spare_slot_serves": len(spare_slots),
        "spare_slot_rows_that_also_paid_a_hold": len(spare_slots_paying),
    }
    # An expiry-only window is not an empty one: a box whose residency stopped imposing holds and started
    # handing pairs over is exactly the state a reader needs this check to talk about, and routing it to the
    # NODATA branch below would report the mechanism working as a window with nothing in it. Since #896 the
    # same is truer of a `spare-slot`-only window: a box that answered every arrival with "there is a slot,
    # go" imposed no hold because it had no reason to, which is the ruling's intended steady state and is
    # precisely what a reader would otherwise be told they have no data about.
    if not holds and not any(ends.values()) and not claim_expiries and not spare_slots:
        h1 = Check(
            spec="SPEC-H1", title="a hold ends when the machine stops changing hands",
            ruling="A machine holding a model serves the requests that want it for a reasonable time "
                   "(residency rule; no verbatim record — see docs/routing-spec.md).",
            how="hold waits against `conv_residency_hold_cap_s`, and the reasons the router recorded "
                "for ending or refusing a hold",
            verdict=NODATA, summary="no holds and no recorded hold endings in the window",
            hints=["widen the window", "residency needs `conv_residency_enabled` to hold anything"],
        )
    else:
        unrecorded = len(at_cap_timing) - len([r for r in at_cap_timing
                                               if r.residency_declined_by == "hold-cap-reached"])
        # What a cap-length hold actually means. Both shapes mean the router measured no bound, but they
        # are read differently since #664: a cap-length hold with a queue behind it is a wait one window
        # plus one turn should have ended, so the window or the grace is the number to argue with; one
        # with nobody behind it is the mechanism defending a pair against one patient caller, which is
        # what it is for. Before #664 the first was called a rule that had failed to fire, which sent
        # someone to fix a yield rather than a clock. Both are said **only when a hold actually reached
        # the cap**. On a window where none did, this used to print "these rows were written before #473
        # item 2" and "the rows carry no waiter count" about a window that had no cap-length row in it at
        # all, which is the guard reporting a fault it had not measured.
        counted = cap_meaning = fault = ""
        if at_cap:
            if cap_verdicts:
                counted = "read from `hold-cap-reached`"
            elif behind["unknown"] == len(at_cap):
                counted = ("inferred from the caller's hold wait >= 98 % of the cap (both wait columns, "
                           "since #532), and these rows carry neither of #446's columns either: the build "
                           "predates both instruments")
            else:
                counted = ("inferred from the caller's hold wait >= 98 % of the cap (both wait columns, "
                           "since #532): the rows carry #446's columns but no `hold-cap-reached` verdict, "
                           "so the wait stopped at the ceiling without this caller being recorded as "
                           "having paid it")
            if behind["contended"]:
                cap_meaning = (f"{behind['contended']} of them had another conversation waiting for the "
                               f"same pair, so the wait ran its ceiling with a queue behind it")
                fault = ("behind a queue whose existence no longer ends the claim (#664): what bounded the "
                         "wait was `conv_residency_hold_cap_s` rather than "
                         "`conv_residency_window_s` or the grace, so the question is what the router could "
                         "not price — and if these rows predate #664, #446's release was reading them")
            elif behind["alone"]:
                cap_meaning = (f"all {behind['alone']} of them had nobody else waiting for the pair, so "
                               f"the wait was bounded by nothing the router measured, which is the "
                               f"mechanism holding a machine for one patient caller")
                fault = ("with nobody behind them: the wait was bounded only by "
                         "`conv_residency_hold_cap_s`, which is #438's measurement gap, not a load problem")
            else:
                cap_meaning = ("and the rows carry no waiter count, so this reader cannot tell which "
                               "fault it is")
                fault = ("the rows carry neither of #446's two columns, so this reader cannot say whether "
                         "a queue was held off or nobody was waiting — deploy the build that writes them")
        h1 = Check(
            spec="SPEC-H1", title="a hold ends when the machine stops changing hands",
            ruling="A hold is a short intervention: it ends at the slice — the residency window **and** "
                   "the reply minimum, both spent — at the grace, or when the resident's own claim goes "
                   "stale; the cap is what it hits when none of those can fire (#441, #480, #664). A "
                   "queue for the pair no longer ends a claim (#664): what a waiter pays is bounded by "
                   "the window plus the turn in flight, and `residency_pair_waiters` describes the wait "
                   "rather than deciding it. What #624 adds is the other side of that boundary: a run "
                   "that has spent both halves does not re-arm its own claim when another conversation is "
                   "standing for the pair — the freed pair goes to the conversation that has waited "
                   "longest, and the expiry does not fire with nobody waiting. #896 (maintainer, "
                   "2026-12-17, Option B) settles how far a stand reaches: it reserves the execution "
                   "slot the resident is warm on, not the machine's whole capacity, because a normal "
                   "engine keeps one prefix per slot — so an arrival the box can put in another slot "
                   "is served rather than held, and its row reads `spare-slot`.",
            how="holds whose wait ended at `conv_residency_hold_cap_s` — the `hold-cap-reached` verdict "
                "where a row carries it, the timing read otherwise — split by `residency_pair_waiters`, "
                "against the `grace-elapsed` / `window-elapsed` / `cap-spent` / `award-elsewhere` / "
                "`borrower-cap-spent` endings recorded in the window (plus the two names #664 retires, "
                "which a pre-#664 row still writes), the `residency_wait_bound` "
                "each held "
                "row carries, and #532's two residency machine ids against the machine that served; plus "
                "#624's `claim-expired` rows and how many of them then waited in the queue for the pair "
                "they just gave up, and #896's `spare-slot` rows — the arrivals a residency box served out of "
                 "of a second slot instead of queueing them behind a defended pair",
            verdict=GAP if at_cap else INFO,
            summary=(f"{len(holds)} hold(s) waited {_fmt_ms(h1_metrics['hold_wait_ms']['p50'])} median; "
                     f"{len(at_cap)} of them ran to the {cap_s:.0f} s cap, for "
                     f"{total_hold_wait / 1000.0:.1f} s of caller time"
                     + (f", {counted}, {cap_meaning}" if at_cap else "")
                     + "; endings recorded: "
                     + ", ".join(f"{k} {v}" for k, v in ends.items())
                     + "; bounds: " + (", ".join(f"{k} {v}" for k, v in bounds.items())
                                       or "none (no wait was imposed in this window)")
                     # #624: the boundary seen from the run's own side. Printed whenever the window can name
                     # it, and saying plainly when it cannot — a router older than #624 answers 0 for a rule
                     # it does not have, which is "not installed", not "never needed".
                     + (f"; {len(claim_expiries)} run(s) ended their claim at the boundary and "
                        f"{len(claim_expiry_queued)} of them queued for the pair "
                        f"({claim_expiry_wait_ms / 1000.0:.1f} s), which is the yield #624 rules"
                        if claim_expiries else
                        "; no row names `claim-expired`, so this window holds no run that gave up its claim "
                        "at the boundary while another conversation stood for the pair — the reading either "
                        "way needs the build with #624")
                     + (f"; {len(elsewhere)} of them ({elsewhere_ms / 1000.0:.1f} s) paid their hold "
                        f"against a machine that did not serve the request" if elsewhere else "")
                     # #569: whose claim the holds were defending. Printed only when the window can
                     # actually say — a build predating the columns answers "unrecorded" for every row,
                     # and a line that recited zeros would read as a measurement of zero strangers.
                      + (f"; of the {len(holds)} hold(s), {holders['other_account']} were paid while a "
                         f"different account held the pair, and {holder_owner['not_machine_owner']} "
                         f"({holder_owner_ms / 1000.0:.1f} s) were held by somebody who was not the "
                         f"box's owner. Those two counts are independent readings of the holder, not "
                         f"one inside the other — a caller's own account can hold a pair without that "
                         f"account owning the box — and neither is the cap's population, which needs "
                         f"the caller's side too"
                         if holder_owner["not_machine_owner"] or holder_owner["machine_owner"] else "")
                       # #765: the population as #632's own predicate defines it, not the holder-shaped
                       # superset above. Printed whenever the window can name the caller's relation, and
                       # saying plainly when it cannot: a router older than this column answers unknown
                       # for every row, which is "this build could not classify them", not "the cap was
                       # never in play". Conflating those is what let a 7-day window with 42 caps fire
                       # and 0 classifiable rows read as a contradiction rather than as an instrument
                       # that had not been installed.
                       + (f"; #570's cap could reach {len(capped_population)} of them "
                          f"({sum(r.hold_wait_ms for r in capped_population) / 1000.0:.1f} s), "
                          f"of which it ended {len(capped_ended)} and bounded {len(capped_bounded)}"
                          if capped_population else
                          (f"; #570's cap could not be classified on any of them, yet "
                           f"{len(borrower_ended)} ended at it — this router records the endings and "
                           f"not the population, so read the ending count and leave the in-play figure "
                           f"alone"
                           if borrower_ended else ""))
                      # #632: whether the cap that population was ruled to have is actually firing. A
                      # capped hold is a *short* hold, so it hides in the wait distribution instead of
                      # announcing itself the way an at-cap row does — this clause is the only read in the
                      # guard that names it, and its absence is what tells an operator the cap is not built
                      # on the box they are reading rather than merely unused.
                      + (f"; #632's cap ended {len(borrower_ended)} of them at the ruled total, after "
                         f"{borrower_ms / 1000.0:.1f} s had been paid against them"
                         if borrower_ended else
                         (f"; #632's cap is on ({borrower_cap_ms / 1000.0:.0f} s) and nothing ended at it "
                          f"in this window" if borrower_cap_ms else "")
                      # #896: the box's slots used rather than defended, and the only figure here that shows
                      # the ruling at work. Said even when it is 0, because a 0 has two readings a reader has
                      # to be able to tell apart: a fleet where nothing ever met a residency box with a slot
                      # free, and a router that predates the ruling and still lets one defended pair hold
                      # every slot the machine has.
                      + (f"; {len(spare_slots)} arrival(s) went straight through because the box had a slot "
                         f"for them, which is #896's ruling working — a stand reserves the resident's slot, "
                         f"not the machine"
                         + (f", though {len(spare_slots_paying)} of those rows also carry a hold wait, which "
                            f"this rule cannot produce: reported rather than interpreted"
                            if spare_slots_paying else "")
                         if spare_slots else
                         "; no row names `spare-slot`: either nothing met a residency box with a slot free, "
                         "or this router predates #896 and one defended pair still reserved the machine's "
                         "whole capacity"))),
            metrics=h1_metrics,
            hints=([f"{len(at_cap)} hold(s) reached the cap ({cap_meaning}). {fault}"]
                   if at_cap else
                   ["no hold reached the cap in this window: the cap being unused is not the mechanism "
                    "being correct, it is this window's offered load"]) + (
                [f"{sum(legacy_ends.values())} row(s) name an ending this build does not write "
                 f"({', '.join(f'{k} {v}' for k, v in legacy_ends.items())}): they were written before "
                 f"#664, when a reply cap or a queue could end a run early. Read them as history — the "
                 f"endings column spans the upgrade — and expect them to age out of the window"]
                if legacy_ends else
                (["no row in this window predates #664: every decline names a bound this build can "
                  "still write"] if consulted else [])) + (
                [f"{bounds['hold-cap']} hold(s) were bounded by nothing the router measured (`hold-cap`): "
                 f"#438's per-machine re-prefill is what puts a real figure in front of these"]
                if bounds.get("hold-cap") else []) + (
                [f"{unrecorded} hold(s) waited to the cap without recording `hold-cap-reached`: rows "
                 f"from before #473 item 2 landed, or an ending this vocabulary still does not write"]
                if at_cap and cap_verdicts and unrecorded else []) + (
                [f"{len(elsewhere)} hold(s) ({elsewhere_ms / 1000.0:.1f} s, "
                 f"{elsewhere_ms / max(total_hold_wait, 1) * 100.0:.0f} % of this window's hold time) "
                 f"waited against a machine the fleet award then moved the request off. {elsewhere_note}"]
                if elsewhere else []) + (
                [f"{len(unattributed)} hold(s) carry neither of #532's residency machine ids, so their "
                 f"wait cannot be attributed to any box and they are excluded from the figures above: a "
                 f"privacy mode masking them as `analytics` does, or rows older than the columns"]
                if unattributed else []) + (
                # #765: the one hint here that is about the instrument rather than the fleet. The cap
                # demonstrably works (its endings are on the rows); what was missing was the ability to
                # say how many arrivals it was guarding, which is the figure a maintainer would use to
                # decide whether 20 s is the right total. Until the router being read writes the third
                # relation, that decision has no denominator.
                [f"{len(borrower_ended)} hold(s) ended at #570's cap and {len(capped_population)} could "
                 f"be classified as the population it applies to: this router records the endings but "
                 f"not the caller's own relation to the machine it queued at, so the cap's share of "
                 f"holds and whether 20 s is the right total are both unreadable here. Read this again "
                 f"after the router writes `residency_caller_owns_asked`"]
                if borrower_ended and not capped_population else []),
        )

    # -- H2: a decline reason has to say whose conversation it measured -------------------------------
    # #465 ruled that a row answering "why was this caller not held?" may not answer with a verdict on
    # another conversation's chain. The fix names the subject (`resident-below-floor`), so the old
    # spelling now means one thing only: a row a pre-#465 build wrote. A window with nothing but those
    # is a router whose column still mis-describes its subject; a window with both crossed the upgrade.
    below_floor = declined.get("below-floor", 0)
    resident_below_floor = declined.get("resident-below-floor", 0)
    h2 = Check(
        spec="SPEC-H2", title="a declined hold says whose conversation it measured",
        ruling="`residency_declined_by` must answer \"why was this caller not held\" without reading as "
               "a verdict on a request the router never measured (#465).",
        how="counts of `residency_declined_by` across the window",
        verdict=(GAP if below_floor and not resident_below_floor
                 else INFO if below_floor else (INFO if declined else NODATA)),
        summary=(
            f"{below_floor} row(s) record `below-floor`, the spelling before #465 gave the verdict its "
            f"subject: it reports the *resident* conversation's size against `conv_residency_floor_chars`, "
            f"so each one reads as a judgement on a caller the router never measured"
            if below_floor and not resident_below_floor else
            f"{below_floor} row(s) carry the pre-#465 spelling `below-floor` beside "
            f"{resident_below_floor} written by the build that names the subject — this window crossed "
            f"that change, so read the old rows as history and not as a current verdict"
            if below_floor else
            "every decline reason seen names the conversation it measured; reasons: "
            + (", ".join(f"{k} {v}" for k, v in declined.items()) or "none")),
        metrics={"declined_by": declined, "pre_465_below_floor_rows": below_floor,
                 "resident_below_floor_rows": resident_below_floor,
                 "rows_consulting_residency": len(consulted)},
        hints=(["#465: this instance is older than the rename — it still writes a reason that reads as "
                "a verdict on the arrival"
                if below_floor and not resident_below_floor else
                "the pre-#465 rows in this window age out on their own; nothing to fix here"]
               if below_floor else
               ["the window asked no question that could show the mis-attribution; #465 measured 10 of "
                "16 rows on a 1-slot machine"]),
    )

    # -- H3: a price gate has to be consulted for the holds it exists to price ------------------------
    # The gate still compares milliseconds with milliseconds, and #610 ruled that that comparison is not
    # the decision this mechanism is judged by. So the check reports two things separately. The verdict
    # says the one thing the gate's own arithmetic can honestly prove — that it was consulted at all,
    # which a gate that never fires cannot be told apart from a gate that is off. Then the window is
    # read in both currencies: the wait the holds imposed, named as the patience figure it is, and the
    # work the served turns actually did, which is the half the ruling makes primary and the half this
    # script could not previously see. The work reading is reported whether or not the gate fired,
    # because it is the number the gate is going to be re-based onto.
    work = _work_reading(rows)
    # A box whose engine reports no prompt-cache field has every prompt token charged as recomputation, so
    # its work figure is an instrument reading and not a verdict about the machine. It stays in the totals —
    # leaving it out would flatter the fleet — but it is named, because otherwise a window where one such
    # box does most of the traffic prints a fleet number that means nothing.
    blind = [e for e in (work["by_server"] if work else [])
             if e["rows_measured"] and not e["cache_reporting_rows"]]
    work_line = (
        f"the window's served turns did {work['uncached_prefill_tokens']:,} uncached prefill tokens for "
        f"{work['output_tokens']:,} output tokens — {work['work_per_output']} tokens processed per token "
        f"produced, {work['output_tokens_per_box_min']} output tokens per box-minute — and the turn after "
        f"a turn came from the same conversation {work['continuity_share'] * 100:.0f} % of the time"
        if work and work["work_per_output"] and work["continuity_share"] is not None else
        "the work reading is unavailable: no served row in this window reported usage, so this check can "
        "only report waiting"
    )
    h3 = Check(
        spec="SPEC-H3", title="the price gate sees the holds it exists to price",
        ruling="A hold is refused when the wait it imposes exceeds the re-prefill it avoids — that is a "
               "bound on patience, not the decision: residency is judged in engine work, output tokens "
               "per box-minute and tokens processed per token produced, with waiting as the bound (#610).",
        how="`price` and `price-in-flight` declines beside the wait the window's holds cost, and beside "
            "each machine's uncached prefill tokens against its output tokens and its same-conversation "
            "continuity",
        verdict=NODATA if not holds and not declined else (GAP if holds and not gate_fired else INFO),
        summary=(f"{len(holds)} hold(s) cost {total_hold_wait / 1000.0:.1f} s of caller wait — patience, "
                 f"not work — and the price rule refused nothing ({gate_fired} decline(s), split below); "
                 f"{work_line}"
                 if holds and not gate_fired else
                 f"{gate_fired} price decline(s) against {len(holds)} hold(s) costing "
                 f"{total_hold_wait / 1000.0:.1f} s of caller wait — "
                 f"{declined.get('price', 0)} between turns, "
                 f"{declined.get('price-in-flight', 0)} mid-turn (#466's class); {work_line}"),
        metrics={"holds": len(holds), "total_hold_wait_ms": total_hold_wait,
                 "price_declines": gate_fired,
                 "price_declines_between_turns": declined.get("price", 0),
                 "price_declines_mid_turn": declined.get("price-in-flight", 0),
                 "enforce_ratio": knobs.get("conv_residency_enforce_ratio"),
                 "residency_enabled": knobs.get("conv_residency_enabled"), "ratio_source": source,
                 "work": work},
        hints=["a gate that never fires is indistinguishable from a gate that is off: read "
               "`conv_residency_enforce_ratio` before reading this as compliance (#438's ratio is "
               "unreachable on a decode-dominated fleet)",
               "the wait total above is a patience reading and never the denominator of whether "
               "residency pays (#610); read `work` for the engine-work side, and a one-slot box whose "
               "continuity is 0 has a prefix cache it cannot use at all"] + (
               [f"{', '.join(str(e['server_name'] or e['server_id']) for e in blind)} "
                f"{'reports' if len(blind) == 1 else 'report'} no prompt-cache field, so every prompt "
                f"token on {'it' if len(blind) == 1 else 'them'} is charged as recomputation and "
                f"{'its' if len(blind) == 1 else 'their'} work figure is an instrument gap, not a claim "
                f"about the machine: {work['uncached_prefill_tokens'] - sum(e['uncached_prefill_tokens'] for e in blind):,} "
                f"of this window's {work['uncached_prefill_tokens']:,} uncached prefill tokens are "
                "attributable to boxes that can measure their cache at all"]
               if blind and work else []),
    )
    return [h1, h2, h3]


# --------------------------------------------------------------------------- SPEC-H4
def _residency_consulted(row: Row) -> bool:
    """Whether the ledger says the residency gate spoke about this row's machine at all.

    #541's reading, hoisted out of SPEC-H4's check because #749 gave SPEC-F1 the same question: a run
    kept past its slice is only a broken rule where a slice was being enforced, and the only record of
    that on the row is a residency answer. Any one of them proves it — a wait paid for either ask
    (#532's two columns), a decline named (including `0`, "asked and owed nothing", which is why this
    tests `is not None`), or either of #532's machine ids. None of them is what an off machine writes:
    `proxy/router.py` returns before the gate when the server's `residency_enabled` is off, so a row
    from such a box carries nothing, and neither does a row from a build older than the columns.
    """
    return (row.residency_wait_ms is not None or row.residency_reask_wait_ms is not None
            or row.residency_declined_by is not None
            or row.residency_asked_server_id is not None
            or row.residency_reask_server_id is not None)


def check_residency_asked(rows: list[Row], meta: dict[int, dict[str, Any]]) -> Check:
    """SPEC-H4: the machine that serves is the machine the residency question is asked of (#541).

    #531 made the acting gate ask twice — once of the machine the candidate walk queued against, once of
    the machine SPEC-Q1's fleet award actually granted the slot from — and #532 put the two answers on
    the row as `residency_asked_server_id` and `residency_reask_server_id`. Every other SPEC id is
    checked both by a simulated-fleet test and by this script; SPEC-H4 had only the test, and #531 itself
    was found by reading a ledger by hand. This is the read that stops the next regression in that path
    needing the same discovery.

    **What the columns mean, because the check is nothing but their arithmetic.** `_residency_hold_for`
    writes an id wherever the gate **answered** about that machine, including the answers that owed no
    wait — a continuation of the resident, a chain below the floor, the grace already spent. So both ids
    NULL with no `residency_declined_by` means the gate never answered, which on a residency-enabled
    machine that served the request is the rule's own contradiction. Three things stop that reading from
    being the whole check, and each is counted rather than assumed away:

    - **No conversation identity.** The gate's first guard is `conv is None`: with nothing to keep warm
      there is no question to ask, and a router's own pre-warm turns (#334) land here by design.
    - **The caller's hold ceiling, already spent.** #439's cap is per request, not per ask, so a moved
      caller whose first ask consumed it is admitted by ruling and the second ask records nothing. This
      is the population `moved_without_second_ask` counts, and it is reported as information beside the
      re-ask count rather than as a gap — the ledger and the log line disagree in only one direction,
      which is why it cannot be a verdict on its own.
    - **A router older than #532,** where every row answers NULL for all three columns. That reads as an
      unasked fleet when it is only an unread one, so the check reports `nodata` for it, and that branch
      is asked before the gap: a build that writes none of the columns cannot be told apart from a fleet
      that asked nothing.

    A `gap` here means: this machine has residency switched on, served a request with a conversation
    behind it, and the ledger says the gate never spoke about it. `docs/routing-spec.md` SPEC-H4's live
    signal was "NULL `residency_wait_ms` on a row whose server is residency-enabled"; #541's own read of
    2026-12-05 showed that crude form over-reports by roughly 1,889 times, because a gate that **was**
    asked and declined also writes no wait.
    """
    res_ids = {sid for sid, m in meta.items() if m.get("residency_enabled")}
    res_names = {sid: meta[sid].get("name") for sid in res_ids}

    consulted = _residency_consulted

    # The router's own housekeeping is not a request the gate could have been asked about, and it never
    # carries a conversation id; it is named in `no_identity` rather than dropped, so a read that leans
    # on this check can see how much of that bucket is pre-warm.
    served_here = [r for r in rows if r.served and r.server_id in res_ids and not r.router_work]
    held = [r for r in served_here if r.hold_wait_ms > 0]
    asked_no_hold = [r for r in served_here
                     if not r.hold_wait_ms > 0 and consulted(r)]
    no_identity = [r for r in served_here if not r.conversation_id and not consulted(r)]
    never_asked = [r for r in served_here if r.conversation_id and not consulted(r)]
    reasked = [r for r in rows if r.residency_reask_server_id is not None]
    # Served on a residency box, first ask about a different box, and no answer from the box that served:
    # #531's original signature. Not a verdict — a caller whose ceiling the first ask consumed is ruled
    # to be admitted without a second one, and the one hop with no ask left logs
    # `fleet_award_residency_unasked` — but the count is what makes that explanation checkable.
    moved_unreasked = [r for r in served_here
                       if r.residency_asked_server_id is not None
                       and r.residency_asked_server_id != r.server_id
                       and r.residency_reask_server_id is None]
    # Any residency answer anywhere in the window. None of them means the columns are not being written,
    # which is a different finding from a fleet that never needed them.
    any_answer = any(consulted(r) for r in rows)

    metrics = {
        "residency_enabled_machines": len(res_ids),
        "residency_enabled_names": sorted(str(v) for v in res_names.values() if v),
        "served_on_residency_machines": len(served_here),
        "asked_and_held": len(held),
        "asked_no_hold": len(asked_no_hold),
        "never_asked": len(never_asked),
        "never_asked_by_machine": dict(Counter(r.server_id for r in never_asked)),
        "no_conversation_identity": len(no_identity),
        "reask_rows": len(reasked),
        "moved_without_second_ask": len(moved_unreasked),
        "residency_columns_written_in_window": any_answer,
        "hold_wait_ms_here": sum(r.hold_wait_ms for r in held),
    }

    if not res_ids:
        verdict, summary = NODATA, ("no machine in the window has residency switched on, so the rule "
                                    "nothing asks about cannot be measured — read the server list's "
                                    "`residency_enabled` before reading this as compliance")
    elif not served_here:
        verdict, summary = NODATA, ("no traffic served on a residency-enabled machine in this window "
                                    f"({len(res_ids)} machine(s) switched on: "
                                    f"{', '.join(sorted(str(v) for v in res_names.values()) or ['none'])})")
    elif not any_answer:
        verdict, summary = NODATA, (f"{len(served_here)} row(s) served on the residency machine(s) and "
                                    "not one of them carries a residency answer, an id or a decline "
                                    "reason: this router predates #532's columns, so 'never asked' and "
                                    "'the reader cannot see the ask' are the same word here")
    elif never_asked:
        verdict = GAP
        machines = ", ".join(f"{sid} ({res_names.get(sid)})"
                             for sid in sorted({r.server_id for r in never_asked}))
        summary = (f"{len(never_asked)} of {len(served_here)} row(s) served on a residency-enabled "
                   f"machine with a conversation behind them record no residency answer at all "
                   f"(machines: {machines}) — the gate was never asked about the box that served")
    else:
        verdict = MATCH
        summary = (f"all {len(served_here)} row(s) served on the residency machine(s) were consulted: "
                   f"{len(held)} paid a hold, {len(asked_no_hold)} were asked and owed nothing, and "
                   f"{len(reasked)} row(s) carry #531's second ask")

    hints = []
    if never_asked:
        hints += [
            "the ruled paths to an unasked serve are the one hop with no re-ask left (it logs "
            "`fleet_award_residency_unasked`) and a residency planner fault (it logs "
            "`residency_planner_failed`, #783) — both name themselves in the log, so reconcile the two "
            "counts against this bucket before treating it as a regression. A build older than #783 "
            "cannot produce the second line, so on such a build a remainder here is either the first "
            "path or a ruled path this check does not yet know",
            "a row with a NULL first id and a set re-ask id is not in this bucket: a first hop onto a "
            "box with residency off is never asked, and its whole wait belongs to the re-ask box "
            "(`_defended_by`)",
        ]
    if moved_unreasked:
        hints.append(
            f"{len(moved_unreasked)} row(s) were served on a residency box after an ask about another "
            "box, with no answer recorded from the box that served — that is #531's signature, and the "
            "ruled explanations are a caller whose `conv_residency_hold_cap_s` the first ask consumed "
            "(#439's ceiling is per request, not per ask, so it is admitted without a second one) and "
            "the one hop with no re-ask left, which logs `fleet_award_residency_unasked`")
    if not never_asked and not moved_unreasked and served_here:
        hints.append(
            "the never-asked half being 0 is what `docs/routing-spec.md` SPEC-H4 asked to see; the "
            "crude signal it named — NULL `residency_wait_ms` on a residency machine — counts "
            f"{len(asked_no_hold)} rows here that were asked and owed nothing, which is #541's 1,889x "
            "over-report on the same fleet")
    hints.append("a non-admin token has `residency_asked_server_id` and `residency_reask_server_id` "
                 "withheld (#206), which empties this check's evidence: read it with an admin token")

    return Check(
        spec="SPEC-H4", title="the machine that serves is the machine residency is asked of",
        ruling="The residency gate is asked of the machine that will serve, including when SPEC-Q1's "
               "fleet award moves the request to another one (#531; the record half #532).",
        how="served rows on each machine with `residency_enabled`, split by whether the gate answered "
            "at all, then reconciled with the rows carrying #531's second ask",
        verdict=verdict, summary=summary, metrics=metrics, hints=hints,
    )


# --------------------------------------------------------------------------- SPEC-F1 / SPEC-F2
def _pair_turns(rows: list[Row]) -> dict[tuple[int, str | None], list[Row]]:
    """Served turns grouped by the thing a slice is about: one machine, one model."""
    out: dict[tuple[int, str | None], list[Row]] = {}
    for r in rows:
        if r.served and r.conversation_id and r.server_id:
            out.setdefault((r.server_id, r.model_resolved), []).append(r)
    return {key: sorted(value, key=lambda r: r.start_s) for key, value in out.items()
            if len(value) >= 2}


def _runs(turns: list[Row]) -> list[dict[str, Any]]:
    """Unbroken runs of one conversation on a pair, and the machine time each one occupied.

    `ends` is the end of every reply in service order, which is what a slice boundary has to be walked
    on: the ruled bound (#480) fires **at a reply**, because a message already generating is never cut
    off (`SPEC-Q4`). `engine_ms` sums served latency — the part of the machine the run actually held —
    and stays as context: #480 considered it as a unit and dropped it, so it is reported and never a
    bound. `span_s` is wall clock from the run's first reply starting to its last ending, including
    whatever the caller spent between replies, which is what "60 seconds of ownership" is written in.
    """
    runs: list[dict[str, Any]] = []
    for r in turns:
        conv = str(r.conversation_id)
        end_s = r.start_s + (r.latency_ms or 0) / 1000.0
        if runs and runs[-1]["conv"] == conv:
            run = runs[-1]
            run["turns"] += 1
            run["engine_ms"] += r.latency_ms or 0
            run["span_s"] = end_s - run["from_s"]
            run["ends"].append(end_s)
        else:
            runs.append({"conv": conv, "turns": 1, "engine_ms": r.latency_ms or 0,
                         "from_s": r.start_s, "span_s": (r.latency_ms or 0) / 1000.0,
                         "ends": [end_s]})
    return runs


def _run_length_hist(runs: list[dict[str, Any]]) -> dict[str, int]:
    """How many runs of each length a pair had (#473 item 3).

    A pin monopoly was invisible to every read until now: on `box-anon` (residency **off**, 1 slot,
    1 model, 2,129 turns, 26 conversations) one conversation held the machine for **98 replies in a
    row**, and the ledger had nothing to say about it — no hold is written where residency is off, and
    no read reported "how long does one conversation keep a machine". The distribution is the shape
    that question asks: #473 counted 625 single-reply runs beside runs of 98, 83, 67, 57, 53 and 49,
    and a check that only printed the maximum would have called those two fleets the same box.

    Bucketed rather than a raw map, because the point is the *shape*: a fleet whose runs are all 1–4
    is rotating, one with a 50+ tail is not, and the tail's size is what #480's slice bound would have
    to cut. Buckets are inclusive of both ends.
    """
    out = {"1": 0, "2-4": 0, "5-9": 0, "10-24": 0, "25-49": 0, "50+": 0}
    for run in runs:
        n = run["turns"]
        if n == 1:
            out["1"] += 1
        elif n <= 4:
            out["2-4"] += 1
        elif n <= 9:
            out["5-9"] += 1
        elif n <= 24:
            out["10-24"] += 1
        elif n <= 49:
            out["25-49"] += 1
        else:
            out["50+"] += 1
    return out


def _monopoly(turns: list[Row], runs: list[dict[str, Any]]) -> dict[str, Any]:
    """The single conversation taking the most of a pair, and how much it takes (#473 item 3).

    Run length and share answer different questions, and the fleet needs both. A conversation can be
    served 40 % of a machine's replies in runs of two and never look monopolistic, or hold it for one
    98-reply run and dominate the engine time without dominating the count. `turns_share` is reply
    count, `engine_share` is machine time — and on a one-slot box the second is what the other 25
    conversations actually waited for.
    """
    by_conv: dict[str, dict[str, float]] = {}
    for r in turns:
        entry = by_conv.setdefault(str(r.conversation_id), {"turns": 0, "engine_ms": 0})
        entry["turns"] += 1
        entry["engine_ms"] += r.latency_ms or 0
    engine = sum(v["engine_ms"] for v in by_conv.values())
    top_conv, top = max(by_conv.items(), key=lambda kv: kv[1]["engine_ms"])
    longest = max(runs, key=lambda r: r["turns"], default={"turns": 0, "conv": None})
    return {
        "top_conversation": top_conv[:12],
        "turns_share": round(top["turns"] / len(turns), 4) if turns else None,
        "engine_share": round(top["engine_ms"] / engine, 4) if engine else None,
        "longest_run_turns": longest["turns"],
        "conversations": len(by_conv),
    }


def _slice_ruling(slice_s: float, floor_replies: int) -> str:
    """#472's rotation with the units #664 rules it, as the guard states them."""
    return (f"A gets a slice, then B, then C, then back to A; nobody holds the machine while others "
            f"wait (#472). A slice ends at {slice_s:.0f} s of ownership **and** {floor_replies} replies "
            f"— both spent, not either (#480's floor, ruled an AND by #664); no reply count cuts a fast "
            f"run short, and no queue ends one early.")


def _slice_knobs(knobs: dict[str, Any], *, slice_s: float,
                 floor_replies: int) -> tuple[float, int, str, str]:
    """The two bounds to measure against, and **where each came from** (#480, #664).

    A router being read reports its own settings, and those win: the numbers in this file are the ruled
    defaults, not a second opinion. What the reader could not see is labelled as assumed rather than
    silently applied — the same discipline `check_residency_rules` follows for the hold cap, and the
    reason a report from a machine with a tuned window cannot be read as a compliance verdict against
    the ruling.

    Only two knobs are read. #480's reply cap is not among them: #664 retired
    `conv_residency_slice_replies`, and a router that still publishes the name is an older build bounding
    its runs by replies, which the clock-only reading below will show as runs ending *later* than that
    build's own rows say they did — so the name is reported when present rather than used.
    """
    clock_knob = knobs.get("conv_residency_window_s")
    # #668 renamed the reply minimum. Either spelling is the same bound: the new name is what a current
    # router publishes (the retired one is no longer writable), and the old one is what a router older
    # than the rename publishes, so the source string names the spelling the number came from instead of
    # a report implying the current name produced it.
    floor_knob = knobs.get("conv_residency_min_replies")
    floor_name = "conv_residency_min_replies"
    if floor_knob is None:
        floor_knob = knobs.get("conv_residency_slice_floor_replies")
        floor_name = "conv_residency_slice_floor_replies"
    seconds = float(clock_knob or slice_s)
    floor = int(floor_knob if floor_knob is not None else floor_replies)
    clock_source = (f"the router's own `conv_residency_window_s` ({seconds:.0f} s) — the bound #664 "
                    "leaves as the only upper bound on a run" if clock_knob is not None else
                    f"the ruled {slice_s:.0f} s (#480, as #664 rewrites it): this reader cannot see the "
                    "router's `conv_residency_window_s`, so the ruling's number is the bound")
    reply_source = (f"the router's own `{floor_name}` ({floor}) — a minimum, and "
                    "since #664 the only reply half there is" if floor_knob is not None else
                    f"the ruled {floor_replies}-reply minimum (#480): this reader cannot see the router's "
                    "minimum, so the ruling's number is the bound")
    if floor_knob is not None and floor_name == "conv_residency_slice_floor_replies":
        reply_source += ("; that router predates #668's rename to `conv_residency_min_replies`, which is "
                         "the same bound under its old name")
    retired = knobs.get("conv_residency_slice_replies")
    if retired is not None:
        reply_source += (f"; this router still publishes the retired `conv_residency_slice_replies` "
                         f"({retired}), so its own rows were written with a reply cap this read does "
                         "not apply — runs ending before the clock on that build are expected")
    return seconds, floor, clock_source, reply_source


def _slice_boundary(run: dict[str, Any], *, slice_s: float,
                    floor_replies: int) -> dict[str, Any] | None:
    """The first reply at which the ruled slice said *end here*, or None if it never got to say so.

    The floor is not a rounding rule, it is the reason this walk skips the first replies: on a slow
    machine the clock can never bind mid-run (`box-anon` x Qwen3.5-4B-MLX-8bit: a median reply of 75.6 s,
    95 % of them over 60 s — #472 comment 14263), so without a floor the bound would fire after every
    single reply and a rotation would mean a re-prefill per message. Below the floor a run is **not**
    over its slice, however long it took.

    Since #664 there is one bound to look for. The walk still returns the *reply* the clock fired at,
    because a slice is honoured between messages and never inside one (`SPEC-Q4`), so the reply after
    the clock expires is the hand-over point the ruling means.
    """
    for n, end_s in enumerate(run["ends"], start=1):
        if n < floor_replies:
            continue
        elapsed_s = end_s - run["from_s"]
        if elapsed_s >= slice_s:
            return {"at_reply": n, "elapsed_s": round(elapsed_s, 1), "bound": "wall clock"}
    return None


def _sat_out(turns: list[Row]) -> dict[str, int]:
    """What a held caller watched get served while it waited: the leapfrogging read #472 opened with.

    Only turns inside the caller's *own hold window* count. The tempting equivalent — other
    conversations' turns between two consecutive turns of one conversation — is not equivalent: it
    counts a caller that went away for an hour and came back as having been leapfrogged 700 times,
    which is a statement about that client's typing speed, not about the scheduler. The hold window is
    the wait the router itself declared, so it is also the window a fix can be judged against.
    """
    starts = [r.start_s for r in turns]
    worst_turns = worst_convs = held_rows = 0
    for r in turns:
        if r.hold_wait_ms <= 0:
            continue
        held_rows += 1
        frm = r.start_s - r.hold_wait_ms / 1000.0
        during = [x for x in turns[bisect_left(starts, frm):bisect_left(starts, r.start_s)]
                  if str(x.conversation_id) != str(r.conversation_id)]
        worst_turns = max(worst_turns, len(during))
        worst_convs = max(worst_convs, len({str(x.conversation_id) for x in during}))
    return {"held_rows": held_rows, "worst_sat_out_turns": worst_turns,
            "worst_sat_out_conversations": worst_convs}


def _demand_by_model(rows: list[Row]) -> dict[str | None, list[Row]]:
    """Requests that wanted a model and were refused or made to wait, by model.

    This is the evidence that decides whether a long run of one conversation is the monopoly #472 was
    opened about or just a machine with one busy caller: fairness is only broken when somebody else was
    asking. A run of forty turns while nobody else queued anything is inefficient at worst, and
    reporting it as a gap would send someone to fix a machine that has nothing to fix.
    """
    out: dict[str | None, list[Row]] = {}
    for r in rows:
        if r.router_work or r.conversation_id is None:
            continue
        if r.status >= 400 or r.waited_ms > 0:
            out.setdefault(r.model_resolved, []).append(r)
    return out


def _slice_read(runs: list[dict[str, Any]], demand: list[Row], sid: int, *,
                slice_s: float, floor_replies: int) -> dict[str, Any]:
    """Runs that went on past their slice, what the slice said, and who was waiting while they did.

    A run is over its slice when it continued **past the reply the boundary fired at** — the run kept
    the machine after the bound had already permitted a hand-over. A run that ends at the boundary is
    the mechanism working, not a violation, which is why the bound is written as a walk over replies
    (`_slice_boundary`) rather than as a comparison against the run's total length.

    Only runs that reached the floor can violate anything: below it the router is *not allowed* to cut,
    so those runs are counted separately as `runs_over_clock_under_floor`. On this fleet that number is
    not a rounding detail — on `box-anon` x Qwen3.5-4B-MLX-8bit, where a reply's p50 is 75 s, 58 of 443
    replies individually exceed 60 s, and a clock-only bound would call every one of them a monopoly.

    Two kinds of waiting evidence, because the ledger sees them differently. A refusal for the same model
    anywhere in the fleet is the strongest signal: a conversation asked for this model and was turned away
    while this pair was owned. Weaker, and only counted when it is on *this* machine, is a request that
    queued here — the fleet's own `queue_wait_ms`, which says the caller wanted this box and waited for
    it. Anything else (a caller that waited and was then placed elsewhere) is this window's offered load,
    not a slice violation, so it is not counted.
    """
    fired: dict[str, int] = {}
    over: list[dict[str, Any]] = []
    for run in runs:
        boundary = _slice_boundary(run, slice_s=slice_s, floor_replies=floor_replies)
        run["slice_bound_fired"] = boundary["bound"] if boundary else None
        run["slice_overrun_replies"] = (run["turns"] - boundary["at_reply"]) if boundary else 0
        if not boundary or run["turns"] <= boundary["at_reply"]:
            continue
        over.append(run)
        fired[boundary["bound"]] = fired.get(boundary["bound"], 0) + 1
        until = run["from_s"] + run["span_s"]
        span = [r for r in demand if run["from_s"] <= r.start_s < until
                and str(r.conversation_id) != run["conv"]]
        refused = sum(1 for r in span if r.status >= 400)
        here = sum(1 for r in span if r.served and r.server_id == sid)
        run["refused_rows"] = refused
        run["waited_here_rows"] = here
        run["waiting_rows"] = refused + here
    contended = sum(1 for r in over if r["waiting_rows"])
    worst = max(over, key=lambda r: (r["waiting_rows"], r["slice_overrun_replies"]), default=None)
    return {"runs_over": len(over), "runs_over_contended": contended, "worst_over": worst,
            "bound_fired": fired,
            "worst_overrun_replies": (worst or {}).get("slice_overrun_replies", 0),
            "runs_over_clock_under_floor": sum(
                1 for r in runs
                if r["span_s"] > slice_s and r["turns"] < floor_replies)}


def check_fairness(rows: list[Row], meta: dict[int, dict[str, Any]], knobs: dict[str, Any], *,
                   slice_s: float, floor_replies: int) -> Check:
    """SPEC-F1: conversations that want the same warm machine take it in turns, in bounded slices.

    The ruling (#472) is a rotation — A has a slice, then B, then C, then back to A — and #480 gave a
    slice its units, which #664 ruled into an AND: a run ends at `conv_residency_window_s` of ownership
    **and** `conv_residency_min_replies` replies, both spent. The clock is therefore the only
    upper bound a run can end at, and the floor the only reply figure in play; both are read from the
    router when this reader can see them, so a tuned router is not read as a compliant one, and #480's
    retired reply cap is reported as retired rather than applied.

    A run is a violation when it kept the machine **past the reply where the boundary said end** (see
    `_slice_boundary`), and it is a *gap* only where another conversation was refused or waiting during
    it: a long run with nobody else asking is inefficient at worst, and calling it unfair sends someone
    to fix a machine that has nothing to fix. The run-length numbers print either way.

    A third condition, added by #749 because the hint at the bottom of this check has stated it since
    #473 and the count did not obey it: the pair's machine must be able to run the rule. No boundary
    decision and no hold row exist on a box where the fleet's `conv_residency_enabled` or that server's
    own `residency_enabled` is off (`proxy/router.py` returns before the gate), so a contended overrun
    there is named in `out_of_reach_pairs` and in the summary rather than counted in
    `pairs_over_while_waited`. A fleet switch this reader cannot see is treated as **on**, so an unknown
    never suppresses the one finding this check exists to produce.

    The switch is read as it stands today, which is not necessarily as it stood when the rows were
    written, so a counted gap on a pair whose rows carry no residency answer at all
    (`_residency_consulted`) is named in `unproven_pairs` too: the finding stands — a build older than
    #532's columns would otherwise hide a real one — but its attribution to this rule rests on the
    checkbox, not on the ledger.
    """
    slice_s, floor_replies, slice_source, reply_source = _slice_knobs(
        knobs, slice_s=slice_s, floor_replies=floor_replies)
    pairs = {key: value for key, value in _pair_turns(rows).items()
             if len({str(r.conversation_id) for r in value}) >= 2}
    if not pairs:
        return Check(
            spec="SPEC-F1", title="a warm machine takes its conversations in turns",
            ruling=_slice_ruling(slice_s, floor_replies),
            how="the served-turn order per (machine, model): the longest unbroken run of one "
                "conversation, the engine time it held, and whether anything else was asking",
            verdict=NODATA, summary="no (machine, model) pair in the window carried two conversations",
            hints=["widen the window", "conversation identity needs conversation telemetry on"],
        )

    demand = _demand_by_model(rows)
    per_pair: list[dict[str, Any]] = []
    gaps = 0
    fired_totals: dict[str, int] = {}
    # #749: a run that went past its boundary breaks the rule only where the rule was in force. The
    # boundary is written where the fleet's `conv_residency_enabled` **and** that server's own
    # `residency_enabled` are both on; with either off the router records no boundary decision and no
    # hold, so such a run is a shape in the ledger rather than a rule the router broke. A fleet switch
    # this reader could not see counts as on — the ruling #528 made for SPEC-F4's switch applies here
    # too, because reading an unanswered question as "off" silently suppresses the one finding this
    # check exists to produce.
    fleet_residency = knobs.get("conv_residency_enabled")
    off_machines = sorted({str((meta.get(sid) or {}).get("name") or sid)
                           for (sid, _model) in pairs
                           if not (meta.get(sid) or {}).get("residency_enabled")})

    def _in_force(sid: int) -> bool:
        if fleet_residency is False:
            return False
        return bool((meta.get(sid) or {}).get("residency_enabled"))

    # Contended overruns on machines the rule cannot reach: named, counted, never mixed into `gaps`.
    out_of_reach: list[dict[str, Any]] = []
    # Counted gaps the ledger cannot corroborate: the switch says the rule runs there today, and no row
    # in this window carries a residency answer for that machine, so the switch may have been thrown
    # after the rows were written. Still a gap — a build older than #532's columns would otherwise hide
    # a real finding — but attributed to the checkbox rather than to the rows.
    unproven: list[dict[str, Any]] = []
    # #473 item 3: the monopoly read. A run-length distribution and a share are the only instruments a
    # machine with residency **off** has at all — such a box writes no hold, so SPEC-H1 and the slice
    # reads see nothing, and a conversation keeping it for 98 replies in a row (`box-anon`, 1 slot,
    # 26 conversations) reached the ledger as nothing more than a busy machine.
    fleet_hist = _run_length_hist([])
    longest_mono: tuple[str, int] = ("", 0)
    biggest_share: tuple[str, int, float] = ("", 0, 0.0)
    for (sid, model), turns in pairs.items():
        runs = _runs(turns)
        slices = _slice_read(runs, demand.get(model, []), sid,
                             slice_s=slice_s, floor_replies=floor_replies)
        held = _sat_out(turns)
        in_force = _in_force(sid)
        consulted_rows = sum(1 for r in turns if _residency_consulted(r))
        if slices["runs_over_contended"] and in_force:
            gaps += 1
            if not consulted_rows:
                unproven.append({
                    "pair": f"{(meta.get(sid) or {}).get('name') or sid} x {model}",
                    "runs_over_contended": slices["runs_over_contended"],
                    "worst_overrun_replies": slices["worst_overrun_replies"],
                })
        elif slices["runs_over_contended"]:
            out_of_reach.append({
                "pair": f"{(meta.get(sid) or {}).get('name') or sid} x {model}",
                "runs_over_contended": slices["runs_over_contended"],
                "worst_overrun_replies": slices["worst_overrun_replies"],
                "worst_over_span_s": round((slices["worst_over"] or {}).get("span_s", 0.0), 1),
            })
        for reason, count in slices["bound_fired"].items():
            fired_totals[reason] = fired_totals.get(reason, 0) + count
        engine = sum(r["engine_ms"] for r in runs)
        monopolised = sum(r["engine_ms"] for r in runs if r["turns"] >= 5)
        sliceable = [r for r in runs if r["turns"] >= 2]
        longest = max(sliceable, key=lambda r: r["engine_ms"], default={"turns": 0, "engine_ms": 0,
                                                                        "span_s": 0.0})
        worst_over = slices["worst_over"]
        mono = _monopoly(turns, runs)
        hist = _run_length_hist(runs)
        for bucket, count in hist.items():
            fleet_hist[bucket] = fleet_hist.get(bucket, 0) + count
        if mono["longest_run_turns"] > longest_mono[1]:
            longest_mono = (f"{(meta.get(sid) or {}).get('name') or sid} x {model}",
                            mono["longest_run_turns"])
        if mono["engine_share"] is not None and mono["engine_share"] > biggest_share[2]:
            biggest_share = (f"{(meta.get(sid) or {}).get('name') or sid} x {model}",
                             mono["longest_run_turns"], mono["engine_share"])
        per_pair.append({
            "pair": f"{(meta.get(sid) or {}).get('name') or sid} x {model}",
            # #749: whether this pair's machine can run the rule at all, and how many of its rows the
            # residency gate actually answered — so a reader of `worst_pairs` knows whether a contended
            # overrun on it is a finding, a shape on an ungoverned box, or a claim resting on today's
            # checkbox rather than on the rows.
            "rule_in_force": in_force,
            "residency_consulted_rows": consulted_rows,
            "turns": len(turns),
            "conversations": len({str(r.conversation_id) for r in turns}),
            "longest_run_turns": longest["turns"],
            "longest_run_engine_s": round(longest["engine_ms"] / 1000.0, 1),
            "longest_run_span_s": round(longest["span_s"], 1),
            # #473 item 3: the monopoly read on this pair — the run-length shape, and the one
            # conversation taking the most of it. `top_conversation` is a truncated id: the point is
            # "one caller owns this box", and a guard report is not where a conversation's identity
            # gets published.
            "run_length_histogram": hist,
            "top_conversation_share_of_turns": mono["turns_share"],
            "top_conversation_share_of_engine": mono["engine_share"],
            "longest_run_for_any_conversation": mono["longest_run_turns"],
            "runs_past_slice": slices["runs_over"],
            "runs_past_slice_while_others_waited": slices["runs_over_contended"],
            "slice_bound_fired": slices["bound_fired"],
            "worst_overrun_replies": slices["worst_overrun_replies"],
            "worst_over_waiting_rows": (worst_over or {}).get("waiting_rows", 0),
            "worst_over_refused_rows": (worst_over or {}).get("refused_rows", 0),
            "worst_over_span_s": round((worst_over or {}).get("span_s", 0.0), 1),
            "runs_over_clock_under_floor": slices["runs_over_clock_under_floor"],
            "held_arrivals": held["held_rows"],
            "held_worst_sat_out_turns": held["worst_sat_out_turns"],
            "held_worst_sat_out_conversations": held["worst_sat_out_conversations"],
            "engine_in_runs_of_5plus": round(monopolised / engine, 4) if engine else None,
        })
    per_pair.sort(key=lambda p: (-p["runs_past_slice_while_others_waited"], -p["longest_run_engine_s"]))
    worst = per_pair[0]
    loneliest = max(per_pair, key=lambda p: p["held_worst_sat_out_turns"])
    total_over = sum(p["runs_past_slice"] for p in per_pair)
    under_floor = sum(p["runs_over_clock_under_floor"] for p in per_pair)
    verdict = GAP if gaps else (INFO if total_over else MATCH)
    which_bound = ", ".join(f"{k} {v}" for k, v in sorted(fired_totals.items())) or "nothing"
    summary = (
        f"{gaps} of {len(pairs)} pair(s) kept the machine past the reply their slice ended at, "
        f"{total_over} overrun run(s) in all, while another conversation was refused or waiting: worst "
        f"is {worst['pair']} at {worst['worst_over_span_s']} s, {worst['worst_overrun_replies']} "
        f"repl{'y' if worst['worst_overrun_replies'] == 1 else 'ies'} past its boundary, with "
        f"{worst['worst_over_refused_rows']} refusal(s) and "
        f"{worst['worst_over_waiting_rows'] - worst['worst_over_refused_rows']} waiter(s) for that model "
        f"inside the run. The bound was {which_bound}. "
        f"{under_floor} run(s) ran over {slice_s:.0f} s without reaching the {floor_replies}-reply floor, "
        f"so no bound was available to them. A held caller watched up to "
        f"{loneliest['held_worst_sat_out_turns']} other turns "
        f"({loneliest['held_worst_sat_out_conversations']} different conversations') on {loneliest['pair']}"
        if gaps else
        f"no pair kept the machine past its slice boundary while others were waiting; "
        f"{total_over} overrun run(s) with nobody else asking; longest sliceable run "
        f"{worst['longest_run_turns']} replies / {worst['longest_run_span_s']} s on {worst['pair']}, "
        f"and a held caller watched up to {loneliest['held_worst_sat_out_turns']} other turns")
    # #749: a contended overrun the rule had no power to prevent is named rather than counted, so an
    # `info` verdict never reads as "nothing was kept while others waited" on a machine that had no
    # boundary to exceed.
    if out_of_reach:
        parts = []
        for p in out_of_reach:
            replies = p["worst_overrun_replies"]
            parts.append(f"{p['pair']} ({p['runs_over_contended']} run(s), {replies} "
                         f"{'reply' if replies == 1 else 'replies'} past) at {p['worst_over_span_s']} s")
        summary += (f"; {len(out_of_reach)} pair(s) did keep the machine while another caller waited, "
                    f"on a box where the rule is not in force — {'; '.join(parts)} — reported, not "
                    "counted as a gap: no boundary is written where residency is off (#749).")
    # #749's other half: a counted gap on a box whose rows never met the residency gate rests on the
    # checkbox, and the summary has to say so rather than let the number carry an attribution it lacks.
    if unproven:
        summary += (f"; {len(unproven)} counted pair(s) — "
                    f"{', '.join(p['pair'] for p in unproven)} — carry no row in this window with a "
                    "residency answer, so the switch, not the ledger, is what says the rule was running "
                    "there: rows written before it was switched on would read exactly the same (#749)")
    # #473 item 3: the monopoly sentence rides **both** verdicts. The instrument exists for exactly the
    # machines where the slice rule cannot speak — residency off, so no boundary and no hold row — and a
    # bare `match` would otherwise read as "nobody owns this box" when all it means is that nobody was
    # *waiting* while they owned it.
    summary += (f". Run lengths: {fleet_hist['1']} run(s) of 1 reply, {fleet_hist['2-4']} of 2-4, "
                f"{fleet_hist['5-9']} of 5-9, {fleet_hist['10-24']} of 10-24, "
                f"{fleet_hist['25-49']} of 25-49, {fleet_hist['50+']} of 50+; longest single run "
                f"{longest_mono[1]} replies on {longest_mono[0]}, and one conversation holds "
                f"{biggest_share[2] * 100:.1f} % of the machine time on {biggest_share[0]}")
    return Check(
        spec="SPEC-F1", title="a warm machine takes its conversations in turns",
        ruling=_slice_ruling(slice_s, floor_replies),
        how="the served-turn order per (machine, model), walked reply by reply: the reply at which the "
            f"ruled boundary ({slice_s:.0f} s of ownership with the {floor_replies}-reply floor spent) "
            "first permitted a hand-over, how many replies the run went on past it, and refusals or "
            "waiters for that model inside the run. Since #664 the clock is the only bound a run can "
            "end at, so what this walk reports is how far past the clock a machine let a run go. Only "
             "pairs whose machine can run the rule count as a gap — the fleet's "
             "`conv_residency_enabled` and that server's own `residency_enabled` (#749) — and a "
             "contended overrun elsewhere is named in the summary instead. A counted gap whose rows "
             "carry no residency answer at all is named as well: then the switch, not the ledger, is "
             "what says the rule was in force",
        verdict=verdict,
        summary=summary,
        metrics={"slice_s": slice_s,
                 "slice_floor_replies": floor_replies, "clock_source": slice_source,
                 "reply_source": reply_source, "pairs": len(pairs),
                 "pairs_over_while_waited": gaps, "runs_past_slice": total_over,
                 # #749: the other half of a contended overrun (pairs the rule could not reach), the
                 # counted half the rows cannot corroborate, and which boxes this window never
                 # governed — all three published rather than folded into the verdict.
                 "pairs_over_while_waited_out_of_reach": len(out_of_reach),
                 "out_of_reach_pairs": out_of_reach,
                 "pairs_over_while_waited_unproven": len(unproven),
                 "unproven_pairs": unproven,
                 "fleet_residency_enabled": fleet_residency,
                 "residency_off_machines_in_window": off_machines,
                 "bound_fired": fired_totals, "runs_over_clock_under_floor": under_floor,
                 # #473 item 3: the monopoly read, fleet-wide. The histogram is every run on every
                 # pair bucketed by length, so a fleet that rotates and one with a monopolist tail
                 # differ visibly even when their maxima match; `worst_single_run` and
                 # `biggest_engine_share` name the two pairs that would make #480's boundary worth
                 # having, whichever residency switch happens to be off.
                 "run_length_histogram": fleet_hist,
                 "runs_of_10plus": fleet_hist["10-24"] + fleet_hist["25-49"] + fleet_hist["50+"],
                 "worst_single_run": {"pair": longest_mono[0], "turns": longest_mono[1]},
                 "biggest_engine_share": {"pair": biggest_share[0],
                                          "turns": biggest_share[1],
                                          "share": biggest_share[2]},
                 "worst_pairs": per_pair[:5]},
        hints=["run length is a fairness read, not a throughput one: the monopolist is usually the "
               "*efficient* caller, which is why #438/#466's missing prefill price is what makes this "
               "hard to settle in code rather than in the ledger",
               f"`runs_over_clock_under_floor` ({under_floor}) is the floor doing its job: below "
               f"{floor_replies} replies the router is not allowed to cut, so a slow pair's long runs are "
               "reported, not counted as unfair. On `box-anon` x Qwen3.5-4B-MLX-8bit a reply's p50 is 75 s "
               "and 95 % of replies already exceed 60 s (#472 comment 14263), so without the floor the "
               "clock would fire after every message and a rotation would mean a re-prefill per message",
               "engine_in_runs_of_5plus is the share of machine time inside runs of five replies or "
               "more: 52-57 % measured on this fleet's strata boxes over 48 h",
               # #473 item 3: why the histogram is here at all — it found the case nothing else could.
               f"`run_length_histogram` and `biggest_engine_share` are the monopoly read: "
               f"{fleet_hist['50+']} run(s) of 50 replies or more in this window, and one conversation "
               f"taking {biggest_share[2] * 100:.1f} % of a machine's time. On a box with residency off "
               "— which is where the sharpest monopoly was measured, `box-anon` at 1 slot, 26 "
               "conversations, 98 replies in a row (#473) — the router writes no hold and no slice "
               "boundary, so this is the **only** read that says a machine is being kept at all. A "
               "`match` here means nobody was refused while it was held, not that nobody held it",
               f"the bound is measured against {slice_source} and {reply_source}. "
               "The bound acts only where `conv_residency_enabled` **and** a server's own "
               "`residency_enabled` are on, so runs past it on a machine with neither switched on are "
               "reported rather than counted as a rule the router broke — since #749 the count follows "
                "that sentence: `pairs_over_while_waited` is pairs where the rule was in force, "
                "`out_of_reach_pairs` names the rest, and `residency_off_machines_in_window` says which "
                "boxes this window never governed. A fleet switch this reader could not see counts as "
                "on, so an unknown cannot suppress a gap (#528's ruling for SPEC-F4's switch). "
                "`unproven_pairs` names a counted gap whose rows carry no residency answer at all: the "
                "switch is read as it stands today, so for those pairs the checkbox, not the ledger, is "
                "what calls this a rule the router broke"]
               + ([f"a contended overrun on a machine the rule cannot reach is #473's monopoly "
                   f"evidence, not SPEC-F1's: {len(out_of_reach)} pair(s) in that state here"
                   f"{', on ' + ', '.join(off_machines) if off_machines else ''}. Turn residency on "
                   "for that box and the same rows become a gap; leave it off and "
                   "`run_length_histogram` and `biggest_engine_share` are the reads that speak"]
                  if out_of_reach else []),
    )


def _earliest_cut(run: dict[str, Any], *, floor_replies: int) -> float | None:
    """The first moment a boundary was *allowed* to cut this run, measured from its first reply.

    None when the run never reached the floor: below it the router is not permitted to cut at all, so
    no moment exists. This is the number that says whether the ruled 60 s half can bind on a pair at
    all — on a machine whose replies are 75 s each, the third reply lands at 225 s, and a 60 s bound
    has nothing to fire on.
    """
    if len(run["ends"]) < floor_replies:
        return None
    return round(run["ends"][floor_replies - 1] - run["from_s"], 1)


def check_slice_boundary(rows: list[Row], meta: dict[int, dict[str, Any]], knobs: dict[str, Any], *,
                         slice_s: float, floor_replies: int) -> Check:
    """SPEC-F3: would the ruled slice boundary actually bind on this fleet, and what would it cost?

    The boundary is built (#480, `routing/residency.py`), so this reads a rule that exists — but it
    stays a **pre-flight** read wherever enforcement is off: on a fleet where no machine has
    `conv_residency_enabled` and `residency_enabled` both on, the ledger records no boundary decisions,
    so there is nothing to compare with the ruling and no verdict of `match` or `gap` would be honest.
    What it measures instead is whether the ruled numbers **can** be enforced as written, pair by pair —
    the measurement #480 was opened to settle. A boundary fires *at a reply* (a message in flight is
    never cut off, `SPEC-Q4`), so on a pair whose replies run longer than the clock bound the only
    number that can bind there is the floor, and the slice's real length is `floor_replies` replies
    however the seconds read.

    The cost half is reported as what the ledger does **not** have: no column prices a prefix a cut
    discards. The closest quantity on the books is `residency_saved_ms` — the credit a residency hold
    books for a prefix it *kept* — which is the same money with the opposite sign and is only written
    where a hold could have been made, which today means almost nowhere (`conv_residency_enforce_ratio`
    0.0, #438 and #466). A boundary that rotates conversations without that price is a rotation that
    pays an unbudgeted bill, which is why #480 ships the shape and not the tuning.
    """
    pairs = _pair_turns(rows)
    if not pairs:
        return Check(
            spec="SPEC-F3", title="a slice boundary, measured against what a reply costs",
            ruling=_slice_ruling(slice_s, floor_replies),
            how="per (machine, model): how long a reply takes, the earliest wall clock at which the "
                "ruled floor permits a cut, and whether the clock can bind before that moment",
            verdict=NODATA, summary="no (machine, model) pair in the window carried two conversations",
            hints=["widen the window", "conversation identity needs conversation telemetry on"],
        )

    slice_s, floor_replies, slice_source, reply_source = _slice_knobs(
        knobs, slice_s=slice_s, floor_replies=floor_replies)
    per_pair: list[dict[str, Any]] = []
    for (sid, model), turns in pairs.items():
        runs = _runs(turns)
        durations = sorted((r.latency_ms or 0) / 1000.0 for r in turns)
        cuts = [c for c in (_earliest_cut(r, floor_replies=floor_replies) for r in runs) if c is not None]
        longest_reply = durations[-1] if durations else 0.0
        p50_reply = statistics.median(durations) if durations else 0.0
        median_cut = statistics.median(cuts) if cuts else None
        per_pair.append({
            "pair": f"{(meta.get(sid) or {}).get('name') or sid} x {model}",
            "turns": len(turns),
            "conversations": len({str(r.conversation_id) for r in turns}),
            "reply_s_p50": round(p50_reply, 1),
            "reply_s_p95": round(durations[int(0.95 * (len(durations) - 1))], 1) if durations else 0.0,
            "reply_s_max": round(longest_reply, 1),
            "replies_over_clock": sum(1 for d in durations if d >= slice_s),
            "earliest_cut_s_median": median_cut,
            "earliest_cut_s_min": min(cuts) if cuts else None,
            "clock_bound_binds": (median_cut is not None and median_cut <= slice_s),
            # #664: with the reply cap retired, the only way a run on this pair ends is the clock once
            # the floor is spent — so what matters is whether any run here even reaches the floor.
            "runs_reach_the_floor": sum(1 for r in runs if r["turns"] >= floor_replies),
        })
    per_pair.sort(key=lambda p: (p["earliest_cut_s_median"] is None,
                                 -(p["earliest_cut_s_median"] or 0.0)))
    binds = sum(1 for p in per_pair if p["clock_bound_binds"])
    floor_only = [p for p in per_pair if not p["clock_bound_binds"]]
    no_floor = sum(1 for p in per_pair if p["earliest_cut_s_median"] is None)
    credited = sum(r.residency_saved_ms or 0 for r in rows if r.residency_saved_ms)
    credited_rows = sum(1 for r in rows if r.residency_saved_ms)
    worst = floor_only[0] if floor_only else per_pair[0]
    with_cut = [p for p in per_pair if p["earliest_cut_s_median"] is not None]
    fastest = min(with_cut, key=lambda p: p["earliest_cut_s_median"]) if with_cut else per_pair[0]
    enforceable = _share(binds, len(per_pair))
    worst_cut = worst["earliest_cut_s_median"]
    served = sum(p["turns"] for p in per_pair)
    over_clock = sum(p["replies_over_clock"] for p in per_pair)
    return Check(
        spec="SPEC-F3", title="a slice boundary, measured against what a reply costs",
        ruling=_slice_ruling(slice_s, floor_replies),
        how="per (machine, model): the reply-duration distribution, and the earliest wall clock at "
            f"which the {floor_replies}-reply floor permits a cut. A boundary fires at a reply, so "
            "where that moment is later than the clock, the clock is inoperative there and "
            "the floor is the number that decides how long a slice is",
        verdict=INFO,
        summary=(f"{binds} of {len(per_pair)} pair(s) can reach {slice_s:.0f} s of ownership before "
                 f"{floor_replies} replies, so the clock can bind there. On "
                 f"{len(floor_only) - no_floor} the floor costs more than that, so the floor is the "
                 f"bound and not the clock; on {no_floor} no run in the window even reached "
                 f"{floor_replies} replies, so a boundary would never have fired there at all. Worst is "
                 f"{worst['pair']}: a reply's p50 is {worst['reply_s_p50']:.1f} s, p95 "
                 f"{worst['reply_s_p95']:.1f} s, longest {worst['reply_s_max']:.1f} s, so the earliest "
                 f"cut the floor permits is {(worst_cut or 0.0):.0f} s — "
                 f"{(worst_cut or 0.0) / slice_s:.1f}x the {slice_s:.0f} s bound. {over_clock} of "
                 f"{served} served replies individually exceed {slice_s:.0f} s. The cost half is "
                 f"unbudgeted: {_fmt_ms(credited)} of prefix value is credited in this window across "
                 f"{credited_rows} row(s), and nothing prices the prefix a cut discards"),
        metrics={"slice_s": slice_s,
                 "slice_floor_replies": floor_replies,
                 "clock_source": slice_source, "reply_source": reply_source,
                 "pairs": len(per_pair), "pairs_where_clock_binds": binds,
                 "pairs_floor_costs_more_than_clock": len(floor_only) - no_floor,
                 "pairs_no_run_reached_the_floor": no_floor,
                 "enforceable_share": enforceable, "worst_pairs": per_pair[:6],
                 "residency_saved_ms_credited": credited, "credited_rows": credited_rows},
        hints=["`info` and not `match` or `gap` on purpose: #480's boundary is in the routing code, but "
               "it acts only where `conv_residency_enabled` **and** a server's own `residency_enabled` "
               "are on, so on a fleet with neither the ledger holds no boundary to compare with the "
               "ruling. This is the measurement that says whether the ruled numbers can be enforced as "
               "written; it becomes a compliance read on a machine that has enforcement switched on",
               "`earliest_cut_s_median` is what the floor costs in machine time: on a pair whose "
               f"replies run {worst['reply_s_p50']:.0f} s, {floor_replies} replies are already "
               f"{(worst_cut or 0.0):.0f} s of ownership, so a {slice_s:.0f} s slice is physically one "
               "reply there and the floor, not the clock, is what a slice means",
               "which is also why #480 kept the floor a setting rather than a constant: on a fast pair "
               f"({fastest['pair']}: reply p50 {fastest['reply_s_p50']:.1f} s) the clock does the "
               "work, and #664 keeps the floor a setting rather than a constant so a fleet with both "
               "shapes can tune it",
               "the re-prefill price a boundary pays has no column in the ledger (#438, #466): "
               "`residency_saved_ms` is the same money for the opposite action, and it is written only "
               "where a hold was possible, so its total here prices the *keeps*, never the cuts"],
    )


def check_priority_holds(rows: list[Row], knobs: dict[str, Any]) -> Check:
    """SPEC-F2: priority outranks the machine's turn order, and a hold does not cancel it.

    The ruling is short — "priority decides" (#472) — and since #473 item 1 the place a held caller earns
    is its **arrival**, so what the ruling is about is the queue the caller is standing in. On the ledger
    that needs the tier column: `key_priority`, which the admin API has carried on the requests row since
    #471. A window with no tiers in it therefore means an older build, keyless traffic, or a router where
    nothing was ever tiered — it does not mean the rule held, and `nodata` says so rather than guessing
    from usernames.

    Two things this check used to get wrong, both fixed here (#622):

    * **It compared the median wait of every row in the window.** On a fleet that admits most attempts
      straight away — 10,685 of 69,140 rows queued for a slot on `router.example`'s 7 days to 2026-12-09, so four
      in five waited 0 ms — every tier's median is 0, `0 >= 0` is true, and the check called the ruling
      broken on a window containing no contention for it to decide in. The comparison is now made over
      the attempts that actually queued, which is the only population where "who wins the freed slot"
      happens at all, and a window whose queued population is too thin to compare says `nodata` with its
      counts rather than a verdict.
    * **Its hints explained the pre-#473 mechanism as current** ("the residency hold is awaited before
      the queue", "the simulated corpus is red on this rule today"). Both stopped being true at `09b8be8`:
      SPEC-F2's corpus test is green and its control is green. What the ledger still cannot do is
      reproduce that proof — a row carries one wait, not the two orders it might have come from — which is
      why the direct read below is the router's own displacement record (#513) and the wait-by-tier figures
      are printed as the confounded proxy they are.
    """
    tiers = {str(getattr(r.key_priority, "value", r.key_priority)) for r in rows if r.key_priority}
    if not tiers:
        return Check(
            spec="SPEC-F2", title="priority decides, hold or no hold",
            ruling="'Priority decides' — a higher-tier request wins the freed slot ahead of the "
                   "machine's turn order (#472).",
            how="wait split by the key's tier (`queue_wait_ms` + `residency_wait_ms`)",
            verdict=NODATA, summary="the read carried no key tier, so priority cannot be measured",
            hints=["the requests row carries `key_priority` since #471, so this means the build "
                   "measured predates it: run against a current router, or use --data-dir",
                   "a window with only keyless traffic (#208) records no tier either",
                   "the simulated corpus is where this rule is proven (`tests/test_design_fairness.py`: "
                   "both rigs green since #473 item 1). This check is the live counterpart, and what it "
                   "can say is bounded by what this window's traffic actually decided"],
        )
    cap_s = float(knobs.get("conv_residency_hold_cap_s") or DEFAULT_HOLD_CAP_S)
    cap_ms = cap_s * 1000.0
    disp_on, disp_source = _displacement_switch(knobs)
    by_tier: dict[str, dict[str, Any]] = {}
    for tier in sorted(tiers):
        cohort = [r for r in rows if str(getattr(r.key_priority, "value", r.key_priority)) == tier]
        # The population the ruling is about: attempts that had to wait for a slot at all. An admission
        # onto an empty queue is not evidence for or against anyone's rank, and mixing those rows in is
        # what made every tier read 0 ms and the comparison read as a gap (#622).
        queued = [r for r in cohort if (r.queue_wait_ms or 0) > 0]
        held = [r for r in cohort if r.hold_wait_ms > 0]
        by_tier[tier] = {
            "rows": len(cohort),
            "queued_rows": len(queued),
            "wait_ms": _pct(cohort, lambda r: (r.queue_wait_ms or 0) + r.hold_wait_ms),
            "queued_wait_ms": _pct(queued, lambda r: r.queue_wait_ms or 0),
            "holds": len(held),
            "hold_wait_ms": _pct(held, lambda r: r.hold_wait_ms),
            "holds_at_cap": sum(1 for r in held if r.hold_wait_ms >= cap_ms * 0.98),
        }

    # The direct read: the router's own record that a rank decided an order (#513). A caller that paid a
    # residency hold and was then sent back to the tail by an arrival it outranks is the exact shape the
    # stand built for this (#473 item 1) exists to prevent, and the victim's own row is enough to see it.
    pushed = [r for r in rows if (r.queue_times_displaced or 0) > 0]
    held_pushed = [r for r in pushed if r.hold_wait_ms > 0]
    held_pushed_down = sum(1 for r in held_pushed
                           if r.queue_pushed_by_rank is not None
                           and r.queue_pushed_by_rank < _row_rank(r))
    held_pushed_badly = [r for r in held_pushed
                         if r.queue_pushed_by_rank is not None
                         and ladder_band(_row_rank(r)) < ladder_band(r.queue_pushed_by_rank)]

    top = next((t for t in by_tier if t.lower() == "high"), None)
    others = [t for t in by_tier if t != top]
    p50 = {t: v["queued_wait_ms"]["p50"] for t, v in by_tier.items()}
    rivals = [t for t in others if p50[t] is not None
              and by_tier[t]["queued_rows"] >= MIN_QUEUED_PER_TIER]
    comparable = (top is not None and p50[top] is not None
                  and by_tier[top]["queued_rows"] >= MIN_QUEUED_PER_TIER and bool(rivals))
    def _labelled(tiers: list[str]) -> str:
        """`medium 7,010 ms, low 10,166 ms` — the same figures, in one line."""
        return ", ".join(f"{t} {_fmt_ms(p50[t])}" for t in tiers)

    tier_line = ", ".join(
        f"{t} queued median {_fmt_ms(p50[t])} over {by_tier[t]['queued_rows']} of {by_tier[t]['rows']} "
        f"row(s), {by_tier[t]['holds']} hold(s) ({by_tier[t]['holds_at_cap']} at the {cap_s:.0f} s cap)"
        for t in by_tier)
    metrics = {
        "by_tier": by_tier, "cap_s": cap_s, "min_queued_per_tier": MIN_QUEUED_PER_TIER,
        "rows_that_queued": sum(1 for r in rows if (r.queue_wait_ms or 0) > 0),
        "waiters_pushed": len(pushed),
        "held_waiters_pushed": len(held_pushed),
        "held_pushes_ranked_below_the_pushed": held_pushed_down,
        "held_pushes_from_a_lower_band": len(held_pushed_badly),
        "displacement_enabled": disp_on, "switch_source": disp_source,
    }

    def _check(verdict: str, summary: str, hints: list[str]) -> Check:
        return Check(
            spec="SPEC-F2", title="priority decides, hold or no hold",
            ruling="'Priority decides' — a higher-tier request wins the freed slot ahead of the machine's "
                   "turn order (#472).",
            how=("rows that paid a residency hold against the router's own displacement record "
                 "(`queue_times_displaced`, `queue_pushed_by_rank`), then `queue_wait_ms` split by the "
                 f"key's tier over the attempts that queued at all, with holds at "
                 f"`conv_residency_hold_cap_s = {cap_s:.0f} s` per tier"),
            verdict=verdict, summary=summary, metrics=metrics, hints=hints,
        )

    load_hint = ("the queued-median read is confounded by traffic shape: a tier that arrives when the "
                 "queue is empty waits less than one that arrives into a full one, and this window's "
                 "offered load is not the ruling. Confirm with a `scripts/loadtest stress` pass above "
                 "the fleet's summed `max_concurrent`, which makes the router record the rank decision "
                 "itself")
    # A displacement count that never touched a held caller tested #513's rank order, not the half of
    # this ruling that #473 item 1 is about, and every summary has to say which it measured.
    hold_note = (
        "" if not pushed else
        (f" {len(held_pushed)} of {len(pushed)} pushed waiter(s) were paying a residency hold."
         if held_pushed else
         " No pushed waiter was paying a residency hold, so this window tested #513's rank order and "
         "left the hold half untested.")
    )
    if held_pushed_badly:
        return _check(
            GAP,
            f"{len(held_pushed_badly)} of {len(held_pushed)} held waiter(s) were pushed out of their "
            f"place by an arrival in a lower band than their own — the stand built for this is not "
            f"holding. {tier_line}",
            ["a band crossing means low-tier traffic pushed upper-tier traffic, which the ladder never "
             "allows", load_hint],
        )
    if held_pushed_down:
        return _check(
            MATCH,
            f"{held_pushed_down} of {len(held_pushed)} held waiter(s) were pushed, and every push came "
            f"from traffic that outranks them: a held caller kept its place against traffic it outranks. "
            f"{tier_line}{hold_note}",
            ["the displacement record is the direct read; the queued medians beside it are the proxy",
             load_hint],
        )
    if comparable:
        worse = [t for t in rivals if p50[t] <= p50[top]]
        better = [t for t in rivals if p50[t] > p50[top]]
        if len(worse) == len(rivals):
            return _check(
                GAP,
                f"among the attempts that actually queued, the top tier waited {_fmt_ms(p50[top])} "
                f"median against every tier below it ({_labelled(rivals)}) — priority is not deciding. "
                f"{tier_line}{hold_note}",
                [load_hint,
                 "the router recorded no displacement on a held waiter here, so this verdict comes from "
                 "the wait figures alone" if not held_pushed else
                 "a displacement record beside this one says more about the ruling than these medians"],
            )
        if worse:
            return _check(
                INFO,
                f"partly inverted: the top tier waited {_fmt_ms(p50[top])} median, more than "
                f"{_labelled(worse)} and less than {_labelled(better)}. A one-rung ladder (#386 ruling 2) "
                f"puts an owner's Medium above a stranger's High, so a tier waiting longer than another "
                f"is not by itself the ruling failing. {tier_line}{hold_note}",
                [load_hint, "an owner ranked inside its own pair legitimately waits less than a "
                            "stranger's High request, and the row does not record ownership at the "
                            "instant of the award (#497)"],
            )
        return _check(
            INFO,
            f"among the attempts that actually queued the top tier waits least: {tier_line}. Reported as "
            f"`info`, not `match`: waiting less than the tiers below is what this window's traffic did, "
            f"which is not the same as the fleet being made to rank.{hold_note}",
            [load_hint],
        )
    if pushed or held_pushed:
        return _check(
            INFO,
            f"{len(pushed)} waiter(s) were pushed by a better-ranked arrival, {len(held_pushed)} of them "
            f"paying a residency hold, and no tier cohort reached {MIN_QUEUED_PER_TIER} queued attempts, "
            f"so neither the direct read nor the wait figures can decide this ruling: {tier_line}",
            ["a window with displacements but no held waiter among them tested #513, not #473 item 1",
             "a displacement the residency figures never matched may mean the push ran inside one rung, "
             "which #386 ruling 2 allows and this read cannot tell from a rank alone",
             load_hint],
        )
    return _check(
        NODATA,
        f"nothing to decide: {len(rows)} row(s), {metrics['rows_that_queued']} of them waited for a "
        f"slot, {len(pushed)} displacement(s) recorded, and no tier cohort reached "
        f"{MIN_QUEUED_PER_TIER} queued attempts to compare: {tier_line}",
        ["a verdict here would be comparing medians of 0 ms: an admitted-immediately attempt says "
         "nothing about rank (#622)",
         "make the fleet contend to measure this — `scripts/loadtest stress` with `--concurrency` above "
         "the summed `max_concurrent`",
         "the simulated corpus is where this rule is proven (`tests/test_design_fairness.py`, both rigs "
         "green since #473 item 1)"],
    )


# --------------------------------------------------------------------------- SPEC-S1
async def _db_boot_boundaries(gap_s: float) -> list[float]:
    """Boot boundaries from the metrics snapshot loop, which runs whether or not traffic does.

    That is what makes it a restart detector rather than an idleness detector: `ServerMetrics` rows
    are written every `health_check_interval_s` (60 s by default — the same cadence `main.py` hands
    `metrics_snapshot_loop`) by a task inside the process, so a stretch of them missing means the
    process was not running, while a quiet fleet keeps writing them. The ledger cannot say this — no
    rows is exactly what an idle fleet looks like — so the admin-API path, which cannot see the table,
    falls back to the weaker read and says which it used.
    """
    from buncha_ai.models import ServerMetrics

    factory = get_session_factory()
    async with factory() as session:
        stamps = list((await session.exec(
            select(ServerMetrics.ts)
            .where(ServerMetrics.ts >= utcnow() - timedelta(days=30))
            .distinct()
            .order_by(ServerMetrics.ts)
        )).all())
    marks = [_aware(s).timestamp() for s in stamps]
    return [b for a, b in itertools.pairwise(marks) if b - a >= gap_s]


def check_score_persistence(rows: list[Row], *, gap_s: float, window_s: int = 300,
                            boots: list[float] | None = None) -> Check:
    """SPEC-S1: what a boot still costs, now that the routing scores survive it.

    The ruled half — that the scores should be reloaded at boot — is built (#490) and asserted in the
    simulated corpus, where a restart can be created and measured. So is the 1 h error window, which
    took counts of its own to survive (#491: `ServerMetrics.ok_1h`/`bad_1h`, since a lone ratio has
    no denominator to rebuild a rolling window from). On the live fleet this check asks the question
    a restart can actually answer from a ledger: is the traffic right after a boot measurably worse
    than the traffic right before it? Whatever gap remains is the cost of the state no snapshot can
    carry — the models an engine has to load back up, and the residency a warm machine had built —
    not the ranking, which now comes back.

    The guard cannot see which build a router runs, so on a deployment older than #490 the discarded
    scores are part of what this prices too; that is why the summary quotes the measured delta rather
    than a verdict about the fix.

    `boots` is the trustworthy list, from the metrics snapshot loop; without it boundaries are
    stretches with no ledger rows at all, which an idle fleet produces identically to a restart. The
    count is labelled with which of the two was used, because "29 restarts in six hours" is the kind
    of number nobody should read as a deploy history.
    """
    if len(rows) < 20:
        return Check(
            spec="SPEC-S1", title="the fleet starts warm, not cold",
            ruling="Ranking scores survive a restart (#386 ruling 5).",
            how="boot boundaries found as ledger gaps, against the wait and error rate in the "
                "minutes after each one versus the hour before it",
            verdict=NODATA, summary="too few rows to tell a restart from a quiet stretch",
        )
    timeline = sorted(rows, key=lambda r: r.start_s)
    if boots is not None:
        source = "gaps in the metrics snapshot loop, which is a restart"
        boundaries = [(b - gap_s, b) for b in boots]
    else:
        source = (f"stretches of {gap_s:g} s with no ledger rows, which cannot tell a restart from "
                  f"an idle fleet")
        boundaries = [(a.start_s, b.start_s) for a, b in itertools.pairwise(timeline)
                      if b.start_s - a.start_s >= gap_s]
    if not boundaries:
        return Check(
            spec="SPEC-S1", title="the fleet starts warm, not cold",
            ruling="Ranking scores survive a restart (#386 ruling 5).",
            how=f"boundaries from {source}, against the wait in the minutes after each versus the "
                "hour before",
            verdict=INFO,
            summary=("no boundary in the window — either nothing restarted or the fleet was never "
                     "idle enough for that to show"),
        )
    costs = []
    for _, boot in boundaries:
        after = [r for r in timeline if boot <= r.start_s < boot + window_s]
        before = [r for r in timeline if boot - 3600 <= r.start_s < boot - 60]
        if len(after) < 3 or len(before) < 10:
            continue
        costs.append({
            "boot": datetime.fromtimestamp(boot, UTC).strftime("%Y-%m-%d %H:%M"),
            "wait_after_ms": round(statistics.fmean(r.waited_ms for r in after), 1),
            "wait_before_ms": round(statistics.fmean(r.waited_ms for r in before), 1),
            "served_before": len(before),
            "error_rate_after": _share(sum(1 for r in after if r.status >= 400), len(after)),
            "error_rate_before": _share(sum(1 for r in before if r.status >= 400), len(before)),
            "served_after": len(after),
        })
    if not costs:
        return Check(
            spec="SPEC-S1", title="the fleet starts warm, not cold",
            ruling="Ranking scores survive a restart (#386 ruling 5).",
            how=f"boundaries from {source}, against the wait after each versus before",
            verdict=INFO, summary=f"{len(boundaries)} boundary/boundaries found, none with enough "
                                  f"traffic on both sides to price",
            metrics={"boundaries": len(boundaries), "gap_threshold_s": gap_s},
        )
    # A ratio needs a baseline that actually waited. The window before a boot is, by construction, a
    # stretch the fleet got through without queueing — so dividing by its mean turn "2538x worse"
    # out of a 0 ms baseline. Where the before-window had no waiting, the absolute millisecond
    # difference is the only honest figure, and it is published beside the ratio rather than behind it.
    priced = [c for c in costs if c["wait_before_ms"] >= 100.0]
    ratio = (statistics.fmean(c["wait_after_ms"] / c["wait_before_ms"] for c in priced)
             if priced else None)
    absolute = statistics.fmean(c["wait_after_ms"] - c["wait_before_ms"] for c in costs)
    metrics = {"boundaries": len(boundaries), "priced": len(costs),
               "priced_with_a_waiting_baseline": len(priced), "gap_threshold_s": gap_s,
               "boundary_source": source, "mean_wait_delta_ms_after_before": round(absolute, 1),
               "boot_cost": costs,
               "mean_wait_ratio_after_before": round(ratio, 2) if ratio is not None else None}
    return Check(
        spec="SPEC-S1", title="the fleet starts warm, not cold",
        ruling="Ranking scores survive a restart (#386 ruling 5).",
        how=f"boundaries from {source}, then the mean wait in the five minutes after each against "
            "the mean in the hour before it. A proxy by necessity: the mechanism is asserted in the "
            "simulated corpus, this prices it",
        verdict=INFO if (ratio is not None and ratio > 1.2) or absolute > 5000 else MATCH,
        summary=(f"{len(costs)} boot(s) priced: traffic waited {absolute:+.0f} ms more on average "
                 f"in the five minutes after a boot than in the hour before it, "
                 + (f"a {ratio:.2f}× multiple" if ratio is not None else
                    "with no ratio quoted because no pre-boot window had any waiting to compare "
                    "against")
                 + f" ({source})"),
        metrics=metrics,
        hints=["a positive delta is what a boot still costs after #490 reloaded the scores at startup: "
               "models to bring back up, and the 1 h error-rate window to re-earn. The guard cannot see "
               "the build under test, so on a router older than #490 the discarded scores are part of "
               "this figure too"]
              + ([] if priced else ["no boot here had a baseline that was waiting, so only the "
                                    "absolute millisecond difference means anything"])
              + ([] if boots is not None else [
                  "boundaries here are ledger silence: read with --data-dir to get the real ones"]),
    )


# --------------------------------------------------------------------------- report
def run_checks(rows: list[Row], meta: dict[int, dict[str, Any]], args, *,
               boots: list[float] | None = None) -> list[Check]:
    checks = [
        check_queue_shape(rows, meta),
        check_start_or_wait(rows),
        check_priority(rows, meta),
        check_model_thrash(rows, meta, args.knobs,
                           min_turns_per_swap=args.min_turns_per_swap,
                           max_swaps_per_hour=args.max_swaps_per_hour,
                           lease_s=args.model_lease_s, release_s=args.model_lease_release_s),
        check_prefill_thrash(rows, cold_resume_ms=args.cold_resume_ms),
        check_pin_flip(rows, args.knobs),
        *check_residency_rules(rows, args.knobs),
        check_residency_asked(rows, meta),
        check_fairness(rows, meta, args.knobs,
                       slice_s=args.slice_seconds, floor_replies=args.slice_floor_replies),
        check_slice_boundary(rows, meta, args.knobs,
                             slice_s=args.slice_seconds, floor_replies=args.slice_floor_replies),
        check_priority_holds(rows, args.knobs),
        check_refusals(rows),
        check_displacement(rows, args.knobs),
        check_queue_full_hops(rows),
        check_score_persistence(rows, gap_s=args.restart_gap_s, boots=boots),
    ]
    wanted = {s.upper() for s in args.spec} if args.spec else None
    return [c for c in checks if not wanted or c.spec.upper() in wanted]


def render_text(checks: list[Check], *, window: str, since: datetime, until: datetime,
                rows: int, servers: int, baseline: dict | None) -> str:
    lines = [f"# Queueing design guards — window {window} "
             f"({since:%Y-%m-%d %H:%M} to {until:%Y-%m-%d %H:%M} UTC)",
             f"rows {rows} | servers with traffic {servers} | checks {len(checks)}", ""]
    counts: dict[str, int] = {}
    for c in checks:
        counts[c.verdict] = counts.get(c.verdict, 0) + 1
    lines.append("  ".join(f"{v} {counts[v]}" for v in (MATCH, GAP, INFO, NODATA) if counts.get(v)))
    lines.append("")
    for c in checks:
        lines.append(f"[{c.verdict.upper():6}] {c.spec} — {c.title}")
        lines.append(f"  ruled:    {c.ruling}")
        lines.append(f"  measured: {c.summary}")
        lines.append(f"  method:   {c.how}")
        for key, value in c.metrics.items():
            if isinstance(value, dict) and value and all(isinstance(v, dict) for v in value.values()):
                for name, sub in sorted(value.items()):
                    parts = " ".join(f"{k}={v}" for k, v in sub.items())
                    lines.append(f"    {name}: {parts}")
            elif isinstance(value, list) and value and isinstance(value[0], dict):
                for item in value[:5]:
                    lines.append("    " + " ".join(f"{k}={v}" for k, v in item.items()))
            elif isinstance(value, dict):
                lines.append(f"    {key}: " + " ".join(f"{k}={v}" for k, v in value.items()))
            else:
                lines.append(f"    {key}: {value}")
        for hint in c.hints:
            lines.append(f"    → {hint}")
        if baseline:
            delta = _delta(c, baseline)
            if delta:
                lines.append("    vs baseline: " + "; ".join(delta))
        lines.append("")
    return "\n".join(lines)


def _delta(check: Check, baseline: dict) -> list[str]:
    """Named numbers this run has in common with the saved one, as movements."""
    previous = next((c for c in baseline.get("checks", []) if c.get("spec") == check.spec), None)
    if not previous:
        return []
    out = []
    for key, value in check.metrics.items():
        old = previous.get("metrics", {}).get(key)
        if isinstance(value, (int, float)) and isinstance(old, (int, float)) and value != old:
            out.append(f"{key} {old} → {value}")
    if check.verdict != previous.get("verdict"):
        out.append(f"verdict {previous.get('verdict')} → {check.verdict}")
    return out


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.queue_guard",
        description="Measure the live fleet against the queueing design (#467).",
    )
    parser.add_argument("--window", default="24h", help="1h | 6h | 24h | 7d | 30d | hours (default 24h)")
    parser.add_argument("--data-dir", help="router data directory (read the ledger directly)")
    parser.add_argument("--base", help="router base URL, for the admin API path")
    parser.add_argument("--token-file", help="file holding the admin bearer token")
    parser.add_argument("--server", action="append", default=[],
                        help="restrict to a server, by id or name (repeatable, ledger path)")
    parser.add_argument("--spec", action="append", default=[],
                        help="run only these SPEC ids (repeatable)")
    parser.add_argument("--min-turns-per-swap", type=float, default=DEFAULT_MIN_TURNS_PER_SWAP,
                        help=f"SPEC-M1 floor (default {DEFAULT_MIN_TURNS_PER_SWAP})")
    parser.add_argument("--max-swaps-per-hour", type=float, default=DEFAULT_MAX_SWAPS_PER_HOUR,
                        help=f"SPEC-M1 rate bound (default {DEFAULT_MAX_SWAPS_PER_HOUR})")
    parser.add_argument("--model-lease-s", type=float, default=DEFAULT_MODEL_LEASE_S,
                        help=f"SPEC-M1/SPEC-M4 lease the guard measures against "
                             f"(default {DEFAULT_MODEL_LEASE_S}, the #478 ruling). The router's own "
                             f"`model_lease_s` wins when it has one")
    parser.add_argument("--model-lease-release-s", type=float, default=DEFAULT_MODEL_LEASE_RELEASE_S,
                        help=f"SPEC-M1 silence release that justifies an early hand-over "
                             f"(default {DEFAULT_MODEL_LEASE_RELEASE_S}, the #478 ruling)")
    parser.add_argument("--slice-seconds", type=float, default=DEFAULT_SLICE_S,
                        help=f"SPEC-F1/SPEC-F3 wall clock a run of service ends at — the only upper "
                             f"bound since #664 (default {DEFAULT_SLICE_S}, the #480 ruling as #664 "
                             f"restates it). The router's own `conv_residency_window_s` wins when this "
                             "reader can see it")
    parser.add_argument("--slice-floor-replies", type=int, default=DEFAULT_SLICE_FLOOR_REPLIES,
                        help=f"SPEC-F1/SPEC-F3 replies below which a run may not be cut, and which its "
                             f"run must reach before the clock ends it (#664 rules the two together: "
                             f"window AND floor; default {DEFAULT_SLICE_FLOOR_REPLIES}, the #480 floor)")
    parser.add_argument("--cold-resume-ms", type=float, default=DEFAULT_COLD_RESUME_MS,
                        help="a warm-gate window above this says a prefix was lost")
    parser.add_argument("--restart-gap-s", type=float, default=300.0,
                        help="missing metrics snapshots (or, on the API path, ledger silence) that "
                             "count as a boot boundary")
    parser.add_argument("--baseline", help="compare against a previously saved --json report")
    parser.add_argument("--out", help="write the JSON report here")
    parser.add_argument("--json", action="store_true", help="print JSON instead of text")
    parser.add_argument("--strict", action="store_true", help="exit 1 if any check reports a gap")
    args = parser.parse_args()

    if not args.data_dir and not args.base:
        parser.error("pass --data-dir (local ledger) or --base/--token-file (remote admin API)")
    args.knobs: dict[str, Any] = {}   # filled per path below: the router's settings, or its overrides
    if args.data_dir:
        # Set before any session factory is built: the ledger path reads the same database the router
        # writes, and `buncha_ai.db` resolves it from this variable.
        os.environ["BUNCHA_AI_DATA_DIR"] = os.path.abspath(args.data_dir)

    until = utcnow().replace(tzinfo=UTC)
    since = until - parse_window(args.window)
    report: dict[str, Any] = {"window": args.window, "since": since.isoformat(),
                              "until": until.isoformat()}

    async def _go() -> None:
        boots: list[float] | None = None
        if args.base:
            token = pathlib_token(args.token_file)
            server_ids: list[int] = []
            rows = await _read_api(args.base, token, since, until, server_ids or None)
            meta = await _api_server_meta(args.base, token)
            meta = {sid: m for sid, m in meta.items()
                    if not args.server or m["name"] in args.server or str(sid) in args.server}
            # #470: the live projection rides the same meta dict. A machine the API does not answer
            # for keeps no key rather than an empty map, so "not read" and "read, holds nothing" stay
            # two different things in SPEC-Q1.
            startability = await _api_startability(args.base, token)
            for sid, m in meta.items():
                if sid in startability:
                    m["startability"] = startability[sid]
            # The ruling thresholds come from the router being measured, when it will tell us them.
            args.knobs = await _api_settings(args.base, token)
        else:
            server_ids = await _resolve_servers(args.server) or None
            rows = await _read_db(since, until, server_ids)
            rows = [r for r in rows if not r.router_work]
            meta = await _db_server_meta({r.server_id for r in rows if r.server_id})
            boots = await _db_boot_boundaries(args.restart_gap_s)
            args.knobs = await _db_settings()
            await dispose_engine()
        report["settings_seen"] = sorted(args.knobs)
        checks = run_checks(rows, meta, args, boots=boots)
        report["rows"] = len(rows)
        report["servers"] = len({r.server_id for r in rows if r.server_id})
        report["checks"] = [c.as_dict() for c in checks]

    asyncio.run(_go())

    baseline = None
    if args.baseline:
        with open(args.baseline) as fh:
            baseline = json.load(fh)
    text = render_text(
        [Check(**dict(c.items())) for c in report["checks"]],
        window=args.window, since=_aware(report["since"]), until=_aware(report["until"]),
        rows=report["rows"], servers=report["servers"], baseline=baseline,
    )
    if args.out:
        with open(args.out, "w") as fh:
            json.dump(report, fh, indent=2)
    print(json.dumps(report, indent=2) if args.json else text)

    gaps = [c["spec"] for c in report["checks"] if c["verdict"] == GAP]
    raise SystemExit(1 if (args.strict and gaps) else 0)


def pathlib_token(path: str | None) -> str:
    """Read the admin token from a file, or from the environment if no file was given.

    The token is never printed, and a missing one stops the run rather than sending anonymous
    requests that would come back 401 and read as "no data".
    """
    if path:
        with open(path) as fh:
            return fh.read().strip()
    value = os.environ.get("BUNCHA_AI_ADMIN_TOKEN")
    if not value:
        raise SystemExit("no admin token: pass --token-file or set BUNCHA_AI_ADMIN_TOKEN")
    return value


if __name__ == "__main__":
    main()
