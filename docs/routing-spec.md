# Routing spec — status and evidence

What each ruled principle is worth today: its status, where the mechanism lives, what proves it, and what
a running fleet measured against it. The **rules themselves** — the wording that settles an argument — are
in [`routing-principles.md`](routing-principles.md), and every entry here shares its id with one entry
there. Nothing in this file is a rule.

[`routing.md`](routing.md) is the current-state contract, pinned to the code by
`tests/test_docs_currency.py`. [#309](https://github.com/boristsr/buncha.ai/issues/309) is the
decision log. This file sits between them: it says whether the code matches what was ruled.

The gap #467 named is why this file exists: 2,653 tests, several of them photographs of today's behaviour,
so a green run is not evidence the design is met. #409's ladder is the example — guarded by tests, never
stated as a rule.

## What this is not

- **Not the rules.** A rule read here that is missing from `routing-principles.md` is a drafting mistake;
  a ruling quoted here belongs in the principles file.
- **Not a second current-state document.** Where an entry says what happens today, it is because a reader
  needs the distance between intent and code. If the two disagree about what happens, `routing.md` wins,
  and this file's status line is the thing that is stale.
- **Not the decision log.** Why a ruling was made, and every reversal, lives on #309. A reversal still
  needs the maintainer, per AGENTS.md's triage rule.
- **Not the tuning guide.** Defaults and knobs are `routing.md` §13 and the Settings page; a knob appears
  here only to say what was ruled about it.

## Reading an entry

| Field | Meaning |
|---|---|
| **Rule** | Link to the principle's wording, under the same id. |
| **Status** | `implemented` · `partial` · `not built` · `contradicted` · `decision pending`. |
| **Today** | Where the behaviour actually lives — file, setting, or *nowhere*. |
| **Proves it** | A simulated-fleet test in `tests/test_design_*.py`, a live check in `scripts/queue_guard.py`, or a **witness**: an existing test that guards the behaviour but does not test the design. A witness is the weakest of the three and is labelled as one. |
| **Measured** | What the live guard read on a named instance over a named window. |

`contradicted` is used deliberately: the code does something the maintainer has ruled against, and the
corpus test for it is **red by design**, marked `xfail(strict=False)` naming the id. Nothing is deleted or
weakened to make a ruled expectation pass.

### Facets

`Q` queue shape and admission · `P` priority and ownership · `M` model thrash · `C` conversation and
prefix thrash · `H` model residency holds · `F` fairness over one warm machine · `R` refusal posture and
the caller · `S` state across time · `E` what a machine may be believed to be

---

## SPEC-Q1 — one global queue feeding machines as their slots free up

**Rule.** [SPEC-Q1](routing-principles.md).
**Status:** implemented; the live half needs a re-measure.
**Today.** One fleet-wide `WaitQueue`, and the award searches it. `ServerScheduler._may_award` replaced
`_is_here` in all three pops (`_pop_next`, `_pop_for_model`, `_pop_for_family`), in `_peek_head` and in
#352's `outranking_waiters`: a waiter is a candidate wherever it parked, or wherever its `allowed` set —
§4 eligibility's candidate list, recorded on the entry by `acquire_slot` — names the machine whose slot
freed. An empty `allowed` records no rule, so #66 keeps that waiter bound to the machine it parked on
(`realtime.py` and every hand-built waiter pass none). The grant travels: `QueueEntry.granted_by` names
the machine that handed the slot out, `Slot(granted=…)` releases on that scheduler and `Slot.server_id`
names the capacity held, the proxy re-homes the request to the granting candidate and rebuilds `resolved`
and the forward body for it, and `_release_parked` decrements the parking machine's `queued` when it ends a
waiter outright, as `_unpark` does when it frees the depth for an award, so `queue_full()` and
#362's `Retry-After` keep counting what is actually held. Capability stays out of the order key and in the
predicate's `where` half (#98's gate, #103's probe window, #400's quiet period). Built 2026-11-27 (#497),
on #393's queue, #397's projection and #494's ladder order. A machine dying mid-wait is still terminal
(`fail_parked` → `server_offline`) and #333's swap guard is still not consulted at the dispatch — both
spelled out in `routing.md` §12. What takes a machine out of rotation uses this queue rather than a
machine-local one: `ServerScheduler.not_serving` (`closed` or #406's reversible `out_of_service`) stops the
dispatch, and `SchedulerRegistry.cut_server` / `release_unreachable` share `_release_parked`, which keeps a
waiter another machine can still award and ends the rest with `server_offline` — a machine that is out of
service is not counted as somebody's elsewhere.
**Proves it.** Simulated, all green: `tests/test_design_queue_shape.py`
`test_a_slot_freed_on_any_machine_is_awarded_to_the_waiter_the_fleet_queue_prefers` (the award goes to the
best-placed waiter whoever parked where), `test_a_machine_the_waiters_rule_excludes_is_never_awarded_its_slot`
(`allowed` is a bound), `test_a_waiter_that_recorded_no_allowed_rule_stays_on_the_machine_it_parked` (#66),
`test_a_fleet_award_frees_the_depth_of_the_parking_machine_and_returns_its_slot` (the bookkeeping).
Witnesses beside it: `tests/test_shared_backlog_shadow.py`
`test_the_fleet_award_makes_the_two_queues_agree_on_the_winners_row` and
`test_an_idle_machine_now_serves_the_waiter_the_fleet_queue_prefers`, which pin that #315's two
machine-local verdicts have no producer: the award and the counterfactual name the same waiter. #606 closed
the one way they went on being written — the counterfactual never asked the residency screen the pops share
(`_stand_owed`), so a caller parked paying a hold **here** was named as what the fleet queue would have
taken, booking `idle_fill` on its own row, and the rival that won the turn it would not hold was booked
`cross_server`. Witnesses: `test_a_caller_parked_paying_a_hold_here_books_no_idle_fill` and
`test_a_rival_that_took_a_held_turn_books_same_not_cross_server`. Live: `scripts/queue_guard.py` SPEC-Q1.
**Measured** (24 h to 2026-12-07 23:43 UTC, https://router.example, a build before #606,
`secure_content/guard-24h-20261207T2345Z.json`): **gap** — 343 of 990 evaluated awards (34.7 %) read
`idle_fill`, no `cross_server`, and **342 of the 343 name a model `resident` on the very machine being
asked**: that is the residency population counted as under-used capacity, the opposite sign, and it is
#606's number rather than #497's. **#526 ruled what the guard says about such a window**: the summary states
the share and what the rows carry (the residency-wait split, the only reading the rows themselves support),
and the two readings — pre-#497 history or pre-#606 residency — belong to the hint that tells the operator to
narrow the window, because only they know when they deployed. An unconditional "this window reaches back past
#497" was measured firing on a 1-hour window written entirely by the #497 build, which turns a `gap` verdict
into an excuse; the guard claims no boundary until #605 stamps a build on the row.
**Earlier** (24 h to 2026-11-25 12:24 UTC, https://router.example): **gap** — 76 of 1,286
evaluated awards (5.9 %) `idle_fill`, mean wait 84.2 s, max 300.2 s. That is the number #497 closes, and it
is pre-change: the live instance then ran a build from before #478. Every row also carried
`backlog_alt_startable=unknown`, so even the old number meant "a waiter was missed", not "missed
avoidably" — the projection held no fact that the guard could reach.
**#470 closes the read**: `GET /admin/api/v1/analytics/live` now carries each machine's `startability` map
(model → state, `est_load_ms`, `retry_after_s`, owner-or-admin only), and SPEC-Q1 pairs it with the models
the idle-fill rows wanted. The next live run therefore settles which of the two the `unknown` meant: if the
projection holds a fact for the wanted model somewhere in the fleet, the old misses were avoidable and the
fix is in the award; if it holds nothing anywhere, the gap is that this engine family never teaches
residency, and an award order built on that read would inherit the same blindness.

## SPEC-Q2 — never park a request another candidate could start now

**Rule.** [SPEC-Q2](routing-principles.md).
**Status:** implemented, design-proven (#522; #876's second read by `tests/test_start_now_spread.py`).
**Today.** The candidate walk puts startable candidates first, each group keeping its ranked order, and a
busy candidate stays the fallback; `queue_full` falls through instead of answering (#314, landed
2026-11-02). **The same read is taken a second time at the park point** (#876, ruled 2026-12-19): when a
candidate's non-blocking grab fails, `proxy/router.py::_park_is_owed_elsewhere` asks whether a candidate
*still ahead on the walk* could begin the request this instant, and if so the walk steps past without
queueing (`routing/scheduler.py::acquire_slot` raises `StartableElsewhere`, the walk notes #314's
`queue_full` and continues). Four things keep it the same rule rather than a new one: it reads
`_startable_flags`, the very function the order was built from; it reads **forward only**, so the final
candidate always parks and a busy candidate stays the fallback; it is asked before the depth bounds, because
a request about to start somewhere is not waiting for a place; and it only ever lands on a machine that can
begin now, never on one that would have to load or swap, which is what keeps #475's unpriced trade out of
it. The one hold-back is this conversation's own residency claim on that machine (`resident_conv`, the read
#446 makes); a machine warm for somebody else is not a reason to wait, and the connection pin deliberately
is not either — #868 rules the pin follows a conversation, not a key, so a full machine may not be made
unpassable for a preference. A caller that already holds a place is never asked: a residency stand (#473)
keeps its queue, and a realtime session (#901) and a pre-warm (#232) pass no callback at all.
`routing/startability.py`, `proxy/router.py`. Since #609 the hop is **recorded**: the row a hop produced
carries `queue_full_skipped_ids`, the `server_id`s the walk was refused at and walked past, so the request a
hop saved is no longer indistinguishable from one that never tried the full machine — and since #876 a
machine stepped past at the park point appears there too, without having refused anything.
**What the rule does not see (#475).** A *resident-but-busy* machine loses to a *loadable-but-idle* one, and
the grouping never asks what the idle start costs — which is sound, because #312's premise behind the rule
is about a **model load** ("a load dwarfs generation speed") and not about a prefix re-prefill. Whether
waiting one turn for the warm machine beats paying a re-prefill elsewhere is unruled, and the maintainer
ruled on 2026-11-28 that it is **measured before it is balanced**: #475 records both sides of every such
admission and dispatches nothing. The wait is #362's own drain estimate for the machine passed over
(`routing/scheduler.py::queue_full_hint`), the rebuild is #165's one fleet-wide prefill rate over the chain
the request carries, and `routing/warm_wait.py` holds the vocabulary — `start-cheaper` / `wait-cheaper` /
`unpriced`, with no `too-close` band because how much estimation error to forgive is a policy and the ticket
asked for a count. The two errors run in opposite directions (the wait is optimistic about waiting, the rate
#438 measured 4.7× too cheap is optimistic about starting), so the ratio is a direction-finder until #438
and #397 make the halves measurements. `warm_wait_drain_measured` separates the projections from #362's
one-second floor, which is what a machine with nobody queued ahead of it answers with — a share taken over
floors is a share of comparisons against the shortest wait the estimate may claim, so the floor population
lowers the bound rather than setting it. Live: `scripts/queue_guard.py` SPEC-Q2 — both `check_start_or_wait`
and, since #609, `check_queue_full_hops`, which counts the hop from `queue_full_skipped_ids` and names the
machines callers are being refused at — and the Routing digest's `start now or wait (#475)` section.
**Where the comparison does act (#381, ruled 2026-12-20, comment 27428).** Not on this rule's ordering —
§5's grouping still prefers the machine that can start now, and nothing in this ticket changes that. The
ruling gives the same two figures a deciding role at the **swap cooldown's pass-over** (§7 item 3): with
`warm_wait_enforce_enabled` on, a candidate the rotation cooldown would have passed over is priced for
this machine and this request, and when waiting here comes out cheaper the machine is kept and the caller
is admitted to its queue, #400's quiet-period shape. It ships **off**, and that is the point: an
instrument becoming a gate is a ruling a deployment takes, not a default a measurement earns (#66), and
until #438 makes the prefill rate a measurement the comparison is still a direction-finder. The grace
window, both #333 axes, and the terminal `503 model_swap_cooldown` with its honest hint are untouched —
this can only defer a swap less often than the cooldown already did.
**Proves it.** Design corpus: `tests/test_design_start_now.py` — three machines that all boot holding the model, their residency published by each engine's own `/api/v0/models` answer (`EngineSpec.loaded`) rather than declared by the test, and five claims each reddened by mutating the clause it names: the busy first choice is hopped past and the request is *started* on a startable box with `queue_wait_ms` 0 (`test_a_busy_first_choice_serves_on_the_next_box_that_can_begin_it` — reddened by making `_prefer_startable` return the scored list); the startable group keeps its ranked order (`test_the_startable_boxes_are_walked_in_ranked_order_best_first` — reddened by reversing that group alone); the walk reorders and never drops, so a caller whose every machine is mid-turn waits and is served rather than refused (`test_a_caller_waits_on_a_busy_machine_rather_than_being_dropped_with_it` — reddened by making the door a filter); and a box that would have to load the model is not able to begin it, and pays nothing for being passed over — no ask, no swap (`test_a_box_that_would_have_to_load_the_model_cannot_begin_the_request` — reddened by dropping the residency clause from `_can_start_now`, which also reddens SPEC-E1's tier witness). The corpus proves the door's half only: `queue_full` refusals today come from the fleet-wide and per-key bounds, and that half is guarded as behaviour by `tests/test_design_queue_shape.py::test_a_caller_is_turned_away_only_when_the_fleet_bound_is_reached` and `tests/test_start_now_admission.py::test_every_full_candidate_answers_queue_full_after_the_fleet_was_tried`. Behaviour witnesses: `tests/test_start_now_admission.py::test_startable_candidates_go_first_and_each_group_keeps_its_order`, `tests/test_shared_backlog_shadow.py::test_a_busy_engines_batch_order_is_counted_apart_from_its_gate`. Instrument: `tests/test_warm_wait_shadow.py` — the verdict vocabulary and its tie rule, the spared-machine filter against a candidate a load would be needed for, the columns' nullability and the no-foreign-key ruling on the machine they name, the migration's round trip, and four fleet shapes (both sides recorded, a chain priced above the wait, a turn the conversation instrument cannot price, nothing recorded where no warm box was spared) with the switch-off half run in the same fleet as the recording half. The hop this rule falls through on is itself witnessed end to end by `tests/test_queue_full_hop.py` (#314's outcome, a caller one machine refused and another served, plus since #609 the served row naming the machine it skipped and every other served row in the same run staying NULL), and what the guard makes of that column — including the three readings of a zero — is pinned by `tests/test_queue_guard_hops.py`. Since #876 the same design file carries the fifth claim, `tests/test_design_start_now.py::test_a_machine_that_filled_after_the_order_was_built_is_stepped_past`: the preferred box's non-blocking grab is made to fail while its own counters still advertise the slot, which is the stale order **handed to the walk rather than raced for** (an earlier draft of this claim fired six simultaneous arrivals and measured five runs with #876 reverted: five green, so it was deleted rather than kept — this machine admits each arrival's ranking and grab without yielding, and #226 forbids a rig sleeping its way into that premise). Reverting the park-point read reddens the surviving claim 5 runs in 5 (measured 2026-12-19): the caller is then parked on the machine that could not take it, and the row names no stepped-past box. #876's four *clauses* — the forward-only read, what counts as headroom, the residency hold-back, and which callers are asked at all — are pinned one mutation each in `tests/test_start_now_spread.py`, a fast file because none of it needs a machine to boot.

## SPEC-Q3 — a queue timeout is terminal

**Rule.** [SPEC-Q3](routing-principles.md).
**Status:** implemented, guarded as behaviour.
**Today.** `504 queue_timeout` ends the request; no retry onto another server (§6 of `routing.md`). In one
fleet-wide queue the waiter already contested every machine it was allowed on, which is what makes
terminality the right shape rather than a leftover.
**Proves it.** `tests/test_design_queue_shape.py::test_a_timed_out_waiter_is_not_awarded_by_a_slot_that_frees_afterwards`
— **green**: the terminal refusal is deleted **lazily** (`cancel_waiter` marks the entry and frees the
depth, but it stays in the shared `WaitQueue` until a selection scans past it), so since #497 the fleet
award is in a position to spend a slot on a caller who has already been answered. The rig queues a live
waiter *behind* the ghost at a worse rank and frees a slot on a machine both are allowed on: the live one
must be served. Checked by mutation — a selection that ignores dead entries makes the live waiter starve.
`test_a_refused_waiter_stops_counting_against_the_line_it_left` — **green**: the refusal takes its place
out of `global_queued()` too, the figure `queue_full` is answered from and #362's `Retry-After` drains
against; a mutation that marks the entry without releasing the depth reddens it.
Witness: `tests/test_refusal_log.py::test_queue_timeout_refusal_row_and_queue_drains`.

## SPEC-Q4 — a message in flight is never cut off

**Rule.** [SPEC-Q4](routing-principles.md).
**Status:** implemented, guarded as behaviour.
**Today.** There is no engine-level cancellation to cut a turn with, so every yield happens at a boundary:
`proxy/router.py` awaits a residency hold **before** `acquire_slot`, and a residency window stops
defending a conversation without interrupting the turn already running. `routing/residency.py`.
**Proves it.** Design: `tests/test_design_inflight.py::test_a_turn_longer_than_the_residency_window_runs_out_and_the_machine_yields_after_it` — one enforced 1-slot box with a residency window **shorter than one turn** (250 ms against 600 ms), which is the ratio live traffic never shows and the planner-level witnesses cannot reach: the planner has no turn to cut. The owner earns its reply floor, runs three more turns back to back with no client-side gap — the shape #446 measured on the live fleet, 88 of 88 inter-turn gaps under 2 s — and a second conversation arrives while one of those turns is generating on the engine's own clock. The proof then reads three things off the fleet's records rather than off the router's claim about itself: the overtaken turn's engine entry has an `end` and cost a full turn (nothing interrupted it), the arrival's wait landed in `queue_wait_ms` and not `residency_wait_ms` (#446's "go and queue" behind the turn in flight), and it was served at that turn's boundary — ahead of the owner's next turn, which would otherwise spend the machine through a gap the client never created. Checked by mutation in both directions: neutralising the in-flight release branch reddens it through the residency-wait and order assertions, and shortening the owner's turns reddens it through the engine-clock assertion.
Witness: `tests/test_residency_enforcement.py::test_an_owner_past_its_window_is_not_defended_while_it_generates`, `tests/test_residency_enforcement.py::test_the_hold_cap_is_the_starvation_floor`. This is the rule every slice ruling in `SPEC-F` collides with, and it is why a wall-clock slice shorter than a turn is not a slice.

## SPEC-Q5 — one ceiling bounds a request's whole wait

**Rule.** [SPEC-Q5](routing-principles.md).
**Status:** implemented.
**Today.** `routing/patience.py::RequestPatience` is one absolute deadline, taken at `proxy/router.py::_handle`
entry by `started_now(settings.request_timeout_s)` and carried to every place a request may wait. It is not
a second queue timeout: the queue's own window survives as the ceiling **and** the cause, because
`acquire_slot` parks for `min(queue_wait_timeout_s, patience.left_s())` and only the clock that expires
first names itself in the answer (`ran_out`). Two rules keep the ceiling out of the rulings around it. It
refuses an already-spent arrival **before** the fleet bound, which is what keeps #513's displacement honest
— an arrival that would be refused a moment later must not first take a standing waiter's place — and it
stays behind #342's per-key bound, whose refusal has a remedy. And it clamps only the wait for a response
**head** (`_head_within_patience`, on both the tunnel and direct dispatch arms), never a body read, so an
answer an engine has begun is delivered whole and #432's usage accounting has something complete to count.
The ledger follows the decision rather than the clock: `server_id` NULL where the walk had a candidate left
and no time to start it, an attempt row naming the machine (`status` 0, charged to no fault column) where
an engine was asked and spent the time. What it deliberately does **not** do: bound a stream after its
head, add a `Retry-After`, or change #382's ruling that the client owns its own timeout — 3600 s is a
backstop for a wait that will never end, not a patience a caller is expected to reach. **Both doors take it,
at two scopes (#877, ruled 2026-12-17 option A):** once per request at the HTTP door, and once per turn on
the realtime socket, where `proxy/realtime.py::_run_turn` calls `started_now` at turn entry and passes the
same object to `acquire_slot` and to `_head_within_patience`, with the between-candidates check at the top of
its own walk. Per turn is the ruling's words — "a turn is what writes a request-log row, queues, and
dispatches" — and the cost it accepts with them is that a turn is refused at a deadline unrelated to how long
its socket has been open, and a session spends its wall clock across several ceilings. What is **not** built
is a per-session clock: how long a conversation may run is a steering question #616's ruling never asked, the
surface is designed to outlive an hour, and #270's caps bound how many sockets exist rather than how long one
lives.
**Proves it.** Design: `tests/test_design_queue_shape.py::test_one_ceiling_over_a_request_s_life_leaves_the_queue_its_own_answer`
— one full machine, and the three queue-half claims measured against it: a patience looser than
`queue_wait_timeout_s` is still refused `queue_timeout` (the ceiling is a minimum, so it may not lengthen a
wait or steal the queue's own answer and #805's hint with it); a patience tighter than the window is refused
`request_timeout`; and an arrival with no patience left is refused **without displacing** anyone, proved by
the victim's `displaced_times` still reading 0 rather than by the queue's depth, which displacement leaves
unchanged. Request level: `tests/test_request_patience.py` boots a router with stub engines, because "the
sum of a wait and an attempt" only exists once a request travels both — the bounded sum (one slot, a box
that holds its head, two callers: one served, one refused at the ceiling, not at the queue's figure), the
no-`Retry-After` rule, the null-server row for a between-candidates stop against the machine-named `status`
0 row for a spent attempt, the refusal **before** box B is ever asked, the control that a generous ceiling
still lands the failover, and the boundary case where a stream that begins just inside the ceiling is
delivered token for token past it. Realtime: `tests/test_realtime.py` walks the same ceiling on the socket
door, one test per point where a turn may wait — the queue half (a turn refused while queued behind a busy
slot, at 0.4 s against the queue's untouched 600 s default, its row `server_id` NULL with no `retry_after`,
the holding turn finished and the session served on its next turn), the head half (`rt-late` composing for
5 s under a 0.6 s ceiling and a 300 s read window, so the refusal is the caller's clock and the row names the
machine with `status` 0 — #613's sentence would mean the machine's window answered), the walk stopping with
no candidate started (`request_timeout_s` of 0, which `spent()` treats as spent with certainty, so the engine
is never asked and the queue never counts the turn), and the control that a ceiling the turn will never reach
leaves the queue its own `queue_timeout` answer. Checked by mutation: dropping `patience=` from
`acquire_slot` reddens the queue half; unwrapping the head clamp reddens the head half; neutering the
loop-top check reddens the stopped walk; hardcoding a short patience reddens the control; deleting the
door's `OpenAIAPIError` arm reddens the head half again, because nothing is left to answer the turn.

## SPEC-P1 — ownership lifts a request one tier and no further

**Rule.** [SPEC-P1](routing-principles.md).
**Status:** implemented.
**Today.** `ServerScheduler._ladder_order` (`routing/scheduler.py`) is the one award key:
`(band, owner, rank, arrival, seq)`, with `priority.ladder_band` splitting the upper two tiers from the
bottom one at `priority.LOW_TIER_RANK`, so ownership orders inside a band and never across it — the six
rungs come out of one tuple rather than a branch. Built 2026-11-26 (#494). It replaced both orders that
were wrong in mirror-image ways: §6.2's absolute owner pass (every owner ahead of every stranger, so an
owner's Low beat a stranger's High) and #393's rank-first tie-break (a stranger's High beat an owner's
Medium). `fleet_wide_queue_enabled`, the switch between them, is retired with them — a stored row is read
at boot, logged as `setting_retired` and dropped, and writing the name is refused. #386 comment 14113
records the ruling and both reversals; #309 carries the log entry.
**Proves it.** Simulated: `tests/test_design_priority.py::test_ownership_lifts_a_request_one_tier_and_no_further` — **green**, six waiters parked least favourably on a one-slot owned machine and awarded in the ruled order; `tests/test_routing_units.py::test_scheduler_awards_by_the_ruled_ladder` and `test_ladder_cannot_reach_a_model_this_machine_cannot_start` hold the two invariants (the key decides, and capability gates stay ahead of it). Live: `scripts/queue_guard.py` SPEC-P1 reads the pair #315 books on every award it evaluated — `owner_pass` beside `backlog_alt_rank` — and reports a gap only where an owner award names a rival in a **better band**, which is the one thing the ruling forbids (#801: the check used to decide `gap` from the median `waited_ms` of a low-tier owner cohort against a high-tier stranger cohort, two groups of traffic that arrive at different machines at different moments; the wait figures stay as context, on the queue wait and under #622's minimum-queued floor, and `owner_pass` still names the winner's account rather than the decisive branch — #405).
**Witness** for the same ruling where the ladder does not reach — the residency gate, which decides *when* a
caller may take a pair rather than which pair it may take: `tests/test_residency_owner_blind.py::test_the_machines_own_account_is_held_by_another_accounts_warm_claim`
holds the box's own owner, carrying a `high` key, behind **another account's** warm claim on the machine they
own, and its control `test_the_account_that_holds_the_pair_is_not_held_and_a_stranger_is` shows the exemption
following the conversation rather than the account. #570 (comment 16107, 2026-12-05) ruled that this is what
stays: ownership buys a rung in the queue and no reach into a hold, and the change ordered instead is a 20 s
cap on a *stranger's* claim against the owner, not an exemption for the owner. These two rows are the
population that cap has to be measured against, and until it is built a green run here is what keeps
"owner-blind" from drifting back into "owner first".
**Measured:** 120,178 rows to 2026-12-13: the shadow evaluated 25,229 awards and the owner rung decided
**453** of them. Comparing each winner's band with the rival's, **450 lifted inside their own band** — the
ruling as written — and **3** (rows 105884, 105912, 106970, all one model on `box-a`) name a
rival in the upper band. Those three are the instrument's first output rather than proof of a lift across a
rung: `_pick_reason` reports that the winner *is* the owner (#405), and the screens the pop applies and the
counterfactual does not (#98's in-flight order, #103's probe window, #473's stand) are the other candidates.
An earlier read put it as no `owner_pass` verdicts at all across the 1,286 awards the shadow evaluated — the
instrument ran and the rule never had a chance to bite. The tier-and-owner half runs on both data paths since **#471**
put `key_priority`/`request_priority` and `caller_is_owner` on the requests read: before it, the admin API
carried `username` but no tier and `/servers` carried `share_scope` but no owner, so a remote run reported
`nodata` for exactly the half the reversal was about — a ruled reversal with no remote instrument cannot be
told apart from a bug. `--data-dir` and the API now see the same figures.

## SPEC-P2 — the key's tier bounds the ladder; the asked priority orders within a tier

**Rule.** [SPEC-P2](routing-principles.md).
**Status:** implemented.
**Today.** `key_priority` clamps and `x-priority` orders inside the clamped tier (#402). A key whose tier
and header disagree, with the tier winning, is the clamp working.
**Proves it.** `tests/test_design_priority.py::test_the_key_tier_and_the_priority_asked_for_decide_order_within_one_account` — **green control**, kept green so a red design run still shows the mechanism that works.

## SPEC-P3 — a keyless caller queues below every tier

**Rule.** [SPEC-P3](routing-principles.md).
**Status:** implemented, guarded as behaviour.
**Today.** An anonymous principal has no key tier and is ordered below every keyed caller; the same rule
removes its pins (`routing/pins.py`) and its conversation identity (`routing/conversation.py`) — #208.
`routing/priority.py`.
**Proves it.** `tests/test_design_priority.py::test_a_keyless_caller_waits_behind_every_rung_the_ladder_has`
— **green**: all six credentialed rungs queued on a 1-slot machine with the keyless caller enqueued
**first**, so arrival can help it and the ladder alone can keep it last; awarded order is the ruled ladder
plus `keyless`. `test_a_fleet_award_does_not_lift_a_keyless_caller_past_a_credentialed_one` — **green**:
#497's shape, which postdates #208. The keyless caller stands at the head of the single fleet queue on the
very machine whose slot frees, and a credentialed `low` waiter parked behind on the other box — allowed
there, not parked there — still takes it. Checked by mutation both ways: moving `ANONYMOUS_RANK` into a
credentialed rung makes the first test red, and confining the award to the waiter's own machine makes the
second red, so neither is a photograph of the other.
Witnesses: `tests/test_anonymous_access.py::test_the_door_gives_a_keyless_request_no_priority_of_its_own`,
`tests/test_anonymous_access.py::test_no_key_can_be_minted_with_the_keyless_tier`,
`tests/test_anonymous_access.py::test_a_keyless_waiter_never_takes_the_owner_rung`.

## SPEC-M1 — model time-slices: run a model long enough for its load to pay

**Rule.** [SPEC-M1](routing-principles.md).
**Status:** implemented on the machine the ruling is about — the lease bounds the hold, the claim is now
**written** for the waiters it protects, and both corpus proofs are green; the live-fleet half is still
`nodata` (#470), and the fleet is not yet running a build with this in it.
**Today.** `routing/warmth.py` keeps a lease clock per (machine, model): the instant a machine takes a model
into its slot, `model_lease_s` (**180**) starts, and every claim that machine holds on that model's behalf —
#400's quiet period, now named `model_lease_idle_release_s` (**60**) — ends at
`min(lease taken + model_lease_s, the model's last serve + model_lease_idle_release_s)`. The two clocks renew
differently by design: the grace moves when the model is served, the lease does not, and the lease starts only
on a fresh claim rather than on a re-confirm of what is already resident. Before this, the quiet period had
**no ceiling at all** — every served turn pushed its own deadline, which is how a busy resident held a machine
indefinitely (#386 ruling 4's unbuilt half). `model_swap_cooldown_s` (60) still holds the return leg and
`model_swap_cooldown_max_swaps` (12 per 300 s) is still the backstop; the maintainer ruled that the authored
numbers ship now rather than waiting for #413's benchmark to price them, which reverses #414's "no ceiling
until a hand-over is priced".
**What #478 added, measured.** Two halves, and the first one is why the bound alone left the proofs red.
**A claim is written, not only renewed:** serving a model on a `single_model_mode` machine now opens a
`quiet` claim for every model this machine's own parked waiters want and would have to load
(`warmth._parked_rivals`, reading `ServerScheduler.waiting_models`), skipping a model already proven resident
here or already mid-probe. Before this a claim existed only where a candidate walk happened to ask about that
pair — `swap_guard_holds` answers "there is no swap here to guard" when the wanted model is believed resident,
and on a one-slot box each model is believed resident in its own turn — so a waiter that parked **first** had
no claim at all: residency moved under it, the dispatcher handed it the freed slot, and the engine paid the
eviction the rule exists to defer. That is #400's own original finding, and it was still the shape after the
bound shipped (#478 comment 14443). Measured on the corpus rig: the two-agent box went from 40 turns and
**40 loads** to 40 turns and **2 loads**; the three-agent box from **12 loads for 12 turns** to **4 loads for
12 turns**. **The floor that releases a held waiter is sized to what is holding the machine**
(`warmth._starvation_floor`): while the resident is still asked for — a turn in flight on it, or a waiter
parked for it — the floor is the whole `model_lease_s`; when the resident is quiet it is the grace's remaining
time, exactly as #400 wrote it. With the grace-sized floor the same one-slot box changed resident model every
**0.66 s** against a 1.80 s lease, the floor releasing the rival at the grace on every hand: a grace deadline
moves with every served turn, so a busy resident always has its whole grace left to run and a lease measured
against it renews its way out of holding the machine. Each early release logs `model_lease_starved`, and a
resident whose lease expires on a serve logs `model_lease_ended` with the waiters it hands over.
**The sequencing, because getting it backwards is a regression:** a cap of 12 swaps per 300 s permits a swap
every 25 s, so today's cap is **looser** than a 3-minute lease. It retires when the lease lands, not
first; #407 (no off value) is a symptom of the same shape.
**Two slices, two units, one shape.** This entry slices a machine by **model** on a clock; `SPEC-F1`
slices it by **conversation** on replies-or-clock. They are the same bounded claim with two subjects — floor,
window, grace, in-flight exemption, release to a waiter when the claim has less than that left — but they are
**two implementations**, not one primitive: `routing/warmth.py` holds the model lease and
`routing/residency.py` the conversation slice, each keyed to its own subject. Whether the two should share a
bounded-claim primitive was #476's open question when this landed; comment 15147 settled it the way they
already were — three records kept, one primitive shared — so the split is now a fact to unify against
rather than an open argument. The numbers are
the maintainer's, not an implementation's.
**Proves it.** `tests/test_design_thrash.py::test_a_model_slice_keeps_its_model_loaded_long_enough_to_be_worth_loading` — **green**: 12 agent turns on one box took **4** model loads, **3.00 turns per load**, every agent's four turns served, no refusals; the same rig with `model_lease_s: 0` is the control that still measures **12 loads for 12 turns**. `test_a_one_model_machine_gives_every_waiting_model_its_turn` — **green control** (a slice must not become a starvation machine); `test_the_waiting_an_agent_pays_does_not_depend_on_which_model_it_wants` — **green** (the rotation keeps the *wait* fair while the residence test above pays for the loads); `test_a_wanted_model_is_not_handed_over_inside_its_lease` — **green**: on a one-slot box with two continuously-wanted models the box served **20 turns of `m1`, then 20 of `m2`** — one hand-over, at **1.970 s** against a lease scaled to **1.80 s** (180 s at 1/100) — for **2 loads across 40 turns**. The floor that proof applies is the lease **less a stated 10 %** (#887, 2026-12-17): the interval is read load-start to load-start while the lease runs from the residency grant, so the two clocks differ by the router's own dispatch phase, and that phase moves with the request path (#529 shifted it 5–9 ms and put a zero-tolerance bound red 2 runs in 8); `test_a_model_nobody_is_asking_for_is_yielded_before_its_lease_ends` — **green control** (the silence release must stay a release: a lease bounds a *wanted* model and must not become a floor under a quiet one). Live: `scripts/queue_guard.py` SPEC-M1 reads each residence's wall clock and each hand-over's justification — `handovers_after_silence` against `handovers_under_lease` — plus `warm_gate_ms` as the price of the changes (#211); its live half has to be re-read once a build with this in it is deployed.
**Measured:** **nodata** (24 h to 2026-11-26 04:50 UTC, this instance, 4,174 rows, 8 machines with traffic) — only `box-e` runs in the ruled shape, and it served 4 turns in the window, below the guard's 5-turn floor; the seven machines carrying real traffic have `single_model_mode` off (`discovery_single_model_verdict`, #255), which is #470. `scripts/thrash_report.py` prices the warm-gate loads that *do* occur — `box-d` changed resident model **104** times in those 24 h, and the guard does not read it: it is not a single-model machine, so it is not the shape the ruling is about.

## SPEC-M2 — a load is paid because a waiter is standing there

**Rule.** [SPEC-M2](routing-principles.md).
**Status:** implemented, design-proven (#516).
**Today.** `routing/prewarm.py`: idle-time warming only, off by default (`prewarm_enabled`, and it needs
`warm_guard_enabled` because the load *is* the gate's probe), targeting the pair the fleet used most
(`most_used_models` over `max(60 s, prewarm_window_s)`), priced from that pair's own history
(`median_warm_gate_ms`; `None` is *unpriced*, a refusal — never zero), and capped by
`prewarm_max_warm_ms`. A machine is idle only when it holds no in-flight request, nothing queued, no
probe in flight and has not been closed, and a model with a live waiter anywhere in the fleet is warmed
nowhere. One act per model per pass, at most three machines per pass.
**Proves it.** Design: `tests/test_design_prewarm.py` — four proofs on booted engines, filling the gap
`tests/test_prewarm.py` names in its own header ("*No engine is booted here: `warmth`'s probe client is
replaced by a stub that records what was asked*"): the stub can show an engine was asked, but it can never
become resident, so no follow-up turn could be cheaper *because of* the act. The boxes are opaque
(`native_load_state=False`) and `single_model_mode`, which is the shape that makes a pre-warm visible as an
engine ask carrying no client marker; residency is lost only through shipped mechanisms — `warm_valid_s`
ageing the proof out, and a served turn pushing the model to another one — never by the test editing a
row. `prewarm_interval_s` is raised to an hour so the fleet's own `prewarm_loop` never fires and every
pass is the same call the cadence makes.

`test_an_idle_machine_pays_the_load_the_next_caller_otherwise_pays` is the whole ticket in one box: the
first turn pays the gate and prices the pair; the proof ages out; **off**, a pass asks nothing and the next
caller still pays; **on**, in the same state on the same machine with only the setting changed, the pass
pays the gate with no client turn in flight, writes one `prewarm_load` row whose key, account and client
address are NULL because there was no caller to name, and the next caller's row reports **no** gate window.
`test_a_machine_answering_someone_elses_turn_is_not_asked_to_load_anything` is the headline refusal, and its
rig is the hard part: a machine busy on *another* model is refused twice over, because #98's single-model
gate closes that grab as well, so mutating `_machine_is_idle` there changed nothing. The proof therefore
gives the box a long turn on the very model the pass wants, whose own warm proof expires before the turn
ends — every other gate open, one slot free, nothing resident, nobody queued — leaving only "this machine
is working". `test_a_model_somebody_is_waiting_for_is_not_warmed_on_an_idle_machine` parks two waiters
through `acquire_slot` (live HTTP turns would be *taken* by the idle candidate through #314's door, erasing
the premise) and reads the router's own `backlog_by_model`, not a client-visible status.
`test_a_pair_the_router_has_never_loaded_is_not_a_warm_target` turns one box from unpriced to priced by the
only route that exists — a served turn that paid a gate — and re-runs the identical pass.

Every refusal is paired with a positive control in the same fleet: the same pass, moments later, with only
the ruled condition removed, must act. That is not decoration — the first version of two of these proofs
was green because the pass had returned at `no_demand` before reaching any rule at all, since the ledger
writer batches and `most_used_models` had nothing to count. Checked by mutation six ways (`_machine_is_idle`
forced true, the backlog skip dropped, an unpriced pair folded into free, the ledger write no-oped,
`prewarm_enabled` ignored, the warmth a pass bought left unpublished), each reddening a named test, and by
two controls in the other direction — neutering the decline memo, and dropping the resident-more-used half
of eviction, both leave this file green, which is what shows it reads SPEC-M2's own gates.
Witness: `tests/test_prewarm.py::test_the_switch_is_off_in_the_shipped_default`,
`tests/test_prewarm.py::test_a_machine_with_a_request_in_flight_is_not_idle` (the counters, and the shipped
default).

## SPEC-M3 — an unworthy swap is declined before the slot, and never starves a waiter

**Rule.** [SPEC-M3](routing-principles.md).
**Status:** implemented — the rule binds at both doors; one axis of it reaches the walk only, named below.
**Today.** `routing/warmth.py` declines a swap in the candidate walk: the ping-pong hold releases to a
waiter that has already waited as long as the hold has left, the rate cap releases when the machine has
served nothing for a whole window, and `pin_table.holds` keeps a pinned resident model from counting as
unused (#344). Since #499 it binds the **award** too, which is what #403's ruling decided: the dispatcher
reads the live `held` claim off #397's projection (`ServerScheduler.guard_holds`) and adds it to the same
exclusion set as #400's quiet period, so a slot freed on a machine declines a waiter for a model that
machine's own guard holds off — including a waiter that parked elsewhere and won the slot by #497's
fleet award, which is the case #403 was opened for. **Where that read sits is ruled, not incidental**
(#499 comment 27414, maintainer, 2026-12-20): the held state is read on the take/dispatch side —
`_dispatch_next` builds the exclusion set once per dispatch, and `_may_take` and `try_acquire` consult it
per pair — and **not** in `_may_award`. Ruling 24613's first clause named `_may_award`; its mechanism
clause said to read the hold "the same way the quiet period is read once per dispatch", and the quiet
period is a take/dispatch rule, so that clause governs and 27414 corrects the record on the name. The
placement is load-bearing: `_may_award`'s predicate is also what `outranking_waiters` (#352) reports a
caller's place from and what `_displace_for` (#513) picks its victim from, and a hold is a *when* — ruled,
a held waiter keeps its #352 place in the line and is **not** displaceable, so nothing in a placement
change may quietly make it either. A declined waiter is **queued, not refused** (#165):
the pair's deadline wakes the dispatcher, so the wait ends when the hold does rather than when the
caller's patience does. #333's starvation floor is part of the award read, computed against the same
quantity the walk uses — the **remaining** hold, whose sizing #478 still asks. Two limits are ruled in
rather than overlooked: the floor is the hold that is left to run, and only the **ping-pong hold** binds
the award, because it is the only axis with a per-pair claim in the projection — the *rate* cap is a
count of swaps in a window with no pair attached, so it stays a walk rule and
`ServerScheduler.guard_holds` is where that asymmetry is written down.
**Proves it.** Witness: `tests/test_warm_guard.py::test_the_swap_rate_cap_gives_way_to_a_machine_nobody_is_waiting_for`, `tests/test_eviction_shadow.py::test_a_resident_still_in_flight_is_not_unused`, `tests/test_swap_guard_award.py::test_the_fleet_award_asks_the_granting_machines_guard`, `tests/test_swap_guard_award.py::test_a_waiter_that_has_waited_the_hold_out_is_awarded_anyway`, `tests/test_warm_guard.py::test_a_queued_request_for_a_just_evicted_model_waits_the_hold_and_is_still_served`. Live: `scripts/queue_guard.py` SPEC-C1 and SPEC-H1 read the holds these guards produce.

## SPEC-M4 — a model's lease beats the ping-pong

**Rule.** [SPEC-M4](routing-principles.md).
**Status:** implemented — the record is built, and the lease now **prevents** the rotation it was written to
record: on the corpus rig a model is never re-loaded inside its own lease. The live half is `nodata` (#470).
**Today.** `routing/lease.py`: a machine asked straight back to the model its last swap dropped is recorded
as `rotation` ahead of the guard's own reason, with `shadow_lease_age_ms` carrying the interval between the
two swaps; the precedence exists so `cooldown` does not swallow the intervals a number has to be chosen
from. `lease_verdict` now reads the same lease clock `swap_guard_holds` decides with, so the shadow's
`rotation` age and the live hold are measured against one clock rather than two. The other half of the
prevention is already shipped and points the wrong way for the ruling:
`model_swap_cooldown_s` (60) refuses to load back a model this machine *dropped*, which is the return leg;
what the ruling asks for is the forward lease that keeps the *resident* model where it is. A hand-over is
priced as swap time **plus** the prefix cache it discards, and the maintainer ruled on 2026-11-26 to ship
authored defaults rather than wait for the second term — so #413's benchmark moves from prerequisite to
the instrument that checks 3 minutes, and #414's question narrows to whether a benchmark may override the
authored number by default.
**Proves it.** Witness: `tests/test_lease_shadow.py::test_being_asked_back_to_what_the_last_swap_dropped_is_rotation`, `tests/test_lease_shadow.py::test_rotation_outranks_the_guards_own_reason` — both measure the **record**. Simulated: `tests/test_design_thrash.py::test_a_model_is_not_dropped_and_brought_back_inside_its_lease` — **green**: on a one-slot box with two continuously-wanted models the box produced **no** `m1 → m2 → m1` cycle at all — it served one unbroken run of 20 `m1` turns and one of 20 `m2` turns, loaded each model **once** in 3.12 s of busy time (where 2.7 leases fit), with no refusals; the same rig before #478 produced 38 cycles with a shortest of **0.506 s** against a lease scaled to 1.80 s. That cycle floor carries the same stated 10 % tolerance #887 rules for this family (see SPEC-M1's note), and the count bound beside it is left exact because its own `+ 1` already holds a lease of slack. Live: `scripts/queue_guard.py` SPEC-M1 also counts this id's cycle from the service side — `reloads_inside_lease` and `fastest_cycle_s`, a model coming back to a machine less than a lease after it was loaded there.
**Measured:** live **nodata** (the same fleet shape as SPEC-M1: no machine holds one model while another is wanted, #470); simulated **closed** — the cycle above is no longer produced, and this is the shape to re-read on the live fleet once a build with #478 in it is deployed.

## SPEC-C1 — prefill thrash, and chains that outlive the machine that built them

**Rule.** [SPEC-C1](routing-principles.md).
**Status:** partial — the reading half #355's ruling asks for is built and records nothing but a shape
(2026-11-27), as is #476's identity half (#514, 2026-11-29), and the **forced** half of the move is now built
(2026-11-29, maintainer-approved on #355); the priced half — moving a chain off a holder that is up but busy —
is not, and stays gated on #414's measured hand-over price. The reading half's **trigger** was widened on
2026-12-13 (#633, option A) to cover conversations the router identifies from the request body's own prefix
hash, because armed on a declared parent alone it recorded nothing on this deployment; the ruling also rules
these shadows **temporary** — each one earns its place by producing the measurement that retires it.
**Today.** `previous_response_id` routes to the server that produced the response, and while that server can
take the turn it is a hard route: one candidate machine, never a flip candidate. A holder that **cannot serve
the turn at all** no longer refuses it: when `chain_rehome_enabled` is on and the request's own body carries
the conversation, the id stops being a route and the turn takes the ordinary eligibility-and-scoring path
(`proxy/router.py::_chain_rehome_forced`), re-recorded on its new holder so the chain stays there. Three holder
failures qualify, in `proxy/admission`'s existing vocabulary — `offline` (gone or switched off),
`owner_parked` (#292), `availability` (#99 now blocking the chain's model there) — and only those: an ownership
400 or #64's capability denial is not a machine being unable to serve, and a holder that is merely **busy**
keeps the queue, because that is where the ruling's price question lives. A body that carries nothing to replay
keeps the hard route and `503 sticky_target_unavailable` regardless. `routing/displacement.py` still holds the
chain out of flipping, which is a different question: no chain ever becomes someone else's flip candidate.
Resumability is bounded by `conv_ttl_s` (1800 s), not by what the engine's cache can still answer.
**What the ruling now makes readable.** `routing/chain_shadow.py` classifies a conversation turn's body as
`turn-only` / `messages` / `messages+items` / `referenced`, and `chain_shadow_enabled` (default on, on
#352's pin-displacement card) records that shape on the row with three companions: what rebuilding the
carried history on a stranger machine would cost at `conv_prefill_ms_per_kchar`, and — only when the
holder cannot take the turn this instant — the best #397 startability among the other machines this key may
use that offer the model, beside how many such machines there are. `chain_alt_count` 0 is an
answer ("asked, and nobody else hosts the model"); NULL is "not asked" (#66). **Two triggers write them.**
The narrow one is a turn whose caller named a `previous_response_id`, whose body is a Responses `input`;
the widened one (#633, option A, ruled 2026-12-13) is any turn the router identifies a conversation on,
which on this fleet means a `messages` body carrying its history whole — either classifier reads either
envelope, `messages` before `input`, in the order the identity itself reads them. Four columns rather than
five: on the declared trigger a chained turn has exactly one candidate, so the row's own `queue_wait_ms`
**is** the wait on the machine holding the prefix. That premise does not survive the widening — a
prefix-hash turn has a whole candidate list, and its `queue_wait_ms` is the wait this caller spent, not a
holder's — which is one of two readings the widened population changes. The other is the holder itself: a
declared chain's holder is a machine the caller named, a widened one's is **inferred** as the machine this
turn would have been offered first (§6.4's pin for this conversation and model, else the walk's first choice), so
the figure means *would a conversation this router guessed have been replayable*. `referenced` cannot occur
on the widened population, since a `messages` body is self-contained and its `tool_call_id`s name calls
inside that same body. The two populations are separable on the row without a fifth column:
`conv_parent_verdict` is non-NULL exactly on the declared trigger's rows. Nothing on the acting path read
any of it when it was written, and **no conversation content is stored** — the columns describe a body the
router read and immediately threw away, which is the privacy half of the ruling.
**The forced half of the move is built (#355, 2026-11-29).** `chain_rehome_enabled` (default on) acts on the
body verdict in exactly one situation, the one the maintainer approved without waiting for a price: the holder
cannot take the turn at all. `proxy/router.py` catches the holder-unavailable refusal, asks `chain_replayable`
of the body in hand, and on a yes lets the request fall through to normal routing — `previous_response_id`
stripped, because the new engine never produced it, and the turn re-recorded there so the next turn follows the
new holder rather than bouncing back to a box that cannot answer. The two `chain_rehome_*` columns are the
first in this chain to record a rule **carried out** rather than a counterfactual considered: which server the
turn left, and which of the three failures let it go. The same switch off restores the pre-#355 hard route and
its 503, and `chain_reconstructable` still reads the body shape on that refusal, so the instrument keeps
reporting a chain an operator chose not to move. What is still not built is the priced move — holder up,
busy, and another machine cheaper — which needs #414 to say what a hand-over costs before the router is
allowed to prefer it over queueing behind a live prefix. **The acting half was deliberately not widened
with the record's (#633)**: what may still be moved is only a chain its caller declared, so a conversation
the router inferred moves for no reason at all, and the widened columns exist to decide whether that is
worth changing.
**Whether it stays a separate mechanism is ruled (#476, comment 15147, 2026-11-28): three records, one
primitive.** The chain, the pin and a residency hold are three claims on a warm machine, keyed on different
objects — a response id the client named, and a conversation the router inferred that the pin and the hold
*both* name, since #868 moved the pin off the credential (the one way these keys have moved since the
ruling) — and they fail differently: a pin's machine holds only warmth, which another machine can repay by paying a
prefill, while a chain's machine holds the parent response itself, and `proxy/router.py` strips
`previous_response_id` from a forwarded body rather than send an id the target engine never produced. No
unification and no `strength` field: what they share is the bounded-claim primitive, and the guarantee that a
displacement rule safe for a preference can never fire on a hard route is kept structurally, by their being
different tables.
**The primitive is built (#476, 2026-12-15) and lives in `routing/claims.py`.** It holds the three things the
ruling named, and nothing else — no keys, no TTLs, no invalidation rules, and no knowledge of what a pin, a
chain, a pair or a waiter is:

* **Bounded duration** — `tightest(bounds, otherwise=)`: the earliest of a claim's bounds, returned *with the
  name of the bound that won*, because #446's finding was that a wait of exactly the ceiling means two
  different things and only the name tells them apart. The always-true bound (the caller's ceiling, the
  model lease's idle release) wins ties, so a speculative bound has to be strictly sooner to be reported as
  the reason. Consumed by `routing/residency.py`'s four hold answers and by #478's lease half in
  `routing/warmth.py`.
* **Who may end it** — `DeadlineClock`: a bounded table of monotonic deadlines that keeps **expiry** and
  **ending** apart although they read the same (`remaining_s` is 0 either way). A claim expires because time
  passed; it is *ended* by an observation that makes holding it pointless or unfair — #312's engine that
  answered again, #400's waiter who has already paid, #132's machine that went offline — and only the record
  that owns the claim knows which happened. Bounded by §5's ceiling, shedding expired entries first and then
  the soonest to release, never the longest. It now holds `routing/displacement.py`'s flip window and
  #312's load-failure memory.
* **What it costs its holder** — `prefix_cost_ms`: the one arithmetic for rebuilding a prefix at
  `conv_prefill_ms_per_kchar`, which eight expressions in four modules used to write for themselves, so the
  residency holds, the chain shadow, the displacement shadow and the acting path quote one fleet rate **by
  rule**. #438 measured that rate 4.7× too cheap on one box; making it a per-engine rate (#610's currency)
  is now one function.

No behaviour moved: the same bounds win, the same windows arm, and the same numbers are written. The
guard is a unit set (`tests/test_routing_claims.py`) plus one source sweep in it that fails if a rebuild
price is computed anywhere outside `routing/claims.py` again.
**A supplied parent is evidence for identity (#514), the other half of that ruling.** The route half above is
unchanged. `routing/conversation.py`'s `resolve_identity` decides in one pure function what the named parent
contributed to the conversation the row names — `confirmed`, `resolved`, `diverged`, `unseen` — and the
verdict lands on `RequestLog.conv_parent_verdict` for a reader to aggregate, which is the measurement #442
asked for. Evidence only, mechanically: the residency planner is handed the fingerprint's own id
(`conv_fingerprint_id`), `routing/sticky.py` decides the hard route without consulting a verdict, and a parent
record is read only for the key that owns it (#141).
**Proves it.** `tests/test_design_thrash.py::test_a_chain_returns_to_the_machine_that_holds_its_prefix` —
**green control** (the pin's purpose must not regress while the hard route is relaxed);
`test_a_chain_that_carries_its_history_moves_when_its_prefix_holder_is_gone` — **green (#355)**: the box
holding the chain is gone, the body carried its own history, and the follow-up is answered by the other machine,
which then keeps the chain for turn 3, with the row naming the machine it left, the reason, and the cold
re-prefill the move paid;
`test_a_chain_that_carries_only_its_new_turn_waits_for_the_machine_that_holds_it` — **green (#355)**: the same
gone box and a bare-string body is refused `503 sticky_target_unavailable`, which is the half of the ruling that
stays refused and the proof the move is not a licence.
The reading half: `tests/test_chain_shadow.py` — the four body shapes and the two pairs easy to confuse
(`messages` against `messages+items`, a one-item list against a resent history), the same four read from the
`messages` envelope #633's trigger brought in (`test_a_chat_history_is_replayable_and_priced_on_canonical_bytes`,
`test_a_tool_thread_in_the_history_is_the_replay_that_keeps_its_trace`,
`test_a_messages_body_never_points_at_state_the_router_cannot_see`), that the shadow reads the field the
identity was computed from (`test_the_shadow_reads_the_field_the_identity_was_computed_from`), what may be
priced and what must stay NULL, the ranking that aggregates another machine's ability, and turns through the
real router that record a chained turn, record a prefix-hash conversation too and leave its routing alone
(`test_a_prefix_hash_conversation_is_read_by_the_shadow_too` — the widened read, with
`chain_rehome_reason` NULL on those rows because the acting half did not widen — and
`test_the_widened_trigger_asks_the_alternate_question_when_its_holder_cannot_start`, which is `0` rather
than NULL because the question ran), move what the ruling says to move, leave the rest where it was, and show
`chain_rehome_enabled` off putting the hard route back while the shadow keeps reading the body.
The identity half of #476's ruling (#514):
`tests/test_design_parent_evidence.py::test_a_turn_carrying_only_its_new_turn_is_resolved_by_its_parent`
(a body that says nothing about what it continues is resolved by the parent it named),
`test_a_firm_inference_is_not_outvoted_by_a_named_parent` (a chain the router recognised is not settled by
a string the caller typed — that is what "evidence, not proof" means mechanically), and
`test_a_resolved_identity_is_never_what_the_residency_machinery_holds` (the row may name the parent's
conversation while the residency planner still holds the fingerprint's, read from the machinery's own
`shadow_interrupt_id` rather than restated).
Live:
`scripts/queue_guard.py` SPEC-C1 — holds against what they saved, chains re-homed and why, chains refused
because their body carried nothing to replay against ones refused though another machine could have started the
model, and turn gaps against the `warm_gate_ms` a resumption paid. Since #355 a chain death is a GAP only when
the turn could have been continued and was not: reporting the ruled-against kind as a gap would train a reader
to ignore the check. The same id carries #673's pin-flip census (#865): #352's shadow verdicts counted, and
the `no_alt` rows split by `flip_outranking` into callers merely late and callers starved with waiters ahead
and nowhere to move — the reading a fleet with one machine per model can make while `displaced` and
`cooldown` stay unreachable by construction. NULL stays apart from both: the count was never taken, and a
verdict row without one is a build older than #673. What the guard makes of the count — the split, and the
two NULLs — is pinned by `tests/test_queue_guard_pin_flip.py`.
**Measured:** **info** — 101 holds, median 63.8 s, max 300.0 s, 4,527 s of re-prefill bought back on 516
conversations; **0 `sticky_target_unavailable` refusals** in that window; 646 turns returned after more than
a minute, of which 1 paid a cold load window. Pins are holding: 4,277 turns served by their pinned server
against 69 that moved. And nothing at all from the shadow: the read that opened #633 found **14,142 rows with
all four `chain_*` columns NULL while `chain_shadow_enabled` read `true`**, which is why its trigger was
widened and why the re-home decision this id still owes is, on this deployment, being made **without
evidence** until a build with the widened read has been running long enough to read.

## The model residency rules

What a hold claims here is a **(machine, model) pair**, on behalf of the conversation that is warm on it. A
**model lease** (`SPEC-M1`, `SPEC-M4`) claims the machine for the model itself and defends no conversation's
prefix. Same instrument, two subjects, and the maintainer's reason for the longer facet name (#477).

**The residency rule is a paraphrase, and it says so** where it is stated — see `routing-principles.md`.
The fairness rulings below have a verbatim record (#472 quotes the maintainer directly); this half does not,
which makes the gap conspicuous rather than permanent. So the three entries here are **decision pending**:
not on the rule, which is clear, but on whether these findings are what "a reasonable time" means, and in
which order they are fixed. A verbatim record is needed before a residency change is scheduled against it.

### SPEC-H1 — a hold should end when the machine stops changing hands

**Rule.** [SPEC-H1](routing-principles.md).
**Status:** implemented, and read live — `router.example`'s deployed build (`dev-4c04327`, since 2026-12-09) carries
#446's version of it. **#664 (2026-12-11) reverses the contention half**: *"no, regardless of waiters, a
residency should end when 60 seconds AND 3 replies have been met, or if grace period for follow up messages
has been exceeded."*
**Today.** The clock and the think-gap are the bounds; the queue is a measurement. A resident's claim ends
when `conv_residency_window_s` **and** `conv_residency_min_replies` are both spent, or when
`conv_residency_grace_s` closes — and the answer is the same whether or not other requests are parked on the
pair (`_slice_state` reports only the clock boundary; `pair-contended` is legacy vocabulary this build never
writes, and the acting path still re-asks on every poll so a bound that closes mid-wait releases the caller
then). Defending a warm prefix from one patient caller and from a queue of them is therefore the same
defence, and what a waiter pays is bounded by one window plus the turn in flight rather than by whoever
knocked. Which bound produced a wait is on the row: `residency_wait_bound` is `turn` /
`window` / `grace` / `borrower-cap` / `hold-cap`, and `residency_pair_waiters` counts the requests parked on
that machine excluding the pair's own owner and the caller asking (the first is the traffic residency exists
to serve; counting the second makes every row non-zero). Since #664 that count is descriptive: it is the only
way a reader tells a wait behind a contested pair from a wait with nobody behind it, and it decides
nothing. `conv_residency_hold_cap_s` is a starvation floor and
never a service length, so a wait nothing measured is bounded by the caller's own ceiling rather than by an
estimate: `routing/residency.py`'s invented `_turn_ms` — one re-prefill figure standing in for a whole turn —
is removed from the acting path. #632 adds the one bound on this path that is a fact about the *people* rather
than the machine, and it is a cap, not the exemption #570 refused: no request is reordered and no owner
exempted, and `conv_residency_borrower_cap_s` (20 s) bounds what **another account's** warm claim may keep the machine's own
owner out of it, counted over that caller's cumulative holds — `held_ms` carries what an earlier ask already
made it wait, because a bound applied to each slice would change nothing. It fires only where the caller owns
the machine asked about and the holder is a different known account (`_borrower_left_ms`, reading #569's two
holder relations and #765's caller relation as `is False`/`is True` so an unknown is never a no); every other
pair of accounts keeps the three bounds above unchanged. `borrower-cap-spent` on a row names the ending, and
0 turns the bound off. #714 (maintainer 2026-12-14, comment 24587) adds the second people-reading bound, on
the think-gap rather than on the ceiling: `conv_residency_owner_grace_s` (30 s) is how long a **finished**
claim belonging to the machine's own owner keeps the pair against an arrival from a **different** account, so
the owner's warm prefix is not the first thing a stranger's late arrival recomputes — *"owner gets a longer
period for the grace period so they don't yield so quickly and lose their prefill"*. #570's ¶3 is the scope:
the extension fires only when yielding across the account boundary, so same-owner contention and every
borrower's claim keep `conv_residency_grace_s`, and `grace-elapsed` still names the ending. `_owner_grace_s`
is the one predicate; the value is a floor on the owner's gap and never a shorter one (the ruling is
one-directional), an unattributable pair keeps the guest's gap (#66), and 0 leaves owner and guest on one gap
as before the rule. What the waiting stranger pays is still bounded by `conv_residency_hold_cap_s`, which is
what makes it a grace rather than a licence. SPEC-P1 stands unchanged: the ladder still lifts an owner one
tier and no further, and both of these bounds end claims on clocks instead of moving a request in a queue.
**#624 (maintainer 2026-12-13, comment 22882, Option A) rules the resident's own arrival at that boundary.**
Until it, the yield existed only as an answer to a stranger: the conversation that had just spent its window and
its replies asked next, met the continuation branch, was told "nothing owed", and re-armed the run — 99 replies
over 847 s read as 98 continuations plus one boundary verdict, and the ticket's finding that *"no code path
currently produces a moment where the pair is free and somebody is entitled to it"*. Now the owner's ask is
weighed against the same two conditions, and when they are spent **and** `pair_waiters` is positive the claim is
deregistered: `claim-expired` on the row, the arrival queued rather than grabbing a free slot
(`acquire_slot`'s `must_queue`, the one lever `try_acquire`'s rank-only comparison leaves for a same-rung
arrival), the freed pair going to the conversation that has waited longest, and a third run on the pair opening
a fresh claim with its own window and reply count (`_expired_claim` / `_expire_claim`). Both gates are the
ruling's, not inference: it does not fire below the reply floor or inside the window (so it is not the
`pair-contended` reversal #664 retired — a waiter never shortens a run), and it does not fire with the line
empty, because an uncontested erasure would end a warm claim to hand the machine to nobody. Nothing is pushed
at the waiting conversation: it learns at its own #441 re-ask, the pull-only way `forget_server` has always
worked, and the queue's `enqueue` re-runs the machine's dispatch. **#896 (maintainer 2026-12-17, comment
26686, Option B) settles how far one stand reaches.** Until it, a defended pair reserved the machine: on a
two-slot box a stranger queued behind the resident's prefix while the second slot sat idle, which #897 had
pinned as behaviour rather than endorsed. The ruling is that *"the reservation would almost treat each slot
as a separate entity"*, resting on the engine premise that *"Most engines do support 1 prefix per slot, so
that's a normal condition"*: the resident keeps the slot its prefix is warm on, and an arrival the box can
serve from **another** slot is served, its row reading `spare-slot`. The acting path therefore hands the
planner a fourth fact, `spare_slot`, counted from the machine's headroom **less the resident's own slot**
and re-counted on every #441 slice — so a box busy to its ceiling, a box whose only slot is the one under
defence, and a box the queue cannot answer for all keep the answer they gave before the rule. Because the
resident's slot is inside the count, this is a change from two slots up: every bound above is untouched on a
one-slot machine, which is the shape the residency corpus is written against, and #466's price question,
#441/#480's bounds, #632's cap, #714's owner gap, #664's clocks and #624's expiry all still fire there. The
decline is read ahead of those because none of them is a trade this caller is part of — it is served either
way, in a slot of its own — and ahead of #624's expiry, which is a statement about a run a free slot says
nothing about. What the ruling explicitly does not buy is a per-machine prefix count: the router still holds
no fact about how many prefixes an engine retains, it is told one per slot, and
`tests/test_design_residency_slots.py` says plainly that its sim engine keeps one chain warm per box, so
what the rig proves is what the router admitted and recorded, never re-prefill saved. SPEC-P1 is untouched:
no request is reordered and no rung changes, and the queue's turn order stays the queue's — a slot freed
while a better-ranked caller is mid-hold (`_stand_head`) still reads as room, so that caller's row can say
`spare-slot` beside a non-zero `queue_wait_ms`, which is a fact about rank rather than about this rule.
`routing/residency.py`; #446's ruling is comment 15333, #570's is comment 16107, #664 carries the
maintainer's reversal verbatim, #624's Option A is comment 22882, and #896's Option B is comment 26686.
**Proves it.** `scripts/queue_guard.py` SPEC-H1 reads the hold distribution against the cap taken from the
router being measured and the endings recorded on the rows, and since #446 reports the two readings the
cap-only view could not tell apart — a cap-length wait behind a queue, and a cap-length wait with nobody
waiting, which is the mechanism working. Since #664 the two are read the same way: the queue says what the
wait was standing in, not what the rule should have done about it. Rows naming `turns-elapsed` or
`pair-contended` are called out as history, because they can only have been written by a pre-#664 build and
the guard's clock-only reading would otherwise disagree with them. A cap-length wait with no bound recorded is
the one shape that means an undeployed build. #624's expiry is read as three figures of its own —
`claim_expiries`, `claim_expiries_that_queued`, `queue_wait_ms_after_claim_expiry` — and deliberately not
added to `hold_endings`, because a `claim-expired` row paid **no** hold: its wait is the queue's (#439), so
counting it among the endings would tell a reader that somebody waited on a residency hold this build
refused to impose. The pair is the finding: the ruling hands the freed pair to the conversation standing for
it, so an expiry whose row then queued is the hand-over, and one that walked into a free slot is the half
`must_queue` removes. Both read 0 on a router older than #624, and the summary says so rather than reporting
a mechanism that never fires.
`tests/test_residency_enforcement.py` holds the planner's side as a **witness**:
`tests/test_residency_enforcement.py::test_a_waiting_conversation_does_not_end_the_run_it_stands_behind`
is the reversal itself — a contested pair inside its window holds, and the arrival pays;
`tests/test_residency_enforcement.py::test_contention_does_not_shorten_a_run_the_floor_says_keeps_the_pair`
holds the same answer at the floor;
`tests/test_residency_enforcement.py::test_a_run_past_its_window_yields_with_or_without_a_queue_and_is_named_by_the_clock`
is one arrival answered identically against a contested and an uncontested pair, both named
`window-elapsed`;
`tests/test_residency_enforcement.py::test_the_count_on_an_answer_is_the_count_it_was_given_and_nothing_before_it`
keeps the count itself honest; and
`tests/test_residency_enforcement.py::test_a_floor_held_run_bounds_its_waiter_by_a_measured_turn_or_names_its_ceiling`
is the invented figure's absence — an unmeasured wait names its own ceiling. #624's expiry is held by
`tests/test_residency_enforcement.py::test_a_finished_run_does_not_re_take_a_pair_somebody_is_waiting_for` — the
owner's own arrival at a spent boundary answers `claim-expired`, the pair has no resident afterwards, and the
next run on it is bounded by a fresh window — with its two gates held apart by
`tests/test_residency_enforcement.py::test_a_claim_expires_only_when_somebody_is_actually_waiting` (the line
empty: continuation as before, and a stranger still bounded by the clock, which is #446's instrument keeping its
meaning) and `tests/test_residency_enforcement.py::test_a_claim_expires_only_when_the_run_is_over` (clock fired
below the floor, and floor earned inside the window: the pair stays defended). The hand-over itself — the row,
the queue order, and the lever that keeps the expired holder out of the free slot — is
`tests/test_design_claim_expiry.py`: its first test measures `must_queue` at the scheduler against a stand that
is holding the machine's next turn, with a second box as the control proving an ordinary same-rung arrival still
takes that slot (so the lever, not the stand, is what #624 changes); its second walks the whole event over HTTP
and reads the boundary row; and its third is ¶3's control, an uncontested run that keeps its pair and whose
rows move nowhere. #632's cap is held by
`tests/test_residency_enforcement.py::test_the_box_owner_behind_a_borrower_is_bounded_by_the_ruled_total`,
whose siblings `test_every_other_pair_of_accounts_keeps_today_s_bounds` and
`test_the_borrower_cap_switched_off_restores_every_answer` turn into the matrix the ruling actually is — five
non-populations, none of them capped — and
`test_the_borrower_cap_reaches_the_window_bound_of_an_uncontested_run` checks the bound is folded into every
wait-bearing answer rather than one of them; the acting path's own deadline is
`tests/test_residency_enforcement.py::test_a_hold_cut_by_the_borrower_deadline_says_so`. End to end,
`tests/test_residency_owner_blind.py::test_the_ruled_cap_ends_the_owner_s_wait_and_the_row_names_it` shows the
cut wait and the three relations on one ledger row, beside the two witnesses above that pin the relations the
cap selects on. Which relations those are is #765's correction: #569 shipped two, and the cap's predicate
reads three — `tests/test_residency_enforcement.py::test_the_caller_relation_survives_an_unattributable_holder`
holds the third one, including the case where the holder is unattributable and only the caller's side is still
knowable. #714's owner grace is held by
`tests/test_residency_enforcement.py::test_the_machines_owner_keeps_a_finished_claim_past_the_guest_grace`
(a finished owner claim at 20 s still holds, bounded by `grace`, and is spent past the owner's own gap), and
the ruling's scope by its three siblings:
`test_the_owner_s_grace_does_not_reach_the_owner_s_own_other_conversation` is ¶3's same-owner case,
`test_a_guest_s_finished_claim_is_not_lengthened_for_its_machines_owner` is the swapped pair the ruling does
not reach, and `test_a_claim_the_router_cannot_attribute_keeps_the_guest_grace` keeps #66 on the new
predicate; `test_the_owner_s_gap_still_pays_at_the_hold_cap` is the arrival's side of the bargain, and
`test_an_owner_gap_of_zero_or_less_leaves_one_gap_for_everybody` is what the knob's 0 means.
**And by the slots the machine has (#896)**, at the shape `box-b` runs and no residency test used to:
`tests/test_design_residency_slots.py::test_the_spare_slots_of_a_box_are_used_while_a_pair_is_defended` is
the ruling itself — a three-slot box with a resident generating, a stranger on the defended pair, and a
request for another pair, all three generating at once (`_peak_concurrency() == 3`), the stranger's row
reading `spare-slot` with neither wait. It replaced
`test_a_second_pair_waits_for_the_pair_although_a_slot_is_spare`, which #897 wrote to pin the old reading
and which #896 named as the assertion to flip. Two edges hold it in:
`test_a_one_slot_box_still_defends_the_pair_against_a_stranger` — the resident's own slot counts even while
it is idle, so a one-slot box holds and the residency-off control in the same test pays the identical wait
as **queue** time instead — and
`test_waiters_held_for_a_pair_are_taken_by_both_slots_when_it_releases`, which is now the corpus's only
negative proof, three arrivals paying a hold because a two-slot box had no slot besides the residents'.
`test_a_residents_own_next_turn_takes_the_second_slot` stays as the control that the box really has slots
and a hold does not idle it. What none of them measures is re-prefill saved: the sim engine keeps one chain
warm per box, so these are statements about what the router admitted and recorded, and
`tests/test_design_thrash_interleaving.py` is the one that prices a lost prefix.
Request level, `tests/test_residency_window_not_the_queue_row.py` is #664's witness on the ledger:
one box, one resident, two arrivals, and the same rig run twice against `conv_residency_window_s` 15 and 5 —
inside the window both arrivals are held and pay, past it the arrival is waved through with `window-elapsed`
and the queue it stood in changes nothing. The ledger half is
`tests/test_warm_gate_ledger.py::test_the_requests_listing_keeps_which_bound_ran_apart_from_who_was_waiting`,
which is where the guard's two readings are proved to survive the API.
`tests/sim_fleet.py` charges an agent for holding a machine (`cold_chain_ms` per new conversation), so
"held too long" is a number. End to end there is a **rig** for it since #723:
`tests/test_design_thrash_interleaving.py` runs the maintainer's interleaved-agent matrix — 2 conversations
from the box owner, owner plus a stranger, and 4 mixed accounts on one one-slot box — and reads the delay off
the engine rather than off a wait column.
`tests/test_design_thrash_interleaving.py::test_four_mixed_agents_re_prefill_once_a_period` is the run rule
as arithmetic (32 turns across 4 conversations, 7 re-prefills against a ceiling of one delay per run of
service), and `tests/test_design_thrash_interleaving.py::test_residency_rations_delays_a_box_without_it_would_pay`
is the comparison that makes it a claim: the same interleave with residency off costs 29 delays. What a hold
costs under real traffic is still the guard's read and not this rig's.
**Measured:** the gap that opened this ticket stands as measured — **101 holds, median 63.8 s, 22 ran to the
300 s cap**, against 22 `grace-elapsed` and 30 `window-elapsed`, those 22 counted from the wait column
because the ending had no reason attached (#473 item 2). Read with SPEC-F1: the loneliest held caller
watched 19 other turns from 14 conversations inside its own hold, which is what told the ruling that "the
machine stops changing hands" is a property of who else is asking. The ruling's half — how much of that
queue the residency rule was entitled to hold off — is answered in code, and the deployed build has now been
read: 24 h to 2026-12-09 04:20 UTC on `router.example` is **2,419 holds, median 10,432 ms, none of them at the 300 s
cap**, with `residency_wait_bound` populated on every row (grace 1,126 / window 342 / turn 494 / hold-cap 457)
and `pair-contended` recorded on 29 arrivals that never waited because a queue was standing for their pair —
#446's release, and the last build to write it: #664 retires the name, so those 29 rows age out of the window
and the guard says so when it sees them.
**Read again on the build that retired them** (1 h to 2026-12-11 08:37 UTC, `dev-cf06e32`, 695 rows):
**55 holds, median 93.5 s, 0 of them at the 300 s cap**, endings recorded as `grace-elapsed` 3,
`window-elapsed` 3, `award-elsewhere` 18 — and **0 rows naming `turns-elapsed` or `pair-contended`**, which
is the retirement confirmed on live traffic rather than only in code: the guard's legacy bucket for those two
names is empty, so nothing is read as a release that failed to fire. 2 rows do carry
`residency_wait_bound: hold-cap` while 0 reached the cap; that label means "nothing measured bounds this
wait, only the caller's own ceiling" (`routing/residency.py`), not a cap hit, and the guard prints #438's
hint rather than counting them as cap endings.
The two shapes the cap-only view could not tell apart are both **0** in that window, which is the mechanism
working: no cap-length wait happened, so none could be behind a queue. The first of the two questions #446
left open — whether a pair-level count of hands should cap a run at all — is now answered **no** (2026-12-11).
What no window answers is the second: what "the rule that ended the wait" means once two bounds are within
milliseconds of each other, which since #664 can only be the clock against the floor, and is what
`residency_wait_bound` is read for.
**Read again over 5 h that sit wholly on that build** (#669's re-read: 07:43–12:43 UTC 2026-12-11 on
`dev-cf06e32`, deployed 07:16:34Z, 6,163 rows, 8 machines with traffic —
`secure_content/guard-5h-cf06e32.json`. `--window` counts back from now, so a clean window cannot be older
than the deploy, and five hours was as wide as it got): **info** — **604 holds, median 59.8 s, 0 at the
300 s cap**, 40,643 s of caller time, every ending a name this build writes (`grace-elapsed` 9,
`window-elapsed` 28, `award-elsewhere` 327) and the bounds read from the router (`window` 350, `grace` 134,
`turn` 117; the 3 rows labelled `hold-cap` are #438's nothing-measured label, not cap hits). The longest
hold in it ran **284.7 s** — 95 % of the ceiling — so callers reach the edge of the starvation floor at
this load without reaching it, and both shapes the cap-only view exists to separate are **0** for a reason
that is now a fact about offered load rather than a short window. **What the 7 d window still reports is
history, and it is dated**: 4 holds at the cap, 3 of them with a queue standing for the pair, and 105 rows
naming `pair-contended`; walking the ledger in five-minute slices from 07:00Z — before the deploy — to 12:45Z
finds **no** row naming `hold-cap-reached`, `pair-contended`, `turns-elapsed` or `cap-spent` across 6,605
rows (`secure_content/probe_cap_rows_since_deploy.py`). All four cap waits and all 105 retired endings were
written before this build started serving, which is also to say while #446's release still read a queue: they
are the last evidence that rule produced, not a cost the AND rule is charging now. What #669 asked on #446's
behalf — whether a cap-length wait is acceptable now that only the clock and the floor end a run — is
therefore **not answered by this read**, because at this load under this rule there is no cap-length wait to
weigh; the same window on a day this fleet is busier is what would answer it, and the ticket stays open for it.

### SPEC-H2 — the reason a hold was declined must describe the arrival

**Rule.** [SPEC-H2](routing-principles.md).
**Status:** implemented for the record (#465, 2026-11-27); what the floor is *applied to* is still open.
**Today.** `residency_declined_by` names the rule that refused the hold and says whose conversation that
rule measured. The floor compares `conv_residency_floor_chars` with the chain of the conversation
**holding** the pair — which is what §12 and the setting's own meaning line have always ruled — and the
verdict is now spelled `resident-below-floor`, so a long-chained arrival refused a hold by a small
resident no longer reads as a judgement on its own size. The retired spelling stays readable for rows an
older build wrote, and `scripts/queue_guard.py` says which of the two a count came from rather than
letting a reader mix them. What #465 also measured, and which this commit did not change, is the rule
behind the verdict: a pair's defence follows whoever is resident, so a conversation that is 400× the
floor walks into a pair that a stranger's 81-character request left undefended. Changing *that* is a
policy choice, not a rename, and it is the open half.
**Proves it.** `tests/test_residency_enforcement.py::test_the_floor_verdict_measures_the_pair_never_the_caller`
— a pair with a 32,767-character resident declines a hold for a 131,072-character arrival and for a
20-character one with the same reason, and the writable vocabulary `DECLINED_BY` cannot produce the
retired spelling. `scripts/queue_guard.py` SPEC-H2 reads the counts across a window and separates the
pre-#465 spelling from the current one.
**Measured:** the 51 `below-floor` rows of 1,387 (`window-elapsed` 30, `grace-elapsed` 22,
`over-capacity` 6) and #465's 10 of 16 rows on a 1-slot machine are the numbers this fix was written
against; they were written by a build that spelled the verdict `below-floor`, and a window on a build
that names its subject now reads `match` where the same check read `gap`.

### SPEC-H3 — the price gate must be priced in engine work, not caller patience

**Rule.** [SPEC-H3](routing-principles.md).
**Status:** contradicted.
**Today.** Both sides of the gate are milliseconds, so the gate answers a question about patience and is read
as an answer about the mechanism. `routing/residency.py` credits a hold with `chain_chars / 1000 ×
conv_prefill_ms_per_kchar` — time a caller might have avoided — and charges it the caller's wait, so
`conv_residency_enforce_ratio` compares wait to wait and can never report what residency exists to produce: the
re-prefill a box does not pay and the output it makes per unit of busy time. Two measured facts about the gate
follow, one of them now closed. (i) It was not consulted at all for the most expensive class of hold until
this ticket's ruling (comment 22866, 2026-12-13, ¶4) was built on 2026-12-16: the test sat in the grace branch,
so a hold asked while the resident's own turn was running was granted whatever it cost — #466 measured
**71,679 ms of wait bought for 8,400 ms of credit, 8.5×**, on `box-a` for exactly that class. Both
classes are now weighed by one `_price_gate`, and refuse as `price` / `price-in-flight`; the ratio still
defaults to 0, so what is built is a gate that *can* be asked, not one that has been given a price. #438 is
the companion — the shadow charges a hold for three turns and credits one re-prefill, so the ratio is
unreachable on a decode-dominated fleet. (ii) The constant that turns work into time is not calibrated to the
box it prices:
`conv_prefill_ms_per_kchar` ships at **250 ms per 1,000 characters**, against a measured **8 ms** on
`box-a` and **40 ms** on `box-b` (extra time-to-first-token of cold continuation turns over
warm ones on the same box, model loads excluded, 2026-12-08 — a difference of whole turns, since #436 is the
reason there is no independent prefill figure to read instead), while #438's controlled run measured ~10 ms on
one box and called the constant 4.7× too cheap for another. One fleet-wide number cannot hold both. #610 rules
the currency engine work; the guard already reports both readings (its `work` block, below), while re-basing
the acting gate and the card's verdicts onto the work reading is that ticket's open half — and until that
lands, every verdict the router itself acts on is a **patience** reading of residency, not a verdict on it.
`routing/residency.py` (`_price_gate`, and the two names in `DECLINED_BY`); #466's mechanism half is built,
and what keeps this `contradicted` is #610's currency half and #438's per-engine price.
**Proves it.** `scripts/queue_guard.py` SPEC-H3 now reports both currencies. Its verdict is the mechanical
one — `price` and `price-in-flight` declines against the wait the window's holds cost, printing
`conv_residency_enforce_ratio` beside it so a gate that never fires is not read as one that works, and counting
the two names apart so a fleet that has only ever refused the grace class cannot read that as a gate working
over both. Under that verdict sits #610's `work`
block, which reads the same rows in engine units: per box, uncached prefill tokens (`prompt_tokens` minus
`cached_tokens`), output tokens, tokens processed per token produced, output tokens per observed
box-minute, and the share of turns that continued the conversation that box had just served, with the
uncached cost of same-chain turns set against chain-changing ones. A row whose engine reports no usage is
excluded and counted rather than read as a machine that did no work, and a box whose engine reports no
prompt-cache field is named in the hints, because its work figure is an instrument gap and not a claim
about the machine. What the check still cannot do is judge the gate: the acting gate's own arithmetic is
milliseconds against milliseconds until #610 re-bases it.
**Measured:** **gap** — 101 holds cost **12,584 s** of caller wait and were credited with **4,527 s** of
re-prefill avoided (the same rows carry both), against **0** `price` declines, with
`conv_residency_enabled` true and `conv_residency_enforce_ratio` **0.0**: 2.8 s of someone's wait per 1 s of
prefix saved, under a gate configured never to refuse anything. The same mechanism read in engine units on
`router.example`, 2026-12-08 — one box (`box-a`, one model, one slot), 33 minutes each side of the operator
clearing its `residency_enabled` flag (#610): residency **on** served **102 turns and 2,531 output
tokens/min** while re-prefilling **44,419 uncached tokens/min** at **88 %** busy — **18.6 tokens processed per
token produced**; residency **off** served **35 turns and 1,702 output tokens/min** while re-prefilling
**49,915** at **73 %** busy — **30.3 per token produced**. The patience reading calls those holds a loss; the
work reading says taking them away lost more. Which of the two decides is the ruling, and it is #610's.
Read again after the flag went back on, over **3 h to 2026-12-08 12:55 UTC** (3,282 rows, 5 boxes with
traffic, `conv_residency_enabled` true, ratio **0.0**, **229** holds costing **6,655 s** and **0** `price`
declines): **59.3 M** uncached prefill tokens for **1.18 M** output tokens fleet-wide — **51.2 per token
produced** — with **45 %** of turns continuing the conversation their box had just served. Per box:
`box-a` **41.7** at continuity **0.335**, and the split the mechanism is made of — same-chain
turns paid **95,127** uncached tokens against **14.4 M** for chain-changing ones; `box-b` **6.1** at
**0.393**; `box-d` **7.8** at **0.241**, the four-slot box the ruling says needs no hold; and
`box-e` at **353.5**, a figure that measures its engine's silence rather than its work — it reported no
prompt-cache field for any of its **646** measured rows, and carries **40.7 M** of the fleet's **59.3 M**
uncached tokens, so the fleet number is read against the per-box line and not on its own.

### SPEC-H4 — the machine that serves is the machine that is asked

**Rule.** [SPEC-H4](routing-principles.md).
**Status:** implemented (#531, 2026-12-01; its record half built by #532 the same day; the acting residual —
the moved caller finishing the hold of the box it left — closed by #572 on 2026-12-05). Was contradicted by
#497's fleet award: the acting gate was asked of the candidate the walk stepped up to, and a slot granted by
another machine never re-asked it.
**Today.** `proxy/router.py`'s `_residency_hold_for(asked, …)` takes the machine as an argument, and the acting
path asks it twice: once of the candidate it queued against, and — downstream of `fleet_award_rehome` — of the
machine that actually granted the slot. When the second ask owes a hold, `slot.release()` returns the capacity
before the wait and `acquire_slot` re-parks the caller in that machine's queue with the **same** `arrival_at`
and a `ResidencyStand` whose `cap_at` is what is left of `conv_residency_hold_cap_s`; `_stand_head` keeps the
place worth having while the hold is owed. `rehome_asks` bounds the correction to one re-admission per request,
a `queue_full` on the re-entry is #314's hop to the next candidate, and a hop with no ask left logs
`fleet_award_residency_unasked` rather than serving unasked in silence. Since #783 the other silent route to
a NULL names itself too: a residency planner fault logs `residency_planner_failed` — the stage the call was
made from, the machine, the model, and the exception type — at each of the three places the walk calls the
planner (`hold_before_dispatch`, the shadow's `decide`, and `note_dispatch`). The catch is unchanged and deliberate
(#165: a residency decision must never break a request); what moved is that a fault is no longer readable as
"the question was not asked", which is the reading that hid #783's 7,108 rows. Of the three, `note_dispatch`
is the one whose failure changes behaviour rather than a column — skip it and the pair is not recorded as
resident, so that conversation's next turn is asked about a machine with no resident. Whether any of them is
what produced the live population is #783's open half, and needs a window of traffic on a build carrying this
line. Each ask's wait is recorded in its own column — `residency_wait_ms` is the hold the box this walk queued
against imposed, `residency_reask_wait_ms` the one the box that granted imposed — and `queue_wait_ms` stays one
window measured from the instant the stand opened; the bound and decline columns describe the machine that
answered last.
Since #532 the row also names **the machine each ask was about**: `residency_asked_server_id` is the box the
candidate walk queued against and priced its wait against, `residency_reask_server_id` the box the award granted
from, both NULL exactly where that question was never asked (#66), both bare ids withheld from another account's
row like the pin's and the chain re-home's (#206). `residency_reask_server_id` being non-NULL is also the ledger's
only record that a dispatch was moved by the fleet award at all — until now that fact existed only as the
`fleet_award_rehome` log line, which is how #531 was found by reading a ledger by hand. #532's ruling of
2026-12-20 settled the question its record half left open (option B): the summed column is split one per ask, so
the pre-queue hold at box A is no longer removed by #531's correction and no longer summed with box B's either —
each sits beside its own id, and the caller's total is the two added. That reverses the summed reading #531
wrote, so every consumer that wants one figure adds the columns: `monitor/retention.py`'s rollup,
`monitor/thrash.py`'s enforcement view, and `scripts/queue_guard.py`'s `Row.hold_wait_ms`. #532's second ruling
(option A) gave the residency *shadow* the same attribution — `shadow_residency_server_id` names the machine the
counterfactual was priced against, which the award can move after it was asked. **What #572 changed is the length
of that pre-queue hold.** A stand binds box A, so box B has always been free to grant this waiter mid-hold under
SPEC-Q1 — but the caller could not *take* the grant: it was inside `hold_wait()`, and it paid the rest of A's hold
before serving on B, while B's slot sat occupied and idle. Now `_dispatch_next` stamps a foreign stand with
`granted_elsewhere_at` and sets its `wake`, so the hold-await returns at the instant of the grant with
`residency_declined_by: award-elsewhere` and the seconds actually spent, `queue_wait_ms` is measured from the
grant rather than from whenever the 250 ms poll woke, and the router logs `residency_hold_released_for_award`.
A's claim and A's rank reservation are untouched — the reservation disappears only because the waiter has left
the line — so nothing here weakens a hold that is still defending the box that will serve.
The residency switches are the only switches this obeys — #532 ruled against a new knob and against Shape 2
(the award refusing to move a residency-eligible request), which stays open on #499.
**Proves it.** **Witness:** `tests/test_residency_profile_rehome.py::test_a_profile_turn_the_queue_moves_onto_the_residency_box_is_asked_there`
— a two-box rig (one residency-enabled, one not) in which a pool turn is admitted against the non-residency
box and granted the residency box's freed slot; the moved row is asked (`residency_reask_wait_ms` > 0,
`residency_wait_bound` `grace`, `residency_declined_by` NULL, `residency_reask_server_id` naming the box that
served), the router logs the re-home and the requeue, and the box's resident turn ends before the moved turn
begins. The file's two controls hold the direct `server/model` spelling and the pool-listed-first case against
the same ruling, and each names the machine its hold was priced against rather than leaving the wait anonymous.
A fourth witness, `test_a_hold_paid_at_the_parking_box_is_recorded_against_that_box`, puts residency on **both**
boxes and records the shape #532 exists to count: the caller is held at the box it parked at, the award hands it
a slot elsewhere, and the row names both boxes so the wasted half is countable instead of invisible. All four are
witnesses, not design reads: they prove the moved dispatch is asked and recorded, not what a hold moved twice is
worth under real traffic.
A fifth witness (#587 item 6) runs the **guard's own read** over a simulated fleet instead of over hand-written
rows: `tests/test_residency_asked_census.py` boots two boxes, one with `residency_enabled` on, and drives four
arrivals at the warm one chosen to cover the three ways the gate answers — nothing resident, a live claim the
arrival is **held** behind, and a claim whose think-gap has closed — plus two turns at the box with the flag off,
whose NULL residency columns are correct and must not be counted. `check_residency_asked` answers `match` with
`never_asked: 0` over those rows, and its control leg, the same traffic with the flag off on both boxes, answers
`nodata`. Neutering the acting gate's record half turns the first leg red with `never_asked: 3`, which is what
makes that zero a measurement rather than an absence.
`scripts/queue_guard.py`'s **SPEC-H4** check (#541) counts the never-asked half directly: it takes the
served rows on each machine whose `residency_enabled` is on and splits them by whether the gate answered
at all — asked and held, asked and owed nothing, no conversation identity for the gate to ask about, and
**never asked**, the only shape it calls a gap. The reading it exists to get right is the second of those:
`residency_wait_ms` being NULL on a residency machine was the signal this entry first named, and on
`router.example`'s 24 h read it matched 1,992 rows against 1 genuine breach, because a gate that was asked and
declined writes no wait either. SPEC-H1's metrics carry the other half — the wasted wait — with
`holds_served_a_different_machine`, `hold_wait_ms_on_a_machine_that_did_not_serve` and
`holds_served_a_different_machine_named`: they hold a row when **neither** of its residency ids is the machine that
served — and a NULL first id is not a missing fact, because a hop onto a residency-off box is never asked at
all, so such a row's whole wait is `residency_reask_wait_ms`, beside its re-ask id. The measured cost of
the half #531's correction cannot remove — a hold paid for a box the request never served — was 63 of 136 held
rows and 3,209 s of 6,490 s of hold, 49 % of the window, on `router.example`'s 24 h read of 2026-12-05. Since #572 the
movable part of that names itself on the row rather than by a join: `residency_declined_by` `award-elsewhere`
counts the holds another box's grant ended and the seconds they cost, and the difference between the two counts
is the part no release can reach — a hold that had already run its own length before the award went elsewhere,
because #439 gives the slot back for the duration of a hold, `stand.open` ends the machine's reservation with
the wait (`scheduler.py:_stand_owed`), and the caller's claim on the residency box therefore dies with the wait
rather than with the request.
Two more witnesses, both from #587's inventory of what the corpus had not reached.
`tests/test_residency_award_then_lost.py::test_a_hold_won_at_the_residency_box_and_then_lost_names_the_box_that_asked_it`
is the shape `router.example` keeps producing and no rig did: a pool turn parked at a box with residency off, awarded the
residency box's freed slot and re-asked there, then moved off again by a third box's grant while the hold was
still owed. Its row is what the guard's 49 % is made of — first id NULL (the parking box ran no residency, so
there was no answer to record), re-ask id naming the box the seconds were spent on, `server_id` naming a box that
never asked, `residency_declined_by` `award-elsewhere`, and a wait under the grace, which is #572's release
reaching a caller on its second hop rather than its first. The same file's second test,
`test_the_second_hop_with_no_reask_left_serves_the_residency_box_unasked_and_says_so`, is the first thing that
ever **produced** `fleet_award_residency_unasked`: `rehome_asks` is one re-admission per request, so a hop onto a
residency-enabled box after that budget is spent serves without asking, and until a rig wrote the line the event
existed only in this entry and in another file's assertion that it had *not* happened. Its `reason` is
`reask-spent`, which keeps a budget hop apart from "there was nothing here to ask about". Read live the
population that line describes was **zero** — 1,992 rows on the fleet's only residency-enabled machine, none of
them never-asked (#541, comment 16309) — so the rig, not the read, is what would notice if it ever starts.

### SPEC-H5 — a residency claim steers the candidate order, and asks for nothing

**Rule.** [SPEC-H5](routing-principles.md).
**Status:** implemented, witness-guarded (#535, ruled 2026-12-20, comment 27380, which also characterised it:
*"it's not a sign of priority, nor is it a sign that it can't go anywhere else, it's just one steering
signal"*; the queue-only range is #922, ruled option B 2026-12-23, comment 29350).
**Today.** `proxy/router.py::_aim_resident_claim` runs on the order `SPEC-Q2`'s grouping just built. It
re-reads that same `_startable_flags`, finds the first startable candidate whose (machine, model) pair this
very conversation holds — `routing/residency.py::resident_conv`, the read #876's hold-back and #446's
`pair_waiters` exclusion both make, so "whose pair is this warm for" keeps one answer — and moves it up: to
the front of the list, or to the seat beside a live pin that can also start now, because ruling ¶5 names this
input *"a second, softer conversation-scoped steering input alongside the per-conversation pin"* and the pin
is the fresher fact about where the bytes are while #864's window exists to stop one client being displaced
twice. Nothing is dropped, and while anything can start now nothing is waited for: the claim's machine being
at its slot limit, having a waiter parked on it, being cold, or being remembered absent on this route (#233)
leaves it exactly where the score put it, which is why *"not priority"* (#122's no-overtake) and *"not
exclusivity"* are consequences of the one promotion rather than rules the aim has to remember. #922 (comment
29350) adds the range where waiting is unavoidable: when no candidate is startable the caller queues
whatever the order says, so `_could_wait_for` — #314's read minus its two capacity checks, because `queued`
and `headroom` are exactly what say *"not yet"* — ranks home first among the queue-only group and the caller
joins the back of home's own line; a cold, gap-marked or closed home still stays where the score put it, so
what is waited for is only ever capacity, never a route the engine refused or a load #312 says dwarfs
generation. It asks `conv_residency_enabled` and never #446's
pair table, because that table is filled by two shadows that decide nothing (#446, #344) and #66's rule is
that a measurement may not choose which machine a caller lands on. No knob of its own: enforcement already
owns the switch, which is what makes the control leg of the proof below a single setting. #535's affinity
scope is closed here: no separate per-conversation pin was added (Q3 chose this claim-aim) and #648 ruling A
declined the per-model waiting bound, so the connection pin's §6.4 preference and this aim are the whole
conversation-affinity surface.
**Proves it.** Witness: `tests/test_claim_aim.py`, which is the ordering's own file rather than a rig — the
three rules are predicates over a candidate list and each has its own mutation.
`tests/test_claim_aim.py::test_a_live_claim_moves_its_machine_to_the_front_of_the_candidates_that_can_start`
is the promotion;
`tests/test_claim_aim.py::test_a_machine_that_cannot_begin_this_request_is_never_aimed_at` runs four
unstartable warm machines, one per case (slot limit, a waiter on it, cold, remembered absent), because four
assertions in one function report only the first; `test_the_pin_keeps_first_and_the_claim_ranks_beside_it`
is ¶5; #922's range is `test_when_nothing_can_begin_the_wait_is_ranked_at_home`, with its non-capacity
boundaries in `test_a_queue_only_home_that_cannot_answer_this_route_is_not_ranked_first` and ¶5 inside the
range in `test_a_pinned_machine_standing_at_the_front_is_not_jumped_in_a_queued_fleet`; and the gate itself is read
from `conv_residency_enabled` rather than the pair table. Three slow legs on the same three-box simulated
fleet then show it dispatching, with `conv_residency_enabled` the only difference between the fleets:
`test_a_conversation_is_aimed_at_the_machine_holding_its_prefix` answers from the better-scoring idle box with
enforcement off and from the warm box — four times slower — with it on;
`test_a_claim_does_not_wait_for_a_busy_warm_machine` puts the warm box at its slot limit behind its own
conversation and measures `queue_wait_ms == 0` at the idle one; and
`test_a_live_pin_outranks_a_claim_on_another_machine` keeps the claim on the warm box, moves the pin elsewhere,
and shows the pinned box answering. These are witnesses, not a design rig: what they establish is that the
behaviour holds and that the three mutations (aim inert, startability ignored, pin precedence dropped) each
turn a named assertion red. What they cannot say is the cost the ruling is willing to pay for — a prefix
persisted to disk, which no engine in `scripts/loadtest` or `tests/sim_fleet.py` has ever had to reload — so
the price side stays with #438's cache-read measurement rather than acquiring a rig that would invent it.

## Fairness over one warm machine

Four entries from the rulings of 2026-11-25, recorded on
[#472](https://github.com/boristsr/buncha.ai/issues/472). The mechanism is the residency hold,
so they sit with the residency rules. The maintainer's own words about *who the machine is being held for*
are quoted there; what these entries add is what the code does about them.

### SPEC-F1 — a warm machine shares itself in slices, one conversation at a time

**Rule.** [SPEC-F1](routing-principles.md).
**Status:** partial — the bound is built (#480) on the enforcement path only; the fleet that was measured
had nothing bounding it. **#664 (2026-12-11) ruled what the bound is**, retiring #480's reply cap and
rewriting "whichever comes first" as an AND.
**Today.** A conversation's run of service ends when `conv_residency_window_s` (60) of unbroken ownership
**and** `conv_residency_min_replies` (3) replies have both been spent:
`routing/residency.py` counts the run's replies on `_Resident.run_replies`, `_slice_state` reports only the
clock boundary, and past it the pair stops being defended *for* that owner — the arrival is told to go and
queue, ahead of the owner's next turn (#446's yield, unchanged). No reply count ends a run early any more, so
a fast conversation keeps the whole window it was given. Where the clock has fired and the floor has not
been reached the run keeps the pair and the arrival is bounded by the owner's turn (in flight) or its
remaining grace (finished), never by `conv_residency_hold_cap_s`. It acts only where `conv_residency_enabled`
**and** the server's `residency_enabled` are both on. Both are on for **`box-a` and
`box-b`** as of 2026-12-11 (`GET /admin/api/v1/servers`), and off on the other eight machines
carrying traffic — which is why the 96 runs in the 2026-11-26 read below were unbounded, and why the
read above is the first one where the bound is acting on live traffic rather than only in code.
The queue's own key (rank, then the owner flag, then arrival,
then sequence — `ServerScheduler._ruled_order`) still produces the rotation; the slice is what ends a run.
**Proves it.** `tests/test_design_fairness.py::test_a_conversation_keeps_its_window_and_gives_up_the_machine_at_its_clock`
— **green**: the same 1-slot rig, a second conversation arriving after two turns, and the window the only
thing the two legs differ on. At `conv_residency_window_s` 0.4 s the waiting conversation paid **500 ms** of
residency hold and entered the served order at **position 6**; widened to 2.0 s on identical 60 ms turns it
paid **2,005 ms** and entered at **position 27** — far past the 8 replies #480's retired
`conv_residency_slice_replies` used to stop a run at, which is the ruling's *"if you can get 20 replies in 60
seconds, good for you"* acting on the request path rather than beside it.
`test_conversations_with_equal_demand_are_served_one_at_a_time` — **green control** for the order alone.
`tests/test_residency_enforcement.py` — the bound and its floor:
`test_a_fast_run_keeps_its_window_and_no_turn_count_cuts_it_short`,
`test_the_maintainer_s_example_holds_a_run_its_clock_ran_out_on_until_it_has_its_turns` (the 180 s for 3
turns the maintainer named),
`test_the_reply_floor_keeps_a_short_run_open_and_bounds_the_waiter_by_the_grace`,
`test_a_floor_held_run_bounds_its_waiter_by_a_measured_turn_or_names_its_ceiling`,
`test_the_slice_counts_turns_that_reached_the_engine_not_only_answers`,
`test_floor_zero_leaves_the_clock_alone_to_end_a_run`,
`test_a_new_owner_starts_its_own_slice_rather_than_inheriting_the_last_one_s`.
`scripts/queue_guard.py` SPEC-F1 — **the live read**: the served order per (machine, model), walked
reply by reply; the reply at which the ruled boundary first permitted a hand-over, how many replies the run
went on past it, and whether another conversation was refused or waiting inside the run. Since #664 the clock
is the only bound that can fire, so the check reports how far past the clock a machine let a run go rather
than which of two halves did it. The same check also carries the **monopoly read** (#473 item 3):
`run_length_histogram` buckets every run by reply count, and `biggest_engine_share` names the one
conversation taking the most machine time on a pair. It exists because a pin monopoly had no instrument
at all — on `box-b` (residency **off**, 1 slot, 1 model, 2,129 turns, 26 conversations) one
conversation held the machine for **98 replies in a row**, and nothing the router records said so: no
hold is written where residency is off, and no read asked how long one conversation keeps a box. That
run-length shape — 625 single-reply runs beside runs of 98, 83, 67, 57, 53 and 49 — is now visible from
the ledger alone, on the same admin read the rest of the guard already uses. No red *monopolist* test is
written deliberately: under rank-then-arrival, a request queued behind twelve others *should* wait, so a
simulated monopolist could only be built by rigging the harness — the same division of labour as
SPEC-H1–H3.

**#749 added the third condition a gap needs: the pair's machine must have been able to run the rule.**
The check's own hint had said since #473 that runs past the bound on a machine without residency were
"reported rather than counted", and the count ignored it. `pairs_over_while_waited` now counts only pairs
where the fleet's `conv_residency_enabled` — a switch this reader cannot see counts as **on**, so an
unknown can never suppress the one finding this check produces, which is #528's ruling for `SPEC-F4`'s
switch — **and** that server's own `residency_enabled` are on; `proxy/router.py` returns before the gate
when either is off, so on such a box there was no boundary decision to exceed and a contended overrun is
a shape in the ledger. Those overruns go to `out_of_reach_pairs` and are named in the summary, and
`residency_off_machines_in_window` lists the boxes the window never governed. Two more figures keep the
attribution honest in both directions: `worst_pairs` carries `rule_in_force` and
`residency_consulted_rows` per pair, and `unproven_pairs` names a *counted* gap whose rows carry no
residency answer at all — the server checkbox is read as it stands today, so for such a pair the
checkbox, not the ledger, is what calls the run a broken rule, and the report says so instead of letting
the number imply the rows agreed. The verdict follows the narrowed count; the monopoly read is unchanged,
and it is precisely the read that speaks on the machines this check now declines to blame.

**What that changed on the live fleet, measured (#749):** 7 d to 2026-12-11 13:27 UTC on this instance,
94,597 rows, slices read from the router (90 s / 5 replies) — `secure_content/probe_fairness_7d_rerun.py`.
The verdict is still **gap**, and that is the honest answer rather than the fix failing: **1 of 33 pairs**
is a contended overrun on a governed box (the same `box-b` pair), **0** moved to
`out_of_reach_pairs`, and **0** landed in `unproven_pairs`. What the read gained is the part the old one
left to the reader: `residency_off_machines_in_window` names the **8** boxes this window never governed
— and those are exactly the pairs the monopoly read is loudest on, a **392-reply** run on `box-e` x
qwen3.5-2b and one conversation holding **94.8 %** of `box-i` x google/gemma-3-4b — so the report now
says which machines it is *not* blaming while it blames one it can. Of the 1,180 overrun runs,
`bound_fired` is `{"wall clock": 1180}`: one key, which is what #664's AND leaves it.

**Measured** (1 h to 2026-12-11 08:37 UTC, this instance on `dev-cf06e32`, 695 rows, 7 machines with
traffic — the first read since #664 changed the rule and shipped the checks together): **info** — 3 pairs
carried two or more conversations, and **no run kept the machine past its slice boundary while another
conversation was waiting** (`pairs_over_while_waited: 0`). **4 overrun runs had nobody else asking**, and
the wall clock was the only thing that fired on them (`bound_fired: {"wall clock": 4}`) — under the AND
that is the only value that key can now take, so the check is asking the ruled question. Longest sliceable
run **32 replies / 484.1 s** on `box-b` x qwen3.8-flash-next-u…; **26 runs** ran past the clock
while still under the floor, held open by the AND exactly as ruled. Both bounds came from the router
(`clock_source`/`reply_source`), and this instance is tuned away from the defaults quoted above: **90 s**
and **5 replies**, not 60 and 3. SPEC-F3 on the same rows: **3 of 3 pairs** can reach 90 s of ownership
before 5 replies, so the clock is the bound that binds here (`enforceable_share` 1.0), and the floor costs
more than the clock on 0 pairs.
**Read again over the same build's first 5 h** (07:43–12:43 UTC 2026-12-11, `dev-cf06e32`, 6,163 rows — why
that window is the clean one is on SPEC-H1's entry and on #669): **info** — 18 pairs carried two or more
conversations, and **no run kept the machine past its boundary while another conversation was refused or
waiting**. **34 overrun runs had nobody else asking**, and the wall clock was the bound on every one of them;
**132 runs** ran past 90 s still under the 5-reply floor, held open by the AND exactly as ruled. Longest
sliceable run **2 replies / 1,884.2 s** on `box-g` x qwen3.5-4b — a pair whose replies run in
minutes, which is the shape the floor exists for — longest single run 88 replies on `box-h` x
qwen3.5-9b, and one conversation holding **94.8 %** of the machine time on `box-i` x google/gemma-3-4b.
**The 7 d window on the same instance reads `gap`, and what it adds is a queue rather than a new rule**: 1 of
33 pairs let a run go past its boundary while another conversation was refused or waiting — `box-b` x
qwen3.8-flash-next-iq3_xxs, **51 replies past the boundary over 969.3 s**, 1 refusal for that model inside the
run, 10 such contended runs on that pair among 1,163 overruns fleet-wide. It is not in the last 24 h (that
window reads 0 too), so it was written by a build before the one being measured. What #749 then asked —
whether the rule was even running on that box — the ledger answers: on **every** day this pair carried
sliceable traffic in that window the residency gate answered for it (Dec 4: 1 row, Dec 5: 74, Dec 6: 640,
Dec 7: 602, Dec 8: 1,829, Dec 9: **1,252 of 1,252**; `secure_content/probe_fairness_7d_rerun.py`), the
answered share rising to 100 % as the builds that write #532's columns rolled out, and the pair wrote no
rows at all on Dec 10 or Dec 11. So the gap is attributable — that box was governed while it served that
model, which is the fact the guard could not print before #749 and now prints as `rule_in_force` and
`residency_consulted_rows`. It is still not evidence about #664's AND, for the reason above: the run
predates the rule.
**Measured** (24 h to 2026-11-26 07:31 UTC, this instance, 4,448 rows, 8 machines with traffic;
`secure_content/guard_480_slice_24h_post480.json`). This read predates #664 and is kept whole: the run
lengths and the floor's 291 runs stand, and it is the measurement the reply cap was invented for, which #664
retired. Under the AND the same two worst runs are read against the clock alone — 1,230 s and 948 s of engine
time inside a 60 s window is the overrun, and no reply count is needed to name it: **info** — 11 pairs carried two or more conversations, and
**96 runs kept the machine past their slice boundary**, none of them while another conversation was refused or
waiting for that model. Which half fired: **wall clock 81, replies 4, both 11** — on this fleet the 60 s clock
is the binding number nearly always. The floor is doing real work: **291 runs** passed 60 s without reaching 3
replies, so a clock-only bound would have called those monopolies. Worst overrun is **104 replies** past its
boundary on `box-a` x qwen3.8-flash-next-unsloth-ud-iq2_xs (112 replies, 1,230 s of engine time
inside a 1,412 s span, on a pair shared by 67 conversations), and `box-b` x
qwen3.8-flash-next-iq3_xxs runs **97 replies** past its own (84 replies, 948 s of engine time). One held
caller watched **11 turns from 2 other conversations** served while it waited. Runs of five replies or more
still hold **50 %** of machine time on both strata boxes. The reply half was **assumed rather than read**:
this instance runs pre-#480 code and publishes no `conv_residency_slice_replies`, so the guard quoted the
ruling's 8 and 3 and said so in `reply_source`; after deploy it measures against the router's own values.
**Measured** (the earlier reading, 48 h to 2026-11-25 13:46 UTC, 6,125 rows, #472 comment 14263): **gap** —
2 of 8 pairs held one conversation two turns or more past 60 s of *engine* time **while another conversation
was refused or waiting**: 112 turns / 1,230 s on `box-a` x
qwen3.8-flash-next-unsloth-ud-iq2_xs, and the loneliest held caller watched 19 other turns from 14
conversations. A run of **one** turn past the bound was kept apart: a message is never preempted
(`SPEC-Q4`), and on `box-d` x Qwen3.5-4B-MLX-8bit, where a turn's p50 is 75 s, 58 of 443 turns exceed 60 s
by themselves — the measurement that made the slice's unit a decision (`SPEC-F3`). That verdict came from
the borrowed `conv_residency_window_s` bound read in **engine seconds**; the same fleet re-read against the
ruled slice is the `info` above. The monopoly #472 was opened about is real in the run lengths — what this
window did not show is the "while others wait" half.

### SPEC-F2 — priority outranks the machine's turn order

**Rule.** [SPEC-F2](routing-principles.md).
**Status:** implemented (#473 item 1, 2026-11-27). Was contradicted by the residency path.
**Today.** A caller that owes a residency hold is parked in the fleet's queue **first**, at its own arrival
time, and pays the hold while standing there (`ResidencyStand`, `acquire_slot(stand=…, hold_wait=…)`).
`ServerScheduler._stand_head` is what makes the place worth having: while the best-ranked candidate a machine
could award is mid-hold on it, that machine's next slot is not handed to lower-ranked traffic. Three bounds
keep the reservation a rank service rather than a stalled machine — the machine's own capability gates are
asked first, a free waiter that outranks the held one on the ladder takes the turn, and the hold is worth at
most one served turn on that machine, priced from the same EWMA #362's `Retry-After` drains a queue against.
The stand binds the machine the residency decision was made against; a freed slot on another allowed machine
still awards the waiter (#497). A held caller is still never granted a slot mid-hold — #439's reason for
keeping the wait outside a slot is untouched — and its wait is still recorded outside `queue_wait_ms`, in the
residency wait column belonging to the box that imposed it (#532), with `queue_wait_ms` measured from the
instant the stand opened.
**Proves it.** `tests/test_design_fairness.py::test_a_higher_priority_request_beats_the_machine_even_while_a_hold_is_in_play`
— **green**; `test_rank_orders_the_queue_when_no_hold_is_in_play` — **green control**, the residency-off
comparison that shows the queue's own order was never the problem.
`tests/test_design_residency_award_release.py::test_a_reheld_caller_re_enters_the_line_at_the_arrival_it_asked_at`
holds the same ruling over the **second** admission a moved caller makes (#587): re-parked with its stand, it
takes the arrival the hold began at rather than the instant the hold ended, and keeps the freed turn ahead of a
stranger that joined the line in between. Before that test the corpus proved only that a *first* admission keeps
its arrival, and the ledger cannot supply the missing half — a row carries one wait, not the two orders it might
have come from (208 paid holds, 161 of them overtaken at least once, on `router.example`'s 24 h read of 2026-12-05).
`tests/test_design_residency_slots.py::test_waiters_held_for_a_pair_are_taken_by_both_slots_when_it_releases`
holds it at **two** execution slots (#897), where the ruling's shape is finally visible: two residents fill
the box, three conversations arrive for the pair the first is defending, and the two that stood longest are
released **side by side** rather than one after another. On a one-slot rig the two readings of a stand — that
it reserves a *turn*, or that it reserves the *machine* — are indistinguishable; at two slots they are not,
and this release is the witness that the stand reserves a turn. (What keeps a stranger off the box's spare
slot is the acting gate in front of the queue, a different mechanism, and #896 ruled it: a spare slot takes
the arrival, so this rig's three waiters are standing because the box had none to give — see SPEC-H1's
entry.)
`scripts/queue_guard.py` SPEC-F2 reads two populations. The direct one is the router's own displacement
record (#513) on rows that paid a residency hold — `queue_times_displaced` against
`queue_pushed_by_rank` — which is the only live figure that shows the mechanism deciding an order, and the
only one the check will hand `match` to. Beside it it prints the proxy: `queue_wait_ms` over the attempts
that **queued at all** (`> 0`), split by tier, with holds at `conv_residency_hold_cap_s`. Comparing every
row in the window was #622: four attempts in five on `router.example` meet an empty queue, so every tier's median
was 0 ms, `0 >= 0` satisfied the old condition, and the guard filed a **gap** — priority "not deciding" —
against a window containing no contention to decide in. The comparison now needs
`MIN_QUEUED_PER_TIER = 10` queued attempts on each side, says `nodata` with its counts when it has fewer,
and its hints no longer narrate the pre-#473 mechanism ("the residency hold is awaited before the queue",
"the simulated corpus is red on this rule today") as current.
**Measured:** simulated, 1-slot machine, medium backlog queued, one High arrival behind it: **second of seven**
with residency on, against **second of seven** with residency off — the two rigs now agree. Before the fix the
first was **fifth of seven**. Live: both paths measure the per-tier wait since **#471** put `key_priority` on
the requests read; a run that finds no tiers is reading a build older than #471, or a window of keyless
traffic (#208), and says `nodata` rather than crediting the fleet. On `router.example`'s 7 days to 2026-12-09 — 69,140
rows, 10,685 of them queued — the displacement read recorded **nothing**, and `queue_displacement_enabled` is
on, so that is the mechanism idle rather than off; the proxy alone remains, and it reads **partly inverted**
(queued medians: High 8,206 ms, Medium 7,010 ms, Low 10,166 ms). That is reported as `info` rather than a gap,
because #386's ruling 2 ranks an owner's Medium above a stranger's High, and a tier waiting longer than another
on real traffic is what offered load does, not necessarily what the ruling says.

### SPEC-F3 — the slice boundary beats the connection pin, and the re-prefill it costs is intended

**Rule.** [SPEC-F3](routing-principles.md).
**Status:** partial — the boundary is built (#480), and what it costs is still not priced, so it can be
shipped and not tuned.
**Today.** A slice exists: `routing/residency.py` ends a conversation's run when
`conv_residency_window_s` **and** `conv_residency_min_replies` replies are both spent (#664 ruled the
two together and retired #480's reply cap), and the decision consults **no pin table** — a client pinned to this
machine cannot extend the resident's run, and the owner's next turn goes to whoever is queued. That is the
outranking this id rules, and it holds by construction rather than by precedence. What remains open is what
a boundary costs: #438 and #466 — the shadow charges a hold three turns and credits it one re-prefill, and
`conv_residency_enforce_ratio` is **0.0** live, so the router cannot yet say what cutting a run short is
worth. A rotation with no price can still be shipped; it cannot be tuned.
**Proves it.** `tests/test_design_fairness.py::test_a_conversation_keeps_its_window_and_gives_up_the_machine_at_its_clock`
— the boundary firing while another conversation waits, with the clock the only thing that can end the run
(500 ms against 2,005 ms, position 6 against 27). `scripts/queue_guard.py` SPEC-F3 — **a pre-flight
read, still**: per (machine, model), the reply-duration distribution and the earliest wall clock at which the
**configured** reply floor permits a cut — `conv_residency_min_replies`, read from the router since
#664 rather than quoted as the ruling's 3. It stays a pre-flight read rather than a compliance one because
the boundary has no price: `residency_enabled` is on for only two of this instance's machines
(`box-a`, `box-b`, read 2026-12-11), so most of the window's runs have no boundary to
compare with the ruling at all, and the check prices what it can — `residency_saved_ms` is the same money for
the opposite action (a prefix *kept*), and no column prices the prefix a cut discards (#438, #466).
**Measured** (24 h to 2026-11-26 07:31 UTC, this instance, 4,448 rows, 11 pairs carrying two or more
conversations): **info** — the ruled clock can bind on **4 of 11** pairs, where 60 s of ownership arrives
before 3 replies do (median earliest cut 47–48 s on the strata boxes, 39 s on the 3090, 50 s on `box-d`). On
**1** pair the floor alone is the bound: `box-f-strata` x inkling-2-mini-sq-10 has a 24.2 s p50
reply but a 143.9 s p95, so its earliest permitted cut is 336 s — **5.6x** the 60 s window. On **6** pairs no run
in the window ever reached 3 replies, so a boundary would never have fired there at all. **350 of 4,299**
served replies individually exceed 60 s, and on that same pair 5 of its 14 replies do, which is the shape #472
comment 14263 measured on `box-d` x Qwen3.5-4B-MLX-8bit: where a reply is longer than the clock, the floor is
the only number that can hold the run open. The router credits **2,607,191 ms** of prefix value across 36 rows in the window,
and prices none of the cuts.
**Measured** (48 h to 2026-11-25, this instance; #472 comment 14263) — the numbers the ruling was made from:
a 5-reply slice is 41 s of machine time at the median on the strata boxes and 375 s on `box-d` x
Qwen3.5-4B-MLX-8bit, while **95 %** of that pair's turns already exceed 60 s and nothing preempts a message
in flight (`SPEC-Q4`). The third unit considered, engine busy-seconds, measured 930 s busy inside a 1,174 s
span; the maintainer dropped it as unconvincing.

### SPEC-F4 — a newcomer gets no carve-out: under load it is refused

**Rule.** [SPEC-F4](routing-principles.md).
**Status:** partial — the direction is built (#513); the cap half stays a later decision.
**Today.** Two things were contradicted here, and they were different. One was the shape of the refusal
at the fleet bound: it had **no rank in it**, so a rank-1 arrival got `503 queue_full` while 255 waiters
that could all be `Owner Low` kept their places, and the ladder decided only who was *awarded* next.
Ruled and built 2026-11-29 (#513): at `queue_global_depth`, an arrival whose ladder key is strictly
better than the lowest-ranked waiter in its line takes that place, and the waiter goes back to the
**tail** — same future, same `allowed` rule, same key, same model, same patience deadline, only
`enqueue_time` and `seq` reset. Nothing in flight is touched (SPEC-Q4), a waiter paying a residency hold
here is not a victim (SPEC-F2), a waiter on the same rung is not a victim even if it asked first
(#386 ruling 2, and the line that keeps this from being jump-the-queue), and #342's per-key bound is
never displaced. Both directions are counted, with the rank that did the pushing, into
`queue_displacements` / `queue_times_displaced` / `queue_pushed_by_rank`.

The other half was a mis-reading of the same ledger, and it stands corrected here rather than rebuilt:
under overload a never-served conversation is admitted while requests that asked earlier are refused —
but what opens that door is #342's per-key waiting bound acting **at admission**, not patience eviction
(those refusals carry `error_class: queue_full` with `queue_wait_ms = 0`), and with arrivals genuinely
ordered the newcomer waits behind every request that asked before it and overtakes none.
`queue_wait_timeout_s` is not a jump-the-queue; this entry previously said it was, and #505 measured the
difference. No admission carve-out exists for a never-served conversation, which is as ruled. What
remains open is #472's policy question — whether a newcomer should be refused at admission once the
fleet is overloaded, rather than contending inside the shipped bounds — and SPEC-F4 itself defers the
cap to "a later decision".
**Proves it.** `tests/test_design_displacement.py::test_an_arrival_that_outranks_the_weakest_waiter_is_admitted_and_the_weakest_keeps_waiting`
— the ruling in one move: the place is taken, the victim is re-queued, nobody is refused.
`tests/test_design_displacement.py::test_a_rank_number_alone_never_buys_a_place` and
`tests/test_design_displacement.py::test_a_waiter_paying_a_hold_on_this_machine_is_not_a_victim` are the
exclusions the ruling names, and
`tests/test_design_displacement.py::test_a_waiter_pushed_repeatedly_ends_in_a_visible_timeout_carrying_its_counts`
is the bound that keeps a pushed caller from living in the line forever.
Live: `scripts/queue_guard.py` SPEC-F4 reads the three columns for the two shapes the rule forbids — a
push from a lower band than the waiter it pushed, and a displaced waiter that ends refused. Its no-data
verdict also reads `queue_displacement_enabled` from the router and says which of the three causes an
empty count has here — an older build, the switch off, or a mechanism that is on and idle (#528) — because
the hint that asserted the switch was off did so on a fleet reporting it on. The open
cap question keeps its own red test:
`tests/test_design_fairness.py::test_a_newcomer_is_not_admitted_while_the_contenders_that_asked_first_are_refused`
— **xfail (SPEC-F4)**, and it is asking the deferred half, not the one just built.
**Measured:** the displacement ruling is measured at the scheduler — the bound is only reached under real
offered load, and `scripts/queue_guard.py` says `nodata` on a fleet that has not been driven there, which
is the honest answer rather than a pass. The newcomer half stays as #505 measured it: simulated, 1-slot
machine, 28 turns from two conversations, patience cut to 1 s, refusals `{queue_full: 20,
queue_timeout: 3}` with every `queue_full` at `queue_wait_ms = 0`; with the depth bounds removed and the
16 contenders' arrivals staggered so ordering is a fact rather than an assumption, the newcomer waited
**951 ms** and **0** of the 16 were still queued when it took the slot; under the shipped bounds it
waited **576 ms**, again overtaking none.

## SPEC-R1 — refuse only at the fleet bound

**Rule.** [SPEC-R1](routing-principles.md).
**Status:** implemented, guarded as behaviour.
**Today.** Admission refuses at two admitted bounds and no other. `queue_global_depth = 256`,
admin-adjustable, is the fleet's waiting room; `queue_per_key_depth = 8` (#342) is how much of it one
credential may hold, checked **before** the fleet bound so a caller whose own line is full spends none
of it. What changed at the fleet bound itself (#513, SPEC-F4): the refusal is no longer the first answer
— an arrival that strictly outranks the lowest-ranked waiter on its line takes that place instead of
being turned away, so the bound now bounds how many waiters an arrival may **join** without outranking
one, and `global_queued()` may sit above it by the number of waiters currently displaced. The refusal
class, the `Retry-After`, and the per-key bound ahead of it are unchanged.
`queue_wait_timeout_s = 600.0` (#409) stays the patience bound, which the ruling does not object
to. The per-machine cap `queue_per_server_factor × max_concurrent` is **retired** (#393 comment 14939,
ruled 2026-11-27): after #497 made a waiter any machine's to award, a depth counted per box measured
which box the caller walked up to rather than anything about the request, so a saturated one-slot
machine refused at 10 waiting while 246 of the fleet's places stood free. The two things the cap was
holding — one machine's backlog eating the whole fleet line, and the cost of a fleet-wide parked scan —
are answered by the per-key bound and by `queued` staying what it always was: a per-machine fact about
the **drain**, read by #362's `Retry-After`, #344's eviction price and #314's startability, just no
longer a gate. The name keeps no card and takes no write; a deployment with a stored row gets it read
at boot and logged `setting_retired` (`settings_runtime.py`), the way #494 treats the award switch.
What the bound refuses with has since been tightened twice, and neither moved the bound: #642 takes the
`Retry-After` away from a per-key refusal, and #548 (ruling of 2026-12-13, option B) narrows the
all-candidates refusal's `Retry-After` to the **measured** candidates — the depth stays `global_queued()`,
but a full machine with no served-time sample is left out of the `min` instead of voting with its
1-second floor, and the floor answers only when nothing on the walk was measured, which is #66's rule
applied to the aggregation rather than to a single machine.
**Proves it.** `tests/test_design_queue_shape.py::test_a_caller_is_turned_away_only_when_the_fleet_bound_is_reached`
— drives a one-slot machine's queue to 12, deeper than the retired cap allowed, and asserts every
waiter is admitted; then drives to the fleet bound and asserts the `503 queue_full` arrives there.
`tests/test_routing_units.py::test_the_retired_per_machine_waiting_cap_is_gone` is the guard that the
gate itself does not come back. `tests/test_design_residency_award_release.py::test_a_residency_reentry_is_still_an_admission_and_the_depth_bound_answers_it`
— the bound is asked of a caller **re-entering** a box while it owes a residency hold, and answers `503
queue_full` exactly as it does for an ordinary arrival: a stand is a claim on a (machine, model) pair, not a
place in the fleet's line, so a paid hold cannot spend depth the caller would otherwise have been refused
(`proxy/router.py` turns that refusal into #314's hop to the next candidate rather than an answer).
Live: `scripts/queue_guard.py` SPEC-R1 — refusals by `error_class`,
plus #341's `admission_note`.
**Measured:** the retirement is what the 137-refusal window could not show — none were `queue_full`,
so the cap never fired and no ledger row named it. Measured at the scheduler instead: the design test
above was xfail before this commit and passes after, which is the only instrument that ever reached the
cap. What is still open under this id is not the machine's cap but the **per-model** bound #393's
ruling deferred to its own ticket and its own name: that ticket is **#641**, and its instrument shipped
while the ruling waits. SPEC-R1's guard read now reports how much of a window's depth refusals the one
asked-for model took, and the deepest crowd #446 ever priced for a single (machine, model) pair, so the
number exists before anyone argues about bounding it. `tests/test_queue_guard_model_exposure.py` pins what
that read reports, including the two ways it is blind — a router that carried no requested model, and a
fleet with residency off, where the depth sample was never taken — and pins that a lopsided distribution
is **never** a `gap` on its own, because no ruling has admitted a per-model bound. What #641 still needs
is the decision: whether an admission bound belongs there at all, and whether it counts a model fleet-wide
or a model on one machine. That question is now #648, split out as the ruling half, and the maintainer's
answer of 2026-12-13 (comment 23118, Option D) is **defer** — no bound and no unit chosen, because this
read has never run against this fleet's live numbers (the deployed build predates the instrument) and
picking a unit before measuring is how the retired per-box cap arose. The deferral is a record, not a
closure: SPEC-R1 stays open, `config.py`'s sentence about the per-model bound stands, and the read needs a
deploy before it can be taken, so the trigger is the next deploy rather than a separate one. When it comes
back, #324 (bounds the line, never the rate), #342's terms, and #513's displacement rule bind whichever way
it goes. #548's half lives here too, on the same refusal:
`tests/test_queue_full_hint.py::test_an_unmeasured_candidate_does_not_answer_for_a_fleet_that_has_one`
drives a mixed fleet — machine A warmed by the model only it advertises, machine B still inside its first
turn — and asserts the all-candidates `Retry-After` is A's ~4 s drain rather than B's 1-second floor, and
the three `fleet_drain_retry_after` cases in the same file pin the aggregation directly (a measured
candidate wins against an unsampled one, an all-unsampled walk still answers the floor, a walk that
collected nothing publishes no header).

## SPEC-R2 — a cold load is waited out, and a doomed load is paid once

**Rule.** [SPEC-R2](routing-principles.md).
**Status:** implemented, guarded as behaviour.
**Today.** `routing/warmth.py`: a load the engine reports as loading is waited out for
`warm_wait_timeout_s = 120`, and while it is loading the caller is answered `503 model_warming` with a
`Retry-After` rather than stepped over. A wait that runs out records a load failure, and the refusal that
follows it is its own class, `model_load_failed`; `warmth.load_failed` remembers the pair for
`warm_cooldown_s`, so later waiters do not pay the same doomed load. The memory ends on evidence, not on the
guard switch.
**Proves it.** `tests/test_design_load_failure.py::test_a_doomed_load_is_paid_once_by_the_line_behind_it`
— **green**; four callers want a model an opaque box cannot bring up, and the engine counts **one** refused
load across them, with the three behind it refused `model_load_failed` before their slots. The count has to
come from the engine: every router-side read looks identical whether a doomed load was paid once or four
times, which is why `EngineSpec.unloadable_models` exists. `test_the_memory_is_the_pair_not_the_machine` —
**green control**; the same box still serves its other model, because the memory is keyed `(server, model)`
and a rig that only measured the refusal would also pass if it blacklisted the machine. Rigs the Tier-2
path — an opaque engine whose warm-up probe *is* the load — with `load_fail_ms` above `warm_instant_failure_ms`,
so the refusal is read as a failed load rather than #181's mid-swap signature, which would earn the 3 s busy
cooldown and no memory at all.
Witnesses: `tests/test_warm_guard.py::test_a_failed_load_is_remembered_so_no_waiter_pays_the_wait_twice`,
`tests/test_admission_note.py::test_a_load_the_engine_failed_is_named_on_the_refusal_that_never_asks_again`.

## SPEC-R3 — a caller who hangs up stops the router's work

**Rule.** [SPEC-R3](routing-principles.md).
**Status:** implemented, design-proven (#517).
**Today.** `proxy/router.py`: a client socket close cancels the waiter out of the queue, and #322 extended
it mid-attempt — the abandoned dispatch returns its slot, names the caller, and records `499
client_cancelled` rather than a transport failure, with no failover and no health penalty. The boundary is
stated in the code that pays for it: the step is cancelled, the response and the client are closed, the slot
is released, the row is written, and the walk ends — "the engine's side of what follows is the engine's
business".
**Proves it.** Design: `tests/test_design_departure.py` — four proofs on booted engines, each with a control
in the same fleet. `test_a_vanished_caller_ends_the_walk_and_its_row_names_the_machine_it_held` measures
**whose clock the walk ran on**: a 1500 ms turn whose caller gives up at 300 ms is recorded at the caller's
time and not the engine's, and the same rig with #322's switch off books that abandoned turn as a `200` at
the full turn cost — which is what the rule prevents, and what makes the first assertion a measurement.
`test_an_abandoned_turn_is_never_asked_of_the_machine_that_was_idle` is the no-failover half the one-machine
witnesses cannot state: two boxes advertise the model, one is asked, and the spared box's **own engine log**
shows it was never asked at all — a candidate never reached writes no ledger row anywhere, so this is only
visible on the box. `test_a_flaky_caller_cannot_damage_the_standing_a_machine_earned` gives the box served
turns first, so it arrives with a real EWMA and a non-empty outcome window, then hangs up three times; the
figures are bit-identical afterwards and the machine still takes traffic.
`test_the_slot_a_vanished_turn_held_is_the_next_callers` reads the reclaimed capacity as the *next* caller's
`queue_wait_ms` rather than as a scheduler counter reaching zero. Checked by mutation four ways (each
reddening a named test: counting the abandon as an engine fault, failing over on it, keeping its slot,
booking it as a `502`) and green under two controls that neuter the neighbouring paths — #361's gate-wait
attribution and #169's queued cancel — so the file is reading #322's dispatch watch and neither.
Witnesses kept: `tests/test_client_cancel.py::test_client_socket_close_cancels_queued_waiter`,
`tests/test_client_cancel.py::test_abandoned_dispatch_returns_its_slot_and_names_the_caller`. Note the
record-keeping half is deliberately kept: `499` rows retain `server_id` and real `warm_gate_ms`, so a
departed caller's admission cost is visible.

## SPEC-R4 — a refusal never exposes another tenant's machine

**Rule.** [SPEC-R4](routing-principles.md).
**Status:** implemented, design-proven (#520).
**Today.** Refusal bodies are message ids resolved per language (#353) and name no shared server's load
state; the machines ride the log line. A note may name a machine only where it is the one this caller should
wait on (#341).
**Proves it.** Design: `tests/test_design_refusal_opacity.py` — six proofs, each on a **two-tenant** fleet,
because both witnesses below ran one tenant (the admin owned the machines *and* the key) and so never measured
another account's machine. `alice` holds one box and `bob` a box shared to everyone; `carol` joins the naming
proof with a box shared to nobody. Every proof reads both sides of the ruling: the caller's body, and the row
the same request left. A full queue is refused in byte-identical words whether the full boxes are alice's own
or bob's — the comparison is what makes it a measurement of the tenant boundary rather than of the wording —
with `Retry-After` kept and no machine named, while the row is null-server and its `admission_note` names the
full hosts. A wait that ran out behind bob's residency lease, and a swap the cooldown declines, quote nothing
about what bob's box is holding while their rows carry #381's `shadow_lease_owner` (the resident model itself).
The naming exception's outer edge is measured from three sharing shapes: each key names the boxes it may use
and no other, so a box shared to nobody appears in exactly one body. A parked account (#292) answers with its
state and its remedy, not with a server id or a username and not with a `Retry-After`; the last rung, the
router quoting a transport failure, is checked for the engine's `host:port`, which #289 keeps private. Checked
by mutation, nine ways: naming the full machines, dropping their `Retry-After`, blanking the row's note,
naming the machine a waiter sat behind, dropping the residency from its row, building the route sentence from
every host of the model instead of this key's authorized ones, naming the parked server, naming the engine's
address in the `502`, and naming the model a machine is kept on each redden exactly one named proof; four
controls stay green — #342's per-key bound, #381's verdict column, #344's eviction verdict, and the operator
log line, none of which this corpus reads.
Witness: `tests/test_admission_note.py::test_a_queue_full_refusal_blames_no_server_and_carries_no_prompt`,
`tests/test_admission_note.py::test_a_capacity_refusal_names_the_offline_machine_the_caller_is_not_told_about`,
`tests/test_admission_note.py::test_a_switched_off_machine_names_the_switch_in_the_note` (#938: the note
grows `offline(disabled)` for the operator and the caller's body still carries neither the id nor the word).

## SPEC-S1 — what a machine is good at should survive a restart

**Rule.** [SPEC-S1](routing-principles.md).
**Status:** implemented.
**Today.** `routing/metrics.py` keeps the scores in memory for the hot path, snapshots them to
`ServerMetrics` on the health cadence for the dashboard, **and reads them back at boot**
(`load_scores_from_db`, called from `main.py`'s lifespan beside `pin_table.load()`): the newest row of
each live server seeds the three EWMAs **and** the 1 h error window, with a snapshot older than 24 h
dropped rather than trusted. `main.py` also writes one final snapshot during shutdown beside
`flush_pins()` (#396), so a deploy loses neither the scores it had nor the interval since its last
snapshot.

The error window needed columns of its own. `error_rate_1h` alone is a ratio with no denominator — it
cannot say whether it saw three failures of ten or three hundred of a thousand, nor how much traffic
must arrive before it is superseded — and the window's own stamps are `time.monotonic()`, which is
process-relative, so nothing timestamp-shaped survives a restart. #491 stores the pair of counts the
ratio was computed from (`ServerMetrics.ok_1h`/`bad_1h`, NULL when the window held nothing, which is
not the same answer as a clean hour) and re-lays them across the span the row's wall-clock `ts` says
it measured, so the restored hour ages out at the rate the live hour would have aged out at instead of
buying a broken machine a free extra hour of blame — or a healthy one a free extra hour of credit.
What still comes back cold is the engine's own state: which models are loaded, and the pin a warm
machine's residency built.
**Proves it.** `tests/test_design_state.py::test_the_router_still_avoids_the_slow_box_after_a_restart`
— **green since #490** (was `xfail`) — for the latency term, with
`test_a_box_measured_slower_is_not_the_one_the_next_request_is_sent_to` as the control, and
`test_the_router_still_avoids_the_box_that_was_failing_after_a_restart` — **green since #491** — for
the error term, on two boxes made identical in every other score term so that losing the window
returns the tie the server-id tie-break resolves onto the failing box. The throughput seed is set equal in
both on purpose: #492 ruled that throughput ranks and latency is a tie-breaker, so a test that wants the
latency term to carry the answer has first to take throughput's full weight out of the running. That makes
the seeding a control isolating the term under test, not a hedge around a ranking that avoids slow machines
— the shipped score makes no such promise, and `docs/routing.md` §5 states the objective it does serve.
The mechanics of the persisted window (counts vs. ratio, NULL vs. measured zero, the age trim, and a live
window never being overwritten by the last process) are in `tests/test_error_window_persistence.py`. Live:
`scripts/queue_guard.py` SPEC-S1 prices what a boot still costs; boot boundaries come from gaps in the
snapshot loop, which runs whether or not traffic does — a restart detector, not an idleness detector.
**Measured:** **match** — 3 boots priced, +2,544 ms mean wait after a boot against the hour before
(API path, ledger-silence boundaries), on the build that did **not** reload the scores. After #490 the
same check priced what a restart still could not restore — models to reload, and the error window —
rather than the ranking; #491 closes the second of those two, and the check now prices the first
alone. Re-measuring that delta needs a deploy, which this instance has not had.
**Open beside it:** #413 asks the other half of the same question — a score measured *before* traffic
(benchmark at registration) rather than carried across a restart.

## What a machine may be believed to be

`SPEC-E*` entries have no queue behaviour to slice: they decide what the router is allowed to conclude, and
every other entry depends on those conclusions. They are the most heavily tested rules in the repo and the
least tested as *design*.

### SPEC-E1 — warm beats score

**Rule.** [SPEC-E1](routing-principles.md).
**Status:** implemented, design-proven (#515).
**Today.** `routing/scoring.py` ranks a warm candidate above an eligible cold one regardless of EWMA
latency: `_WARM_TIER` is the primary sort key and the score orders candidates only *within* a tier. The
capability tier outranks warmth, and a proven-absent route outranks both (`SPEC-E3`).
**Proves it.** Design: `tests/test_design_warmth.py::test_a_warm_box_keeps_the_traffic_when_the_cold_box_is_measured_faster`
— and the rig is the difficult part, because two mechanisms put a warm machine first: this tier, and #314's
startability door (`proxy/router.py::_prefer_startable`), which sends candidates that can begin the request
this instant ahead of those that can only queue. A cold candidate can never start now, so with an idle warm
box both agree and the tier is unobservable: flattening it changes nothing, and a proof written there would
stay green with the rule broken. The one place on traffic where the door is silent is **when no candidate
can start now** — `_prefer_startable` returns the list untouched — so the fleet puts the warm box mid-turn
and the cold box unresident, and the choice becomes which machine's queue to wait in. Residency is *earned*
(the first turn pays a warm-gate probe, read on the engine's own log, on a box that publishes load state so
§6.9's best-effort `ready` default never enters the rig), the cold box is then given a measured history 11×
better on latency and throughput through the router's own registry, and the ruling is read on both sides:
the request waits in the warm box's queue and is served there, and the cold box pays **nothing** — no
client turn, no gate probe, no model load — which is the half no comparator can state, because a candidate
never reached leaves no row anywhere. Checked by mutation three ways (tier flattened, tier inverted, score
promoted above the tier) and by a control in the other direction: neutering `_prefer_startable` leaves both
tests green, which is what proves this file reads SPEC-E1 rather than #314.
`tests/test_design_warmth.py::test_the_warm_preference_ends_when_the_model_is_no_longer_resident` is the
other edge: the tier rewards *residency*, not the machine that once served, so loading a second model on the
warm box — which pushes the first out — hands the traffic to the faster cold box with its own load, and a
stale resident verdict reddens it.
Witness: `tests/test_routing_units.py::test_scoring_warm_beats_cold_even_if_cold_is_faster`,
`tests/test_capability_routing.py::test_the_capability_tier_outranks_the_warm_preference` (the capability
boundary the ruling concedes, which this fleet does not model).

### SPEC-E2 — absence of evidence is not evidence of absence

**Rule.** [SPEC-E2](routing-principles.md).
**Status:** implemented, design-proven (#518).
**Today.** A capability answering `false` excludes; no answer keeps the machine and ranks it last (§4 of
`routing.md`); `unmeasured` is its own state and never folds into `unsupported` (#64, #239).
`proxy/eligibility.py`, `proxy/route_matrix.py`. The ranking clause needed #519 first: eligibility sorted
candidates by §6.9's `(capability penalty, warmth, server id)` and handed the list to `rank_candidates`,
which sorted it again without the capability term — the last sort is the order the walk dispatches in, so
the tier was discarded before any machine was asked. It is now threaded to `rank_candidates` and
`order_pool`, and leads both sorts.
**Proves it.** Design: `tests/test_design_capability_silence.py` — six proofs on booted engines, and every
capability answer in them is the box's own `/v1/models` answer (`EngineSpec.reports` / `EngineSpec.denies`),
read through discovery, not an overlay the test wrote onto the row. The ranking proof builds the same two
boxes in both creation orders and requires the same machine to answer, which is the only way to measure
§6.9's tier rather than the server-id tie-break; its control has the box report an *unrelated* flag, so a
rig that quietly preferred the box that spoke up would fail it. The exclusion proof reads the spared box's
own engine log — an excluded candidate leaves nothing caller-side to see — and its control asks the same
denying fleet plain turns, which it must take. The all-silent fleet is served with no refusal row, against
the all-denying fleet's `400 capability_not_supported` and exactly one null-server ledger row with neither
box asked. Checked by mutation, nine ways (#518): silence-as-denial, exclusion neutered, the router's own
refusal neutered, the requirement taken from the machine rather than the request, the #519 bug re-created,
and silence-as-capability each redden a named proof; three controls stay green.
Witness: `tests/test_route_matrix.py::test_a_door_that_was_not_probed_leaves_its_routes_unmeasured`,
`tests/test_thrash_analytics.py::test_a_server_neither_path_can_read_is_unmeasured`.

### SPEC-E3 — an answer's source decides its authority

**Rule.** [SPEC-E3](routing-principles.md).
**Status:** implemented, guarded as behaviour.
**Today.** `proxy/route_matrix.py` and `proxy/eligibility.py`: `origin-answer` and `known-by-version` may
exclude and may skip a load; a `native-read` inference may cancel a probe and rank, never exclude; a
declared word outranks a probe, a live answer outranks a stored verdict, and proven-absent removes the
machine from candidacy (#305, #317, #327, #330).
**Proves it.** Design: `tests/test_design_route_authority.py::test_a_route_its_own_engine_proved_absent_takes_that_machine_out_of_the_running_for_that_route`
— three boxes whose verdicts the battery *produced* rather than a test seeded (`EngineSpec.no_routes` is a
surface a box genuinely does not mount, so its `404` pair is #310's proven negative; `EngineSpec.probe_blind_routes`
mounts the surface but refuses the generation-free probe, storing the identical word on a box that answers
real traffic). The ruled-out box is given the *faster* measured history, so the exclusion has to cost
something, and the proof is read on the spared box's own request log — a host candidacy never reaches leaves
no ledger row: its log holds the battery's probe and no client turn. The exclusion is then shown to be a fact
about one surface, not a ban on the machine (the chat floor has no verdicts and that box still serves it), and
the total case refuses with `endpoint_not_supported` naming which source said no (#330 scope 7). The
precedence half is measured as traffic: the mis-read box is reopened by its own live answer, reached through
the pinned-caller exception, and takes the next fleet-wide ask while its stored row still says `unsupported` —
outranked, not rewritten. Checked by mutation in both directions: neutering `route_absent_servers` (always
`{}`) reddens all three, and dropping #233's live-answer clause reddens the third alone.
Witness: `tests/test_route_knowledge.py::test_a_version_is_matched_only_where_the_table_was_measured_at_that_version`,
`tests/test_route_gap_memory.py::test_answering_the_route_otherwise_is_positive_knowledge`. The 2026-11-04
amendments that widened this are themselves reversals of #305's narrower boundary, logged on #309.

### SPEC-E4 — resident is what three current facts agree on

**Rule.** [SPEC-E4](routing-principles.md).
**Status:** implemented, guarded as behaviour.
**Today.** `routing/startability.py`: residency is the union of this process's warm flags, the engine's
load-state answer, models in flight on the scheduler, and — for the two families #375 named — the model this
machine last served, projected one-way into the scheduler with the deadline of the claim each mirrors.
`unknown` is never `loadable`, and an engine calling a model absent does not lift a router's hold (#366,
#397) or an inference (#375). Where those facts are *acquired* is the warm gate: `routing/warmth.py`'s
`ensure_warm` reads the engine's native publish (`proxy/engine_state.py`, Tier 1) and falls back to a
1-token probe on a family that publishes nothing (Tier 2), so the difference between "answered `loaded`",
"answered `not-loaded`" and "nobody answered" is what decides whether an engine is asked at all.
**Proves it.** Design: `tests/test_design_residency_facts.py::test_an_engines_own_loaded_answer_admits_while_silence_has_to_be_proven_again`
— two `single_model_mode` boxes identical in every respect except the one surface this rule reads: one
publishes load state (LM Studio's `/api/v0/models`, whose per-model `state` its OpenAI list omits, and the
rig's `EngineSpec.native_load_state` derives that state from what the box actually holds rather than from
the spec), the other publishes nothing. Both load their model and pay the gate to do it; then
`warm_valid_s` is set to its floor and the run waits, so this process's warm proof expires **while both
engines still hold what they loaded** — which is the situation the ruling is written for and no witness
could create, because every witness built the facts directly instead of letting one of them die. The re-ask
is then measured on each engine's own request log, where a gate probe is a separate ask from a client turn:
the publishing box costs **zero** extra engine asks (admission carried by the engine's word), the silent
box costs exactly **one** (`unknown` is never folded into `loadable`). Checked by mutation in both
directions: ignoring the publish entirely (`state_adapter_for` answers None) reddens it on the first half,
and folding a missing answer into `loaded` reddens it on the second. Witness:
`tests/test_startability.py::test_no_fact_is_unknown_and_never_loadable`,
`tests/test_startability.py::test_the_projection_expires_when_the_warm_proof_does`,
`tests/test_startability.py::test_a_model_in_flight_here_is_resident_whatever_the_mirror_says`.

### SPEC-E5 — inference about a one-model machine only ever turns the flag on

**Rule.** [SPEC-E5](routing-principles.md).
**Status:** implemented, design-proven (#521).
**Today.** `proxy/single_model.py`: discovery may set `single_model_mode` true and never false, and every
surface where naming the value is a decision stamps `single_model_human_set_at`, after which inference
refuses to run. The flag it writes is what #98's model gate obeys on every admission, so an inferred
verdict changes the fleet's shape rather than only a column.
**Proves it.** Design: `tests/test_design_one_model_inference.py` — five proofs on a booted one-box fleet
whose box publishes LM Studio's `GET /api/v0/models` (`EngineSpec.native_load_state`), so the residency the
verdict is built from is the box's own answer and never an overlay the rig wrote onto the row. Each proof
reads the **engine's clock**, because "one model at a time" is a claim about what a box was asked to hold at
once: a ledger row describes the caller, and the flag itself would be a column read back to itself. The
unbound fleet serves m1 and m2 inside one another's windows with no queue wait, so a verdict that turns
nothing on cannot bind traffic; the forced cycle that turns the flag on then puts m2's first ask — client turn
or #103's warm-up probe — after m1's turn ends, and serves it with `queue_wait_ms` rather than refusing it
(#98 defers a swap, it does not reject the caller), with one attributable audit row (`actor_id` NULL,
`engine_inference`). Two cycle kinds on one engine answer decide opposite fleets: the health loop's ordinary
cycle writes nothing and leaves both slots usable, the forced cycle closes them. After the box stops
reporting residency at all (`unload_all`) the flag stays on with #255's contradiction sentence and the fleet
still serialises — one-way as continuing behaviour, not a value sitting in a column — and with
`single_model_human_set_at` set the identical evidence writes nothing and the person's shape is what traffic
sees. Checked by mutation, six ways (#521): #98's gate dropped from the arrival door, inference allowed to
lower the flag, the human-stamp guard dropped, inference run on cached cycles, the contradiction sentence not
appended, and the inferred write made unattributable — each reddens exactly the proofs that claim that clause,
and the two mutations that first reddened a second clause were rewritten to break one. Four controls stay
green: the gate's shared-backlog pick, #400's quiet hold (this rig turns the lease off, so nothing here may
lean on it), #381's shadow verdict column, and the `queue_full` operator log line.
Witness: `tests/test_single_model_inference.py::test_a_human_stamped_flag_is_never_touched_by_the_first_fingerprint`,
`tests/test_single_model_inference.py::test_lmstudio_that_cannot_answer_is_a_stated_absence`.

---

## Open decisions this document does not settle

These are `decision`-labelled tickets. Nothing here may proceed on them without the maintainer; the
`decision` label remains the one place they have to read.

| Ticket | Asks | Where it touches |
|---|---|---|
| #475 | Is waiting one turn on a warm machine ever cheaper than starting now on a machine that must re-prefill? | SPEC-Q2's blind spot, and the price #480's slice boundary pays. #438 and #466 are the measurements it needs: the shadow charges a hold three turns and credits one re-prefill, and `conv_residency_enforce_ratio` is 0.0 live |
| #476 | Are `previous_response_id`, the connection pin and a residency hold one affinity mechanism, or a ladder of claim strengths? | SPEC-C1, and the residency half of SPEC-H1–H3 — **answered (comment 15147, 2026-11-28)**: keep the three records, share only the bounded-claim primitive, and a supplied parent is corroborating evidence for identity rather than proof or a claim. Both halves are now built: the identity half as #514, the primitive as `routing/claims.py` (2026-12-15). The ticket stays open only as the record of the decision |
| #403 | Does the swap guard bind a waiter already parked on that machine, or only the candidate walk | SPEC-M3 — **answered (on #499, comment 24613, 2026-12-14, option A)**: the guard binds the award as well as the walk, and a waiter it declines **waits the hold** rather than being refused (#165), with #333's starvation floor carried across. **Placement answered too** (27414, 2026-12-20): the held state is read on the take/dispatch side, not in `_may_award`, and held waiters keep their #352 place and stay non-displaceable |
| #414 | May a measured hand-over price set the rotation ceiling by default, or stay advisory | SPEC-M4 |
| #342 | Bound how many requests one key may have waiting at once | SPEC-R1's replacement for the per-machine cap, and SPEC-F4's fix at admission rather than eviction |
| #355 | May a chain yield when its pinned server starves? | SPEC-C1 — **answered (comment 13434)**: option 2, yield only when the conversation can be reconstructed, judged from the request in hand and never from anything the router kept. The reading half and the **forced** move — holder unable to serve the turn at all — are built; what the ticket carries now is the priced swap off a holder that is up but busy, which needs #414 |
| #413 | Benchmark at registration; a benchmark button | SPEC-S1, SPEC-M4: a persistent score and a measured score are two answers to the same question |
| #431, #432, #435, #410 | Queue and admission shaping from earlier runs | SPEC-Q3, SPEC-R1, `routing.md` §6 |

**#375 is no longer on this list** (ruled 2026-11-18, comment 13394): a single-model engine's last-served
model is a residency **fact** for oMLX and LM Studio, and stays unknown for vLLM and hosted OpenAI-compatible
endpoints; a wrong guess bounces to the next candidate rather than waiting. #497 shipped the fleet-wide award,
`warmth.py` the inference. What that ruling did not settle is whether a lease claim may be cut short by a
waiter that has already waited as long as the claim has left to run — #478 asks it, and `SPEC-M1` measures it.

**#472 is no longer on this list** (it was, until 2026-11-26): all four of its rulings are answered — the
rotation (SPEC-F1), priority decides (SPEC-F2), no carve-out for a newcomer (SPEC-F4), and the unit of a
slice — since #664, `conv_residency_window_s` of ownership **and** `conv_residency_min_replies`
replies, both spent (SPEC-F3). #480 and #478 carry those as mechanisms, and what remains open there is a
*measurement* question (#438, #466), not a decision.

---

## The corpus and the guards

Two forms per ruled behaviour, sharing these ids.

**Simulated fleet.** `tests/sim_fleet.py` boots the real router against N fake engines with a cost model —
`swap_ms` per model change, `cold_chain_ms` per new conversation — so "thrashing costs X" is an assertion
rather than an adjective. Two measurement levels: scheduler-level (`bare_server`, `park_waiter`,
`granted_in_order` — the real `acquire_slot` and `WaitQueue`, no HTTP) for award order and refusals;
request-level (real router and fake engines under uvicorn) for pinning, residency and scores. A conversation
must send its growing history (`chat(..., history=True)`), because that is what a prefix is.

- `tests/test_design_queue_shape.py` — SPEC-Q1, SPEC-Q3, SPEC-Q5, SPEC-R1
- `tests/test_design_inflight.py` — SPEC-Q4
- `tests/test_design_start_now.py` — SPEC-Q2
- `tests/test_design_residency_facts.py` — SPEC-E4
- `tests/test_design_priority.py` — SPEC-P1, SPEC-P2, SPEC-P3
- `tests/test_design_thrash.py` — SPEC-M1, SPEC-M4, SPEC-C1
- `tests/test_design_fairness.py` — SPEC-F1, SPEC-F2, SPEC-F3, SPEC-F4
- `tests/test_design_displacement.py` — SPEC-F4, SPEC-F2, SPEC-P1
- `tests/test_design_residency_award_release.py` — SPEC-H4, SPEC-F2
- `tests/test_design_load_failure.py` — SPEC-R2
- `tests/test_design_departure.py` — SPEC-R3
- `tests/test_design_refusal_opacity.py` — SPEC-R4
- `tests/test_design_route_authority.py` — SPEC-E3
- `tests/test_design_capability_silence.py` — SPEC-E2
- `tests/test_design_one_model_inference.py` — SPEC-E5
- `tests/test_design_state.py` — SPEC-S1
- `tests/test_residency_stateless_endpoints.py` — the stateless exemption (#690 speech/image, extended by
  #984 to embeddings and the structured-decision doors; provisional, no conversation identity or residency ask)
- `tests/test_design_warmth.py` — SPEC-E1
- `tests/test_design_prewarm.py` — SPEC-M2
- `tests/test_design_parent_evidence.py` — SPEC-C1
- `tests/test_design_thrash_interleaving.py` — SPEC-H1, SPEC-P1
- `tests/test_design_claim_expiry.py` — SPEC-H1
- `tests/test_design_residency_slots.py` — SPEC-H1, SPEC-F2
  Every residency rig before #897 was a one-slot machine — nineteen of the thirty residency-enabled servers
  the suite creates name `max_concurrent=1`, ten take a helper's default of one, and the one two-slot
  residency server has two slots *so that nothing queues* — while the live fleet runs residency on boxes of
  1, 2 and 3 slots. The file is the rig the maintainer asked for in the 2026-12-11 dump: a residency box
  with two execution slots and several accounts. Two of its four tests are controls that prove the box
  really has two slots (a conversation's own next turn is generated beside the turn that made it warm, and a
  request for a *different* pair walks into the spare slot while a stranger stands held for the first), and
  the other two read what a hold does at that slot count: waiters are released into **both** slots together,
  and an arrival that is not the resident pays a hold **while a slot sits spare**. That last shape is pinned,
  not endorsed: #896 asks the maintainer whether a spare slot should be free to take such an arrival, and the
  test says so in its own words so the answer edits a named assertion.
- `tests/test_design_context_fit.py` — no id, and that is the entry: #573's ruled stance ("the router never
  estimates whether a request fits a machine's window") is one of §11's idless policies, so it has no queue
  behaviour for a corpus test to prove. What the file holds instead is the negative proof an idless rule
  still needs — a box whose advertised window is smaller than the prompt is still the box that is asked, and
  still the box that is asked with a wider machine beside it — armed against the two mutations that would
  reinstate a fit check, a filter and a sort.

Green controls are part of the corpus on purpose: a run of only red tests cannot tell you which part of a
mechanism still works.

**Live guards.** `scripts/queue_guard.py` answers the same questions from a running router's ledger, on
demand — not on a schedule, because "has the pattern changed in practice" is asked less often than a test is
run. Fifteen checks, one per ruled id — sharing their ids: `SPEC-Q1`, `SPEC-Q2`, `SPEC-P1`, `SPEC-M1`,
`SPEC-C1`, `SPEC-H1`–`H4`, `SPEC-F1`–`F4`, `SPEC-R1`, `SPEC-S1`. Two of them read a neighbouring rule from
the side rather than their own: `SPEC-M1`'s check also measures `SPEC-M4`'s ping-pong, and `SPEC-F3`'s
measures the boundary `SPEC-F1` rules.

```bash
python -m scripts.queue_guard --data-dir ~/router-data                    # last 24 h, text
python -m scripts.queue_guard --base https://router.example --token-file tok   # remote, admin API only
python -m scripts.queue_guard --window 7d --out base.json
python -m scripts.queue_guard --baseline base.json                        # what moved since
python -m scripts.queue_guard --strict                                    # exit 1 on any gap
```

Verdicts are `match` · `gap` · `info` · `nodata`, and `nodata` with a reason is preferred to a generous
`match` on evidence that is not there — a quiet fleet must not read as a compliant one. `--data-dir` reads
every ledger column; the admin API carries the columns the checks actually read, including the ownership
ladder's three (`key_priority`, `request_priority`, `caller_is_owner`), which landed on the requests read in
#471 — before it the tier comparisons in SPEC-P1 and SPEC-F2 could only run on the machine holding the
database, which is the wrong machine for a hosted router. A `None` therefore means *this row recorded
nothing* (a keyless caller, a refusal with no machine, an older build) on both paths, and never *this reader
cannot see it*. Thresholds come from the router being measured, and a number the reader could not read live is
labelled as an assumed default. Read-only: ledger reads and four admin GETs (#470 added
`/analytics/live`, whose `startability` map is what lets SPEC-Q1 tell an avoidable idle-fill miss from
one the engine never taught the router about).

**Coverage of the 32 rules.** Twenty-eight ids have a design-corpus test (`SPEC-Q1`–`Q5`, `SPEC-P1`–`P3`,
`SPEC-M1`, `SPEC-M2`, `SPEC-M4`, `SPEC-C1`, `SPEC-F1`–`F4`, `SPEC-R1`–`R4`, `SPEC-S1`,
`SPEC-H1`, `SPEC-H4`, `SPEC-E1`, `SPEC-E2`, `SPEC-E3`, `SPEC-E4`, `SPEC-E5`); fifteen are read by a live guard check — the ids `scripts/queue_guard.py` declares with `spec=`, which is `SPEC-Q1`, `SPEC-Q2`, `SPEC-P1`,
`SPEC-M1`, `SPEC-C1`, `SPEC-H1`–`H4`, `SPEC-F1`–`F4`, `SPEC-R1` and `SPEC-S1` — and thirteen have both.
The four with no simulated proof of that kind split two ways. Two are guarded as **behaviour** only, by the
witness tests named in their entries: `SPEC-M3`, which keeps the behaviour from breaking but cannot say the
design is met — #403's ruling of 2026-12-14 settled its boundary, so a rig built today would be measuring a
bound that now exists, and #375's owed rotation proofs are what a rig would have to say about it — and
`SPEC-H5`, whose aim the simulated fleet does dispatch end to end, but whose reason is a prefix persisted to
disk, a cost none of these engines ever pays, so its witness says the rule holds and cannot say it was worth
buying. The other two are read live and not by a rig: `SPEC-H2` and `SPEC-H3`, because what they rule
on is what a hold costs under real traffic, which a simulated fleet cannot say. `SPEC-H1` left that list when
#723 wrote `tests/test_design_thrash_interleaving.py`: one delay per run of service, and a run that ends at the
window and the reply floor together, are countable on a box that bills itself for changing its prefix — which is
the run's shape, not what it costs on a real fleet, and that stays the guard's read. Two ids left that list as their rigs
landed: `SPEC-Q2` when #522 wrote `tests/test_design_start_now.py`, and `SPEC-H4` when #572 wrote its design
tests; #587 added the witnesses for the two `SPEC-H4` shapes those tests did not reach — a hold the award moves
twice, and the never-asked hop that leaves no column behind — and the census that runs the guard's own read over a
simulated fleet, so the `never_asked: 0` it reports is checked on rows this repo produces.
No id is without a proof of some kind:
`SPEC-F3` has the live pre-flight read and, since #480 shipped the boundary, the simulated read in
`test_a_conversation_gives_up_the_machine_at_its_replies_rather_than_its_clock`.
`tests/test_routing_spec_currency.py` enforces that the ids in the principles file, this file, the corpus
and the guard agree, that every entry states a status from the declared vocabulary, names a proof or says
what is missing, and that each principle stays short enough to quote.

**First live read** (24 h to 2026-11-25 12:24 UTC, https://router.example, 4,537 rows over 6
machines; kept as a baseline file so `--baseline` can answer "what moved since"):

| Check | Verdict | Measured |
|---|---|---|
| SPEC-Q1 | gap | 76 of 1,286 evaluated awards (5.9 %) `idle_fill`; all `startable: unknown` (#470) |
| SPEC-P1 | match | 0 `owner_pass` awards; ladder half `nodata` on the API path |
| SPEC-M1 | nodata | no machine in the ruled shape (every machine carrying traffic has `single_model_mode` off) |
| SPEC-C1 | info | 101 holds, 4,527 s credited, 0 chain deaths, 646 turn gaps over a minute |
| SPEC-H1 | gap | 22 of 101 holds ran to the 300 s cap (#446) |
| SPEC-H2 | gap | 51 `below-floor` rows mis-describing their own subject (#465, pre-#465 spelling) |
| SPEC-H3 | gap | 12,584 s of hold wait, 0 `price` declines, `conv_residency_enforce_ratio` 0.0 (#466, #438) |
| SPEC-R1 | match | 137 refusals, 0 `queue_full`, 81 `queue_timeout` |
| SPEC-S1 | match | 3 boots priced, +2,544 ms mean wait after a boot against the hour before (ledger-silence boundaries) |

The two fairness checks joined after that run and were first read over **48 h to 2026-11-25 13:46 UTC** on
the same instance (6,125 rows, 8 machines with traffic):

| Check | Verdict | Measured |
|---|---|---|
| SPEC-F1 | gap | 2 of 8 pairs held one conversation two turns or more past the 60 s bound while another was refused or waiting; worst 112 turns / 1,230 s (#472) |
| SPEC-F2 | nodata | the admin API carried no key tier at that read (#471, since landed); the simulated corpus is red on the rule |

**Re-read after #478 and #480 ruled their bounds** (24 h to 2026-11-26 07:31 UTC, same instance, 4,448 rows,
8 machines with traffic; `secure_content/guard_480_slice_24h_post480.json`). The `SPEC-M1` row is the same day's
earlier read — 24 h to 04:50 UTC over 4,174 rows — because the slice changed nothing about the fleet shape that
makes it `nodata`:

| Check | Verdict | Measured |
|---|---|---|
| SPEC-M1 | nodata | only `box-e` is a single-model machine and it served 4 turns, under the guard's 5-turn floor (#470); `box-d` changed resident model 104 times with the flag off |
| SPEC-F1 | info | 96 runs went past the ruled slice (60 s with the 3-reply floor spent), none while another conversation was refused or waiting; read under #480's two halves the clock bound 81, the reply cap 4 and both 11 — that reply half is retired by #664, so a re-read counts one bound (read 2026-11-26, pre-#664) |
| SPEC-F3 | info | the ruled clock can bind on 4 of 11 pairs; on 1 the floor alone is the bound (earliest cut 336 s = 5.6x the bound); on 6 no run reached 3 replies at all |

`SPEC-F1`'s verdict moved from `gap` to `info` because the bound moved: the earlier reading measured
**engine seconds** against `conv_residency_window_s`, the new one measures **wall clock with the reply floor
spent** against the ruled slice, on a window where nothing was refused while a pair was owned. The run lengths that opened
#472 are unchanged.

**Re-read after #664 shipped and the instance was deployed to it** (1 h to 2026-12-11 08:37 UTC, same
instance on `dev-cf06e32`, 695 rows, 7 machines with traffic; `--window 1h` because the deploy was 84 minutes
old, admin API only, no inference load). The build carries #664's yield rule and its checks together, so this
is the first table where a slice has one bound:

| Check | Verdict | Measured |
|---|---|---|
| SPEC-Q1 | match | 362 evaluated awards, all of a shape #497 can produce (362 `same`, 0 order disagreement) |
| SPEC-Q2 | info | 4 of 695 rows passed a warm machine over, all 4 `wait-cheaper`, 0 `start-cheaper`, 0 unpriceable |
| SPEC-P1 | match | no award in the window was decided by the owner rung; 362 were evaluated by the shadow, so the instrument was live |
| SPEC-M1 | nodata | single-model machines served too few turns to measure a lease (#470's floor) |
| SPEC-C1 | info | 55 holds, median 93.5 s; 52 rows credit 5,704,240 ms of re-prefill; 0 chains re-homed off a holder that could not serve |
| SPEC-H1 | info | 0 of 55 holds at the 300 s cap; endings grace 3 / window 3 / award-elsewhere 18; **0 rows naming either retired ending** |
| SPEC-H2 | info | every decline reason seen names the conversation it measured |
| SPEC-H3 | gap | 6,158.3 s of hold wait, 0 `price` declines, `conv_residency_enforce_ratio` 0.0 read live (#610, #438) |
| SPEC-H4 | match | all 209 rows served on a residency machine were consulted: 55 paid a hold, 154 owed nothing |
| SPEC-F1 | info | 0 runs past the boundary while another conversation waited; 4 overruns with nobody asking; clock the only bound that fired |
| SPEC-F3 | info | the clock can bind on 3 of 3 pairs before 5 replies; the floor costs more than the clock on 0 |
| SPEC-F2 | nodata | 0 displacement rows and no tier cohort reached `MIN_QUEUED_PER_TIER` (#622's rule: no contention to decide in) |
| SPEC-F4 | nodata | no row carries a displacement count and no refusal reached the depth bound |
| SPEC-R1 | match | 8 refusals, 0 at a depth bound and 0 at the patience bound |
| SPEC-S1 | match | 1 boot priced (the 07:36Z container swap), +0 ms mean wait after it, no waiting baseline to ratio against |

Two things that table says which are easy to misread. `SPEC-F2` reads `nodata`, and that is #622's rule
doing its job rather than the inversion above healing: this hour had **357 rows that waited for a slot** but
no tier cohort of 10 queued attempts, so the proxy has no cohorts to compare and the 7-day read's
partly-inverted medians cannot be reproduced from a window this quiet. `SPEC-H3` stays `gap` for the same
reason on a build that has #664's yield rule in it — the acting gate is still milliseconds against
milliseconds, so #610's ruling is what would move it, not another read.

**First read taken wholly on the deployed build** (#669: 5 h, 07:43–12:43 UTC 2026-12-11, the same instance
on `dev-cf06e32` — Coolify's service updated at 07:16:34Z, so every row in the window post-dates the deploy —
6,163 rows, 8 machines with traffic; admin API only, no inference load;
`secure_content/guard-5h-cf06e32.json`). Where the table above had to be taken 84 minutes after a deploy,
this is the window #669 was opened for: every row was written under the AND rule by the build that measures
it, so no figure here spans a rule change:

| Check | Verdict | Measured |
|---|---|---|
| SPEC-Q1 | match | 3,050 evaluated awards, all of a shape #497 can produce (3,050 `same`, 0 order disagreement) |
| SPEC-Q2 | info | 207 of 6,163 rows passed a warm machine over: 206 `wait-cheaper`, 1 `start-cheaper`, 0 unpriceable; 199 of the wait figures are the one-second floor |
| SPEC-P1 | match | no award was decided by the owner rung (3,050 evaluated by the shadow); owners waited 7,440 ms median against strangers' 0 ms |
| SPEC-M1 | match | the one single-model machine held ≥2 turns per model change and re-loaded nothing inside its 180 s lease |
| SPEC-C1 | info | 604 holds, median 59.8 s; 564 rows credit 58,990,137 ms of re-prefill; 0 chains re-homed or died; 941 turns resumed after a minute |
| SPEC-H1 | info | **0 of 604 holds at the 300 s cap**; endings grace 9 / window 28 / award-elsewhere 327; **0 rows naming either retired ending**; longest hold 284.7 s |
| SPEC-H2 | info | every decline reason names the conversation it measured |
| SPEC-H3 | gap | 40,643 s of hold wait, 0 `price` declines, `conv_residency_enforce_ratio` 0.0 read live; 27.0 tokens processed per token produced (#610, #438) |
| SPEC-H4 | match | all 1,918 rows served on a residency machine were consulted: 604 paid a hold, 1,314 owed nothing, 507 carry #531's second ask |
| SPEC-F1 | info | 0 runs past the boundary while another conversation waited; 34 overruns with nobody asking; clock the only bound that fired; 132 runs held open by the floor |
| SPEC-F3 | info | the clock can bind on 6 of 18 pairs before 5 replies; the floor costs more than the clock on 0; 12 pairs never reached 5 replies |
| SPEC-F2 | nodata | 3,097 rows waited for a slot, 0 displacement rows, no tier cohort reached 10 queued attempts (#622's rule) |
| SPEC-F4 | nodata | no row carries a displacement count; 3 refusals reached the depth bound (#528's switch read) |
| SPEC-R1 | match | 343 refusals, 3 at a depth bound, 0 at the patience bound; `boristsr/claude-mem` took all 3 |
| SPEC-Q2 (hop) | nodata | 3 refusals name a full queue, no served row carries a #314 hop |
| SPEC-S1 | info | no boot boundary in the window — nothing restarted, or the fleet was never idle enough for that to show |

Read this table beside SPEC-H1's and SPEC-F1's entries above, which carry what the two slice verdicts mean
and why the 7 d window's `gap`s (`SPEC-F1`'s contended pair, `SPEC-H1`'s four cap waits) are all on the
pre-deploy side: `secure_content/probe_cap_rows_since_deploy.py` walks 6,605 rows from 07:00Z forward and
finds no row naming `hold-cap-reached`, `pair-contended`, `turns-elapsed` or `cap-spent`, so nothing in the
clean window was written by a rule #664 retired. Two of the older `gap`s outlive the deploy for other
reasons and are unchanged by it: `SPEC-H3` is #610's unwired price gate, and the `nodata`s are #513's
displacement instrument on a fleet whose depth bound three refusals reached without any row recording a
count.

`docs/routing.md` §13 stays the place knob defaults are stated; this file names a knob only to say what was
ruled about it.
