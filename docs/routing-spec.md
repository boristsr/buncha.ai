# Routing, queueing and prioritisation — the design intent

This file states **what the queue was asked to do**, and whether the code does it. It is not the
current-state contract: that is [`routing.md`](routing.md), which describes the router as it is, in
the order a request travels it, and is pinned to the code by `tests/test_docs_currency.py`.
[#309](https://github.com/boristsr/buncha.ai/issues/309) is the decision log. This file
sits above both: it says what "correct" means, so that a green suite is not mistaken for the system
being right.

The gap this closes is the one #467's body names: 2,653 tests, several of which photograph today's
behaviour, so a passing run is not evidence the design is met. #409's ladder is the example — guarded
by tests, never stated as a rule.

## What this is not

- **Not a second current-state document.** Where a `SPEC-*` entry says what happens today, it is
  because a reader needs to know the distance between intent and code. If those two disagree about
  what happens, `routing.md` wins, and this file's *status* line is the thing that is stale.
- **Not the decision log.** Rulings are quoted here with their source, but why a ruling was made, and
  every reversal, lives on #309. A reversal still needs the maintainer, per `AGENTS.md`'s triage rule.
- **Not the tuning guide.** Defaults and knobs are `routing.md` §13 and the Settings page.

## Reading an entry

| Field | Meaning |
|---|---|
| **id** | `SPEC-<facet><n>`, stable. The simulated-fleet test, the live guard's check, this entry and any ticket about the behaviour all carry the same id. A failure reads as "the router does not do what was ruled", not "a test broke". |
| **ruled** | The maintainer's words, quoted, with where they were recorded. |
| **status** | `implemented` · `partial` · `not built` · `contradicted` · `decision pending`. |
| **today** | Where the behaviour actually lives — file, setting, or *nowhere*. |
| **proves it** | The simulated-fleet test (asserts the design on traffic built to make the rule bite) and the live guard check (measures the real fleet's ledger). Both are on-demand; neither runs in the suite's normal loop beyond the design corpus itself. |

`contradicted` is the strongest word here and gets used deliberately: the code does something the
maintainer has ruled against, and the corpus test for it is **red by design**, marked
`xfail(strict=False)` naming the spec id. Red is the point. Nothing is deleted or weakened to make a
ruled expectation pass.

### Facets

`Q` queue shape · `P` priority and ownership · `M` model thrash · `C` conversation/prefix thrash ·
`R` refusal posture · `S` state across time (restarts) · `F` fairness.

---

## SPEC-Q1 — one global queue feeding machines as their slots free up

> "Yes, I think I want a global queue that just feeds machines as slots free up. I'm not sure where
> the queue per machine came from." — #386 comment 14113, ruling 1

**Status:** contradicted.

**Today.** Each machine holds its own wait queue (`WaitQueue`, `routing/scheduler.py`) and selection
is per-machine. `fleet_wide_queue_enabled` is `false` (`config.py:365`), and even when on it changes
the *comparing key*, not the candidate set: `ServerScheduler._pop_next` selects with `where=_is_here`.
So a request parked for machine A stays parked for machine A while machine B's slot sits empty. #393
("One fleet-wide dispatch queue") is the open implementation ticket, with #397 as its prerequisite;
#386 ruling 1 confirms the direction #393 was already arguing.

Comment 13300 states the reason for the ruling, and it is worth keeping attached to it: *"I have a
feeling this is just prematurely assigning a request that could quite easily go to another box under
the right conditions. By assigning it early to a per machine queue, I feel like it would miss those
opportunities."* The per-machine queue is therefore not a scheduling optimisation to be tuned, but an
assignment decision made too early. Comment 13300's general questions add the shape: per-server
queues *"should be soft references, not hard queues"*, and if a machine goes offline *"those requests
just silently go back to the main queue"*.

**Proves it.**
- Simulated: `tests/test_design_queue_shape.py::test_a_slot_freed_on_any_machine_is_awarded_to_the_waiter_the_fleet_queue_prefers`
  — scheduler-level, real `WaitQueue` and real award path. **xfail (SPEC-Q1).** Measured: the waiter
  stayed parked while a second machine's slot sat empty.
- Live: `scripts/queue_guard.py` SPEC-Q1, which counts the router's *own* counterfactual — #315's
  shared-backlog shadow writes a verdict on the row whenever one fleet-wide queue would have handed
  the freed slot to someone else. `cross_server` names a better-ranked waiter in another machine's
  queue; `idle_fill` names a slot that went unused while a waiter elsewhere was entitled to it.

**Measured on the real fleet (24 h to 2026-11-25 12:24 UTC, https://router.example): gap.**
76 of 1286 evaluated awards (5.9 %) were `idle_fill`: mean wait 84.2 s, median 47.4 s, max 300.2 s. Read
row by row (`--json`, then the `idle_fill` rows) every one of them carries
`backlog_alt_rank=5` and `backlog_alt_startable=unknown`, every one wants
`qwen3.8-flash-next-iq3_xxs`, and they land almost entirely on `box-anon`, which advertises one
model; several are `499 client_cancelled` after a 300 s wait.

That `unknown` is the finding, not a footnote. It means *not recorded*, not *could not start*: the
shadow never learned whether the machine that went idle could have **begun** the missed waiter's
model. #397 added `backlog_alt_startable` precisely to separate "a waiter was reachable here by rule"
from "this slot went unused while a request that could have run here sat elsewhere" — and on every
one of these rows the router cannot answer which it was. Two separate facts follow, and they are not
the same ticket: the award is machine-local (this entry), and the startability column that would let
the miss be interpreted is not populated on this path — **every row says `unknown`**, which
is #470, logged from this measurement and not yet investigated. Until it is answered, SPEC-Q1's live
number means "a waiter was missed", not "a waiter was missed *avoidably*".

---

## SPEC-P1 — ownership lifts a request one tier and no further

> "Largely the server owner never gets punished for sharing their system, only their low priority
> stuff should get outranked by high and medium priority requests from others. So that means: Owner
> High, Owner Medium, Other High, Other Medium, Owner Low, Other Low." — #386 comment 14113, ruling 2

**Status:** contradicted — ruled, not implemented as stated.

The ladder is now the rule, which **supersedes #393** (rank dominates, ownership only breaks ties
within a rank) and **reverses `routing.md` §11** as shipped (the owner is served first *on their own
machine*, outranking rank itself). #386 comment 14113 records the maintainer's approval of both
reversals; #309 gets the log entry when the code moves, per §11's own rule. Until then three
statements exist in the record and the ladder is the one to code against.

Note what the ladder is *not*: it is not "owner first". It is "owner moves up exactly one rung, and
loses only to a higher rung, never to a stranger on their own machine's rung". A stranger's High beats
an owner's Low; an owner's Medium beats a stranger's Medium.

**Today.** §11's per-machine owner pass (`_pick_reason` → `REASON_OWNER`, `routing/scheduler.py:727`)
— ownership outranks rank on the owner's own box. Nothing implements the six-rung ordering.

**Proves it.**
- Simulated: `tests/test_design_priority.py::test_ownership_lifts_a_request_one_tier_and_no_further`.
  **xfail (SPEC-P1).** The failure text prints both orders: what was awarded, and the ruled ladder.
- Live: `scripts/queue_guard.py` SPEC-P1. Two halves. #315's `owner_pass` verdict is the ledger's own
  instrument for this exact rule — it is recorded only when §6.2's owner pass beat what a global queue
  ranked or timed first. The observable half (median wait for owners against strangers, and across
  tiers) needs `key_priority` and the machine's owner, and neither `GET /admin/api/v1/analytics/requests`
  (which carries the caller's `username` but not their tier) nor `GET /admin/api/v1/servers` (which
  carries `share_scope` but no owner) supplies them, so on the API path this half reports `nodata` with
  that reason rather than guessing. Read it with `--data-dir` on the router's own box and both halves
  run. The gap is logged as **#471**: a ruled reversal with no remote instrument cannot be told apart
  from a bug.

  Live 24 h: no `owner_pass` verdicts at all, across 1,286 awards the shared-backlog shadow did
  evaluate — so the instrument was running and no award in that window was decided by the owner pass.
  Read that as "the rule never had a chance to bite in this window", not as compliance.

---

## SPEC-P2 — the key's tier bounds the ladder; the asked priority orders within a tier

> "The request is clamped by the key tier, and the header orders within that tier." — comment 13300,
> step 1, correcting the framing in #402

**Status:** implemented. This is the half of the priority story that is built, and it is guarded
regardless of where SPEC-P1 lands.

**Today.** `key_priority` clamps; the `x-priority` header orders within the clamped tier (#402). The
one standing oddity comment 13300 flagged — that a key's tier and the header can disagree and the tier
wins — is the clamp working as ruled, not a bug.

**Proves it.** `tests/test_design_priority.py::test_the_key_tier_and_the_priority_asked_for_decide_order_within_one_account`
— **green control**, deliberately kept green so a red design run still shows the mechanism that works.

---

## SPEC-M1 — model time-slices: run a model long enough for its load to pay

> "2–3 minute slices, load different model, another 2–3 minute slice if queue still has request. 10s
> quiet grace period of no requests for that model before yielding model early. What rate cap? I think
> this serves the function of the rate cap so we don't need a rate cap, as one kind of effectively
> falls out of this mechanism." — #386 comment 14113, ruling 4

The same mechanism in the earlier feedback, in more words: *"if requests are queuing for a model, and
this server could serve it, but it's serving another model at the moment, at some point, after say 2-3
minutes, we swap models and drain the queue for that model for 2-3 minutes, then swap back to keep
serving the first model. In this case both models get served, but we don't pay a model load request
every single message... 10 seconds grace period to get another request in before an empty queue allows
a model swap"* — comment 13300, step 13.

**Status:** not built (the slices), with a rate axis ruled for retirement. Sequencing note below.

**Two slices, one shape, one undecided unit.** This entry slices a machine by **model**;
SPEC-F1 slices it by **conversation**. They are the same ruling's two faces — bound how long one thing
keeps the machine, so that whatever is waiting next does not wait indefinitely — and they must be bounded
in the same unit, because a machine switches models *and* conversations with the same kind of cost: a
model load, or a re-prefill, paid between turns rather than during one. #472 has not settled that unit
yet (see SPEC-F3), so neither slice has one, and the numbers quoted here (2–3 minutes) are the
maintainer's, not an implementation's.

**Today.** No slices exist. What exists is #400's rate axis: `model_swap_cooldown_max_swaps = 12`
router-caused swaps per machine per `model_swap_cooldown_window_s = 300`, `model_swap_cooldown_s = 60.0`,
and `model_swap_quiet_period_s = 10.0` — the 10 s grace from the ruling is already the shipped number,
so the missing piece is the slice, not the grace.

**The sequencing, because getting it backwards is a regression.** A cap of 12 swaps per 300 s permits a
swap every 25 s: today's cap is **looser** than a 2–3 minute slice, so retiring it before the slice
mechanism exists removes the only thing standing between a fleet and swap-storming. The cap goes when
the slice lands, not first. #407 (no off value for the cap) is a symptom of the same shape.

**Proves it.** Three tests, because "slices" is one rule with three observable faces:
- `tests/test_design_thrash.py::test_a_model_slice_keeps_its_model_loaded_long_enough_to_be_worth_loading`
  — **xfail (SPEC-M1, residence half).** Turns per model load on a one-model box. Measured: the agent
  turns needed one load per turn.
- `tests/test_design_thrash.py::test_a_one_model_machine_gives_every_waiting_model_its_turn` —
  **green control** (coverage half): every model with waiting traffic is served, no model starves. A
  slice must not become a starvation machine, and this is the test that says so.
- `tests/test_design_thrash.py::test_the_waiting_an_agent_pays_does_not_depend_on_which_model_it_wants`
  — **xfail (SPEC-M1, fairness half):** the agent-visible cost. Measured against the fleet's own ledger:
  `scripts/queue_guard.py` SPEC-M1 reads the ledger's service order — served turns between changes of
  resident model per single-model machine — and prices the changes with `warm_gate_ms`, the load window
  the router watched itself sit in (#211), which is a measured figure rather than an estimate.

  Live 24 h: **`nodata`.** Every machine carrying traffic has `single_model_mode` off — the ruled shape
  (one resident model while several are wanted) does not occur on this fleet, so no live traffic can
  show a slice. `discovery_single_model_verdict` (#255) is what keeps `single_model_mode` off on
  one-model boxes. This entry cannot go green on the live guard until a machine is put in that shape;
  meanwhile `scripts/thrash_report.py` prices the warm-gate loads that *do* occur.

---

## SPEC-C1 — prefill thrash, and chains that outlive the machine that built them

> "Hint for pinning to prevent prefill thrashing, could last longer than minutes, might resume days
> later on systems that have long running disk backed caches." — #386 comment 14113, ruling 3

Two rulings joined by one mechanism, and both halves of comment 13300 say the same thing:
*"the previous_response_id isn't an error state for the client to handle, it's an optimisation hint,
that shouldn't stop the request being handled"* (step 2).

**Status:** contradicted on the hint half, not built on the long-lived half.

**Today.** `previous_response_id` is a hard route: `routing/displacement.py:43` says outright
*"the `previous_response_id` chain is out of scope and stays a hard constraint"* — one candidate
machine, `503 sticky_target_unavailable` when that server is offline or disabled
(`proxy/router.py:3094`), and never a flip candidate. Chain resumability is bounded by `conv_ttl_s`
(1800 s), not by what the engine's cache can still answer.

This ruling **answers #355** ("should the previous_response_id chain ever yield when its pinned server
starves?") — yes, because it is a preference, not a route. The chain may be re-homed. What it must not
do is fail.

**Proves it.** Two tests, one per half, and the green one matters as much as the red one:
- `tests/test_design_thrash.py::test_a_chain_returns_to_the_machine_that_holds_its_prefix` —
  **green control**: while the pin's machine is healthy the chain goes back to it. That is the whole
  purpose of the hint and it must not regress while the hard route is relaxed.
- `tests/test_design_thrash.py::test_a_chain_moves_to_another_machine_when_its_prefix_holder_is_gone` —
  **xfail (SPEC-C1).** The holder is down, and the follow-up turn gets a refusal instead of an answer.
- Live: `scripts/queue_guard.py` SPEC-C1 — residency holds against what they saved
  (`residency_saved_ms`), chain-death refusals (`sticky_target_unavailable` is precisely what ruling 3
  forbids), and each conversation's own turn gaps against the `warm_gate_ms` a resumption paid. A turn
  that returns after minutes and still pays a load window is a prefix that did not survive the gap.

  Live 24 h: **info** — 101 holds, median 63.8 s waited, max 300.0 s, 4,527,397 ms of re-prefill bought
  back on 516 conversations (187 of them a run of two or more turns); **0 `sticky_target_unavailable`
  refusals**, so the hard route has not yet cost anyone an answer in that window; and 646 turns that came
  back after more than a minute, of which 1 paid a cold load window. The pins themselves are holding:
  4,277 turns served by their pinned server (`hit`) against 69 that moved (`renewed`, §6.4). #446 (holds
  reaching the 300 s cap) and #465/#466 (the shadow's attribution and price gate) are open against the
  same residency mechanism, and measure as SPEC-H1–H3 below.

---

## SPEC-S1 — what a machine is good at should survive a restart

> "Sure, why shouldn't they?" — #386 comment 14113, ruling 5, on whether ranking scores should persist

**Status:** not built.

**Today.** `routing/metrics.py` is, in its own words, "In-memory per-server metrics with EWMA"
(`ewma_ttfb_ms`, `ewma_latency_ms`, `ewma_tps`). It snapshots to `ServerMetrics` every 60 s for the
dashboard, and **nothing loads it back**. A restart starts scoring from scratch, and the first request
after a boot is decided without a measurement the process had already paid for. Related unbuilt asks in
the same thread (benchmark at registration, a benchmark button) are #413.

**Proves it.**
- Simulated: `tests/test_design_state.py::test_the_router_still_avoids_the_slow_box_after_a_restart` —
  **xfail (SPEC-S1).** Measured: scores in hand, traffic settled on the fast box; one simulated restart
  later the next turn went back to the slow one.
- `tests/test_design_state.py::test_a_box_measured_slower_is_not_the_one_the_next_request_is_sent_to` —
  **green control** (seeded): the avoidance works while the scores are alive, so the red test above is
  about persistence and nothing else.
- Live: `scripts/queue_guard.py` SPEC-S1 prices cold start rather than asserting the mechanism. Boot
  boundaries come from gaps in the `ServerMetrics` snapshot loop, which runs whether or not traffic
  does — that is what makes it a restart detector and not an idleness detector. The admin-API path
  cannot see that table, so it falls back to stretches of ledger silence and says which it used. A
  router that kept its scores shows no difference; the delta is the price of the gap.

---

## SPEC-R1 — refuse only at the fleet bound

> "I think currently you have a 256 global queue depth, and it's adjustable by the server admin,
> sounds right. There's some weird per server queue cap though, which doesn't make sense in the
> context of 1)." — #386 comment 14113, ruling 6

and, from the pipeline feedback, the posture behind it: *"refusals should be somewhat rare... If a
model isn't loaded and can't be right now, it might be in 2 minutes, so we could queue"* (comment 13300,
step 16), and *"we shouldn't really refuse beyond some max request cap. Connections should be able to
wait quite some time for requests to begin being served"* (step 12).

**Status:** partial.

**Today.** `queue_global_depth = 256` (`config.py:346`), admin-adjustable — the knob as described, and
`queue_wait_timeout_s = 600.0` (#409) is the patience bound, which the ruling does not object to. The
per-machine cap is `queue_per_server_factor = 10` × that machine's `max_concurrent`
(`scheduler.py:278`) → `503 queue_full`, and `acquire_slot` refuses on whichever cap is hit first. So a
single one-slot machine turns callers away at 10 waiting while the fleet bound is nowhere near it.

In a global-queue world a waiter is no longer "this machine's waiter", which is what makes the
per-machine cap an artifact. But it currently bounds two real things, and a redesign has to **replace
both rather than delete the line**: it keeps one saturated machine's backlog from eating the whole 256,
and it bounds the fleet-wide queue scans (`parked(server_id)`, §5 of `routing.md`).

**Proves it.**
- Simulated: `tests/test_design_queue_shape.py::test_a_caller_is_turned_away_only_when_the_fleet_bound_is_reached`
  — **xfail (SPEC-R1).** Refused at a fleet-wide depth far below `queue_global_depth`.
- Live: `scripts/queue_guard.py` SPEC-R1 — refusals by `error_class`, where `queue_full` is the
  per-machine cap answering and `queue_timeout` is the patience bound answering. #341's
  `admission_note` is counted too, since it names which hosts admission ruled out and under which rule,
  so a refusal steered away from a capped host is visible even when the refusal was answered for another
  reason.

  Live 24 h: **match** — 137 refusals, none `queue_full`, 81 of them `queue_timeout`. That is a
  statement about this window's offered load, not about the code: the cap never fired here because no
  machine's own queue got near its factor. The simulated test shows what happens when it does.

---

## The residency rules

The maintainer's residency rule, from the same conversation, covers a mechanism the six numbered
rulings do not: a machine holding a model should stay with it, serving the requests that want it, for a
reasonable time, until other factors make switching worth it — and a caller should never be made to
wait for a model to load on a machine when another machine could take it now.

It is recorded here rather than quoted, because no verbatim record of *this* rule exists. The fairness
half of the same mechanism now has one — #472 quotes the maintainer directly, and `SPEC-F1`–`F4` carry
it — which makes the gap here conspicuous rather than permanent: the rotation is ruled in the
maintainer's own words, while "a reasonable time" for a hold is still this file's summary of a
conversation. A verbatim record is needed here before any residency change is scheduled against the
rule. What follows is therefore **decision pending** — not on the rule, which is clear, but on whether
these three findings are what "a reasonable time" means in practice, and in which order they are fixed.

### SPEC-H1 — a hold should end when the machine stops changing hands

**Status:** contradicted, by measurement. #446 is open: on a saturated machine a residency hold still
runs to the `conv_residency_hold_cap_s = 300` ceiling, because grace (`conv_residency_grace_s = 10`) and
window release (`conv_residency_window_s = 60`) cannot fire while the same pair of conversations keeps
changing hands. The hold's whole purpose is to be a short intervention; the ceiling is what it hits
instead. `routing/residency.py`.

**Proves it.** `scripts/queue_guard.py` SPEC-H1 reads the hold distribution against
`conv_residency_hold_cap_s` taken from the router being measured, and the endings the router recorded
(`grace-elapsed`, `window-elapsed`, `cap-spent`). `tests/sim_fleet.py` charges an agent for holding a
machine (`cold_chain_ms` per new conversation), so "held too long" is a number rather than an impression.

Live 24 h: **gap** — 101 holds, median 63.8 s, and **22 of them ran to the 300 s cap** while `grace-elapsed`
fired 22 times and `window-elapsed` 30. The cap is the ending that is firing most often, which is the
shape #446 describes.

Read together with #472: a hold that runs to the cap is not just an expensive wait for one caller, it is
the window in which other conversations are served on the machine the caller is being held for. Live 48 h
(`SPEC-F1`): the loneliest held caller watched **19 other turns from 14 different conversations** go by
inside its own hold. "The machine stops changing hands" is therefore not a property of the pair alone —
it is a property of who else is asking.

### SPEC-H2 — the reason a hold was declined must describe the arrival

**Status:** contradicted. #465 is open: `residency_declined_by: below-floor` records the *resident*
conversation's size, while the column reads, to anyone answering "why was this caller not held", as
though the arrival were below the `conv_residency_floor_chars = 32_768` floor. A ledger column that
mis-describes its own subject is worse than a missing one, because the reader draws a conclusion from it.

**Proves it.** `scripts/queue_guard.py` SPEC-H2 counts `residency_declined_by` across the window and
reports `gap` for every `below-floor` row, because each one is a written verdict about a request the
router never measured. Live 24 h: **gap** — 51 `below-floor` rows out of 1,387 rows that consulted
residency (with `window-elapsed` 30, `grace-elapsed` 22, `over-capacity` 6). #465 measured 10 of 16 rows
on a 1-slot machine; on the live fleet the ratio is smaller but the volume is not marginal.

### SPEC-H3 — the price gate must be consulted for the class of hold it exists to stop

**Status:** contradicted. #466 is open: the price gate is never consulted for the most expensive class
of hold — exactly the holds the gate was added to price. #438 is the companion finding: the residency
shadow charges a hold for three turns and credits it with one re-prefill, so its enforce ratio
(`conv_residency_enforce_ratio`) is unreachable on any decode-dominated fleet, which means a gate
calibrated against the shadow can never open. Both live in `routing/residency.py`.

**Proves it.** `scripts/queue_guard.py` SPEC-H3 compares the wait the window's holds actually cost
against the number of `price` declines the router recorded, and prints `conv_residency_enforce_ratio`
beside the verdict so a gate that never fires is not read as a gate that is working.

Live 24 h: **gap** — 101 holds cost **12,584 s of caller wait** and were credited with **4,527 s** of
re-prefill avoided (the same 101 rows carry both numbers, so the comparison is direct), against **0**
`price` declines, with `conv_residency_enabled` true and `conv_residency_enforce_ratio` **0.0** on the
running instance. The mechanism spent 2.8 s of someone's wait for every 1 s of prefix it saved, under a
gate configured never to refuse anything.

---

## Fairness over one warm machine

Four entries from one ruling, given in the conversation of 2026-11-25 and recorded on
[#472](https://github.com/boristsr/buncha.ai/issues/472). The mechanism is the residency
hold, so these sit with the residency rules above rather than with the queue shape: what they add is the
maintainer's own words about *who the machine is being held for*.

### SPEC-F1 — a warm machine shares itself in slices, one conversation at a time

> "I would want conversations to be served in order if there's multiple conversations being held for a
> warm conversation slot, so we're not just bouncing between conversation A and conversation B. We need
> to ensure that conversation C gets a turn — so what I would like to see is conversation A gets a time
> slice, then conversation B, then conversation C, then it would go back to conversation A." — #472

**Status:** partial — the order exists, the bound does not.

**Today.** Nothing bounds a conversation's run of service. The queue's own key (rank, then the owner
flag, then arrival, then sequence — `ServerScheduler._ruled_order`) rotates conversations whose demand
is continuous, and with three conversations asking at the same rate it produces exactly the ruled order:
`A B C A B C`, measured and green in the corpus. What nothing does is *end* one conversation's turn,
because "its turn is over" has no definition anywhere in the code. `conv_residency_window_s = 60` bounds
how long a **hold** may protect a resident from being displaced; it says nothing about how long a
resident may keep serving once it has the machine. So a caller with a backlog already in flight — or one
that simply keeps asking — defines its own slice, and the rotation the ruling asks for becomes a function
of how many requests each client happens to have outstanding.

**Proves it.**

- `tests/test_design_fairness.py::test_conversations_with_equal_demand_are_served_one_at_a_time` —
  **green control**. The rotation the ruling asks for is what the router does when every conversation
  asks at the same rate, which keeps this entry about the **bound** rather than about whether the order
  can appear at all.
- `scripts/queue_guard.py` SPEC-F1 — **the live read, and the red one**: the longest unbroken run of one
  conversation per (machine, model), the engine time it held, and whether any other conversation was
  refused or waiting inside that run.

No red simulated test is written, deliberately, and the reason belongs here rather than in a commit
message: the monopoly does not reproduce in a rig, and making one appear would require a rule the ruling
does not state. Under one queue ordered by rank then arrival (#386 ruling 2), a request that queued
behind twelve others *should* wait for them. A simulated monopolist can therefore only be built by
rigging the harness, and a test that fails for the harness's reasons teaches nobody anything. This entry
is measured where the monopoly actually happens — the same division of labour as SPEC-H1–H3, which are
likewise live-only proofs.

Live 48 h: **gap** — 2 of 8 pairs held one conversation for two turns or more past the 60 s bound
**while another conversation was refused or waiting**: 112 turns / 1,230 s of the machine on
`box-anon` x qwen3.8-flash-next-unsloth-ud-iq2_xs, and the loneliest held caller watched **19
other turns from 14 different conversations** before its own was served. Runs of five turns or more held
**52–57 %** of the machine time on the two strata boxes. Two counts are kept apart on purpose: a run of
**one** turn past the bound is not a monopoly — a message is never preempted — and on
`box-anon` x Qwen3.5-4B-MLX-8bit, where a turn's p50 is 75 s, 58 of 443 turns exceed 60 s by themselves.
That number is why the slice's *unit* is a decision and not a tuning value: see SPEC-F3.

### SPEC-F2 — priority outranks the machine's turn order

> "Priority decides … [my A/B/C example] was assumed that those were all equal priority, so if
> conversation D came in at a higher priority, it would win." — #472

**Status:** contradicted, by the residency path. #473's first item is the fix.

**Today.** Rank decides **inside** the queue — `_ruled_order` puts rank ahead of arrival — and a held
High request never reaches the queue holding that rank. `proxy/router.py` awaits the residency hold
*before* `acquire_slot` (#439 moved it there deliberately, so a hold is not paid for by a slot), which
means a High caller held for a warm machine re-enters the queue by its new arrival time, behind the
medium traffic it should outrank. Measured on a 1-slot machine with a medium backlog queued and one High
request arriving behind it: **served fifth of seven**, against **second of seven** on the same fleet with
residency off. `conv_residency_hold_cap_s = 300` bounds the damage but does not restore the standing —
the cap is a starvation floor, not the ladder. The ladder itself is #386 ruling 2's:
Owner High > Owner Medium > Other High > Other Medium > Owner Low > Other Low.

**Proves it.**

- `tests/test_design_fairness.py::test_a_higher_priority_request_beats_the_machine_even_while_a_hold_is_in_play`
  — **xfail (SPEC-F2)**, with the measured position in the failure text.
- `tests/test_design_fairness.py::test_rank_orders_the_queue_when_no_hold_is_in_play` — **green
  control**: the queue's own order is rank-first, so the red test above cannot be read as "priority is
  ignored"; it is about what happens *before* the queue.
- `scripts/queue_guard.py` SPEC-F2 splits `queue_wait_ms + residency_wait_ms` by the key's tier and
  counts holds at the cap per tier. Live: **`nodata`** on the API path — the request window carries no
  tier column (#471); `--data-dir` sees it.

### SPEC-F3 — the slice boundary beats the connection pin, and the re-prefill it costs is intended

**Status:** decision pending — #472's open half. No test, because no rule is settled yet.

The ruling's own arithmetic is about paying a prefill less often, not never: ending a conversation's turn
mid-run costs the next visit a cold prefix, and the point of slicing is to pay that **"1/10th or 1/100th
of the time"** instead of on every message. That only works if the boundary is *allowed* to break the
pin — SPEC-C1's pin exists precisely to keep a conversation on the machine holding its prefix, and a
rotation hands the machine to somebody else. So the cost is intended, bounded, and paid by design.

Two things must be ruled before this entry can carry a test:

1. **What a slice is made of** — turns, wall-clock seconds, engine seconds, or the smaller of two. The
   live numbers make this a real choice rather than a naming one: a 5-turn slice is 41 s of machine time
   at the median on the strata boxes and 375 s on `box-anon`'s slow pair, while a 60-second slice cannot
   bind there at all — 95 % of that pair's turns are already longer than 60 s, and nothing preempts a
   message in flight, so a time slice becomes "one message, whatever it costs". The options and their
   measured consequences are laid out on #472.
2. **What a boundary costs** — #438 and #466: the residency shadow charges a hold three turns and
   credits it one re-prefill, and `conv_residency_enforce_ratio` is **0.0** on the live instance, so the
   router cannot currently say what cutting a run short is worth. A rotation with no price attached is a
   rotation that cannot be tuned, only argued about.

When the unit is ruled, SPEC-F1's live threshold becomes that unit and a corpus test joins this entry.
Meanwhile SPEC-F1 measures runs in turns *and* engine seconds, which is unit-independent.

### SPEC-F4 — a newcomer gets no carve-out: under load it is refused

> "26 conversations seems like a weird edge case where essentially that server is now overloaded, so I
> would expect new conversations to either be refused or timed out. I would lean towards time out at the
> moment. We can implement caps later." — #472

**Status:** contradicted — in the direction. A refusal happens; the wrong request gets it.

**Today.** `queue_wait_timeout_s = 600` evicts the waiters that have been queued **longest**, so a deep
backlog clears room for the most recent arrival and refuses the ones that asked first — the reverse of
"new conversations … refused or timed out". Measured on a 1-slot machine with 28 turns queued from two
conversations and patience cut to 1 s: 21 of those 28 were refused, and the request issued **last of
all** was served. There is no admission carve-out for a conversation that has never been served, which
is as ruled; what is wrong is that patience acts as a jump-the-queue mechanism. #342 (bound how many
requests one key may have waiting at once) is the argument for fixing this at admission rather than by
tuning eviction.

**Proves it.**
`tests/test_design_fairness.py::test_a_newcomer_is_not_admitted_while_the_contenders_that_asked_first_are_refused`
— **xfail (SPEC-F4)**; the refusal counts and which request was served are in the failure text. No live
check is invented for this entry: the refusal posture of a running fleet is SPEC-R1's measurement, and a
second guard check over the same rows would only give one number two names.

---

## Open decisions this document does not settle

These are `decision`-labelled tickets. Nothing here may proceed on them without the maintainer; the
`decision` label remains the one place they have to read.

| Ticket | Asks | Where it touches |
|---|---|---|
| #472 | What is a conversation's slice made of — turns, wall-clock seconds, engine seconds, or the smaller of two — and where a bounded slice sits against the connection pin | SPEC-F1's bound, all of SPEC-F3, and by extension SPEC-M1's model slice and SPEC-H1's window. The rotation, the priority ruling and the no-carve-out ruling are **answered** (SPEC-F1, F2, F4); only the unit is open |
| #375 | Is a single-model engine's last-served model a residency fact, or only a hint? | SPEC-M1, SPEC-H1 |
| #342 | Bound how many requests one key may have waiting at once | SPEC-Q1's replacement for the per-machine cap: it bounds a backlog that is no longer a machine's, so it belongs with the global queue's shape |
| #355 | May a chain yield when its pinned server starves? | SPEC-C1 — **answered by ruling 3** (yes); needs the answer posted before the ticket closes |
| #413 | Benchmark at registration; a benchmark button | SPEC-S1: a persistent score and a measured score are two answers to the same question |
| #431, #432, #435, #410, #414 | Queue and admission shaping from earlier runs | `routing.md` §6 |

---

## The corpus and the guards

Two forms per ruled behaviour, sharing this file's ids.

**Simulated fleet.** `tests/sim_fleet.py` boots the real router against N fake engines and gives them a
cost model — a fake engine charges itself `swap_ms` per model change and `cold_chain_ms` per new
conversation, so "thrashing costs X" is an assertion rather than an adjective. Two measurement levels:
scheduler-level (`bare_server`, `park_waiter`, `granted_in_order` — the real `acquire_slot` and
`WaitQueue`, no HTTP) for award order and refusals; request-level (real router and fake engines under
uvicorn) for pinning, residency and scores.

- `tests/test_design_queue_shape.py` — SPEC-Q1, SPEC-R1
- `tests/test_design_priority.py` — SPEC-P1, SPEC-P2
- `tests/test_design_thrash.py` — SPEC-M1, SPEC-C1
- `tests/test_design_fairness.py` — SPEC-F1, SPEC-F2, SPEC-F4
- `tests/test_design_state.py` — SPEC-S1

Green controls are part of the corpus on purpose. A run of only red tests cannot tell you which part of
a mechanism still works.

**Live guards.** `scripts/queue_guard.py` answers the same questions from a running router's ledger, on
demand — not on a schedule, because the point is "has the pattern changed in practice" and that is asked
less often than a test is run.

Eleven checks, sharing their ids with this file: `SPEC-Q1`, `SPEC-P1`, `SPEC-M1`, `SPEC-C1`,
`SPEC-H1`–`H3`, `SPEC-F1`, `SPEC-F2`, `SPEC-R1`, `SPEC-S1`.

```bash
python -m scripts.queue_guard --data-dir ~/router-data                    # last 24 h, text
python -m scripts.queue_guard --base https://router.example --token-file tok   # remote, admin API only
python -m scripts.queue_guard --window 7d --out base.json
python -m scripts.queue_guard --baseline base.json                        # what moved since
python -m scripts.queue_guard --strict                                    # exit 1 on any gap
```

Verdicts are `match` · `gap` · `info` · `nodata`, and `nodata` with a reason is preferred to a generous
`match` on evidence that is not there — a quiet fleet must not read as a compliant one. The two data
paths see different amounts: `--data-dir` reads every ledger column, while the admin API exposes no
priority tier and no machine-owner column, so SPEC-P1's and SPEC-F2's tier comparisons report `nodata`
there and say so. The ruling thresholds come from the router being measured (`GET /admin/api/v1/settings` on the API
path, the persisted `Setting` rows on the ledger path), and a number the reader could not read live is
labelled as an assumed default. Read-only: ledger reads and three admin GETs.

**First live read** (24 h to 2026-11-25 12:24 UTC, https://router.example, 4,537 rows over 6
machines; kept as a baseline file so `--baseline` can answer "what moved since"):

| Check | Verdict | Measured |
|---|---|---|
| SPEC-Q1 | gap | 76 of 1,286 evaluated awards (5.9 %) `idle_fill`; all `startable: unknown` (#470) |
| SPEC-P1 | match | 0 `owner_pass` awards; ladder half `nodata` on the API path |
| SPEC-M1 | nodata | no machine in the ruled shape (every machine carrying traffic has `single_model_mode` off) |
| SPEC-C1 | info | 101 holds, 4,527 s credited, 0 chain deaths, 646 turn gaps over a minute |
| SPEC-H1 | gap | 22 of 101 holds ran to the 300 s cap (#446) |
| SPEC-H2 | gap | 51 `below-floor` rows mis-describing their own subject (#465) |
| SPEC-H3 | gap | 12,584 s of hold wait, 0 `price` declines, `conv_residency_enforce_ratio` 0.0 (#466, #438) |
| SPEC-R1 | match | 137 refusals, 0 `queue_full`, 81 `queue_timeout` |
| SPEC-S1 | match | 3 boots priced, +2,544 ms mean wait after a boot against the hour before (ledger-silence boundaries) |

The two fairness checks joined after that run and were first read over **48 h to 2026-11-25 13:46 UTC**
on the same instance (6,125 rows, 8 machines with traffic):

| Check | Verdict | Measured |
|---|---|---|
| SPEC-F1 | gap | 2 of 8 pairs held one conversation two turns or more past the 60 s bound while another was refused or waiting; worst 112 turns / 1,230 s (#472) |
| SPEC-F2 | nodata | the admin API carries no key tier (#471); the simulated corpus is red on the rule |

`docs/routing.md` §13 stays the place knob defaults are stated; this file names a knob only to say what
was ruled about it.
