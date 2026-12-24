# Routing spec — status and evidence

This file says **whether the code matches what was ruled** for each routing principle. It is one half of a
two-file contract:

- [`routing-principles.md`](routing-principles.md) — the **rules**: the maintainer's ruled wording, one
  entry per `SPEC-*` id, short enough to quote.
- `routing-spec.md` (this file) — **status and evidence** for the same ids: where the mechanism lives,
  what proves it, and what a live fleet measured.
- [`routing.md`](routing.md) — what routing does today, pinned to the code by
  `tests/test_docs_currency.py`. Where this file and `routing.md` disagree about behaviour, `routing.md`
  wins and the status line here is stale.
- [#309](https://github.com/boristsr/buncha.ai/issues/309) — the decision history: why each ruling was
  made and every reversal.

## What this is not

- **Not the rules.** A rule missing from `routing-principles.md` is a drafting mistake.
- **Not a second current-state document.** `Today` lines describe the code they grade; if the two
  disagree about what happens, `routing.md` wins.
- **Not the decision log.** Reversals and rationale live on #309; a reversal still needs the maintainer
  per `AGENTS.md`'s triage rule.
- **Not the tuning guide.** Knob defaults live in `routing.md` §13 and the Settings page. A knob appears
  here only where a ruling concerns it.

## Reading an entry

Every entry uses the same four fields:

| Field | Meaning |
|---|---|
| **Rule** | Link to the principle's wording, under the same id. |
| **Status** | `implemented` · `partial` · `not built` · `contradicted` · `decision pending`. |
| **Today** | Where the behaviour lives — file, setting, or *nowhere* — and any gap between the rule and the code. |
| **Proves it** | A simulated-fleet test in `tests/test_design_*.py`, a live check in `scripts/queue_guard.py`, or a **witness**: an existing test that guards the behaviour without testing the design. A witness is the weakest proof and is labelled as one. |
| **Measured** | What the live guard read on a named instance over a named window, where one exists. |

`contradicted` is deliberate: the code does the opposite of what the maintainer ruled, and the corpus
test for it is **red by design** (`xfail(strict=False)` naming the id). Nothing is deleted or weakened
to make a ruled expectation pass.

### Facets

`Q` queue shape and admission · `P` priority and ownership · `M` model thrash · `C` conversation and
prefix thrash · `H` model residency holds · `F` fairness over one warm machine · `R` refusal posture and
the caller · `S` state across time · `E` what a machine may be believed to be

---

## SPEC-Q1 — one global queue feeding machines as their slots free up

**Rule.** [SPEC-Q1](routing-principles.md)

**Status:** implemented; the live half needs a re-measure.

**Today.** One fleet-wide `WaitQueue`; the award searches it rather than a machine-local queue.
`ServerScheduler._may_award` lets a waiter be awarded wherever it parked, or wherever its `allowed` set
names the machine whose slot freed. An empty `allowed` keeps the waiter bound to the machine it parked on
(#66). The grant travels: `QueueEntry.granted_by` names the granting machine, and the proxy re-homes the
request there. `ServerScheduler.not_serving` and `SchedulerRegistry.cut_server` / `release_unreachable`
share the same release path, keeping a waiter another machine can still serve and ending the rest with
`server_offline`.

**Proves it.**
- Design: `tests/test_design_queue_shape.py::test_a_slot_freed_on_any_machine_is_awarded_to_the_waiter_the_fleet_queue_prefers`,
  `test_a_machine_the_waiters_rule_excludes_is_never_awarded_its_slot`,
  `test_a_waiter_that_recorded_no_allowed_rule_stays_on_the_machine_it_parked`, and
  `test_a_fleet_award_frees_the_depth_of_the_parking_machine_and_returns_its_slot`.
- Witnesses: `tests/test_shared_backlog_shadow.py::test_the_fleet_award_makes_the_two_queues_agree_on_the_winners_row`
  and `test_an_idle_machine_now_serves_the_waiter_the_fleet_queue_prefers`; #606's hold-vs-counterfactual
  witnesses are `test_a_caller_parked_paying_a_hold_here_books_no_idle_fill` and
  `test_a_rival_that_took_a_held_turn_books_same_not_cross_server`.
- Live: `scripts/queue_guard.py` SPEC-Q1.

**Measured.** 24 h to 2026-12-07 23:43 UTC (pre-#606 build): **gap** — 343 of 990 evaluated awards
(34.7 %) read `idle_fill`, and 342 of those named a model already resident on the asked machine (#606).
An earlier 24 h read to 2026-11-25 showed 76 of 1,286 awards `idle_fill` (5.9 %), mean wait 84.2 s.
`GET /admin/api/v1/analytics/live` now exposes per-machine `startability`, so the next clean read can
separate avoidable idle-fill misses from routes no engine ever taught the router about (#470).

## SPEC-Q2 — never park a request another candidate could start now

**Rule.** [SPEC-Q2](routing-principles.md)

**Status:** implemented, design-proven (#522; #876's second read by `tests/test_start_now_spread.py`).

**Today.** The candidate walk puts startable candidates first, each group keeping its ranked order, with
a busy candidate as fallback; `queue_full` falls through instead of answering (#314). The same read is
taken again at the park point (#876): if a candidate ahead on the walk can begin the request now, the
walk steps past without queueing. The read is forward-only, uses the same `_startable_flags`, and never
lands on a machine that must load or swap. A caller already holding a place is not re-asked.

**Not yet ruled:** whether waiting one turn on a warm machine can beat paying a re-prefill elsewhere
(#475). Both sides are recorded, but dispatch does not use the comparison (#381's off-by-default
`warm_wait_enforce_enabled` is the only enforcement, on the swap cooldown only).

**Proves it.**
- Design: `tests/test_design_start_now.py::test_a_busy_first_choice_serves_on_the_next_box_that_can_begin_it`,
  `test_the_startable_boxes_are_walked_in_ranked_order_best_first`,
  `test_a_caller_waits_on_a_busy_machine_rather_than_being_dropped_with_it`,
  `test_a_box_that_would_have_to_load_the_model_cannot_begin_the_request`, and
  `test_a_machine_that_filled_after_the_order_was_built_is_stepped_past`.
- Witnesses: `tests/test_start_now_admission.py::test_startable_candidates_go_first_and_each_group_keeps_its_order`
  and `tests/test_shared_backlog_shadow.py::test_a_busy_engines_batch_order_is_counted_apart_from_its_gate`.
- Related evidence: `tests/test_queue_full_hop.py`, `tests/test_warm_wait_shadow.py`,
  `tests/test_queue_guard_hops.py`,
  `tests/test_design_queue_shape.py::test_a_caller_is_turned_away_only_when_the_fleet_bound_is_reached`,
  and `tests/test_start_now_admission.py::test_every_full_candidate_answers_queue_full_after_the_fleet_was_tried`.
- Live: `scripts/queue_guard.py` SPEC-Q2 (`check_start_or_wait` and `check_queue_full_hops`).

## SPEC-Q3 — a queue timeout is terminal

**Rule.** [SPEC-Q3](routing-principles.md)

**Status:** implemented, guarded as behaviour.

**Today.** `504 queue_timeout` ends the request; it is not retried onto another server. The waiter has
already contested every machine it was allowed on, so terminality is the right shape. Cancelled entries
are removed lazily from the shared queue, so the award skips them.

**Proves it.**
- Design: `tests/test_design_queue_shape.py::test_a_timed_out_waiter_is_not_awarded_by_a_slot_that_frees_afterwards`
  and `test_a_refused_waiter_stops_counting_against_the_line_it_left`.
- Witness: `tests/test_refusal_log.py::test_queue_timeout_refusal_row_and_queue_drains`.

## SPEC-Q4 — a message in flight is never cut off

**Rule.** [SPEC-Q4](routing-principles.md)

**Status:** implemented, guarded as behaviour.

**Today.** There is no engine-level cancellation to cut a turn with, so every yield happens at a
boundary: `proxy/router.py` awaits a residency hold before `acquire_slot`, and a residency window stops
defending a conversation without interrupting the running turn. `routing/residency.py`.

**Proves it.**
- Design: `tests/test_design_inflight.py::test_a_turn_longer_than_the_residency_window_runs_out_and_the_machine_yields_after_it`.
- Witnesses: `tests/test_residency_enforcement.py::test_an_owner_past_its_window_is_not_defended_while_it_generates`
  and `tests/test_residency_enforcement.py::test_the_hold_cap_is_the_starvation_floor`.

**Why it matters:** every slice rule in `SPEC-F` depends on this one; a wall-clock slice shorter than a
turn is not a slice.

## SPEC-Q5 — one ceiling bounds a request's whole wait

**Rule.** [SPEC-Q5](routing-principles.md)

**Status:** implemented.

**Today.** `routing/patience.py::RequestPatience` is one deadline taken at request entry
(`started_now(settings.request_timeout_s)`) and carried through every wait. The queue keeps its own
`queue_wait_timeout_s` as both a ceiling and the reason name; the earliest clock to expire names itself
(`ran_out`). It refuses an already-spent arrival before the fleet bound (so displacement cannot take a
standing waiter's place) and stays behind the per-key bound. It clamps only the wait for a response head
(`_head_within_patience`), never a body, so started answers finish whole. Both doors use it: once per
HTTP request and once per turn on the realtime socket (#877). It does not add `Retry-After`, bound a
stream after its head, or add a per-session clock.

**Proves it.**
- Design: `tests/test_design_queue_shape.py::test_one_ceiling_over_a_request_s_life_leaves_the_queue_its_own_answer`.
- Request-level: `tests/test_request_patience.py` (the request's own ceiling, null-server rows,
  machine-named `status 0` rows, refusal before the next candidate, no `Retry-After`) and
  `tests/test_realtime.py` (the same ceiling per realtime turn).

## SPEC-P1 — ownership lifts a request one tier and no further

**Rule.** [SPEC-P1](routing-principles.md)

**Status:** implemented.

**Today.** `ServerScheduler._ladder_order` (`routing/scheduler.py`) is the one award key:
`(band, owner, rank, arrival, seq)`. `priority.ladder_band` splits the upper two tiers from the bottom
one, so ownership orders inside a band and never across it. It replaced the absolute owner pass and the
rank-first tie-break; `fleet_wide_queue_enabled` is retired (a stored row is read, logged
`setting_retired`, and dropped). Ownership buys a rung in the queue but does not override a residency
hold; a 20 s borrower cap is the ruled protection instead (#570).

**Proves it.**
- Design: `tests/test_design_priority.py::test_ownership_lifts_a_request_one_tier_and_no_further`.
- Unit invariants: `tests/test_routing_units.py::test_scheduler_awards_by_the_ruled_ladder` and
  `test_ladder_cannot_reach_a_model_this_machine_cannot_start`.
- Witnesses for the residency boundary: `tests/test_residency_owner_blind.py::test_the_machines_own_account_is_held_by_another_accounts_warm_claim`
  and `test_the_account_that_holds_the_pair_is_not_held_and_a_stranger_is`.
- Live: `scripts/queue_guard.py` SPEC-P1 reads `owner_pass` against `backlog_alt_rank`; a gap is only an
  owner award naming a rival in a better band (#801).

**Measured.** To 2026-12-13, 120,178 rows: 25,229 evaluated awards, the owner rung decided 453; 450
lifted inside their own band and 3 named a rival in the upper band (instrument output, not proof of a
cross-rung lift).

## SPEC-P2 — the key's tier bounds the ladder; the asked priority orders within a tier

**Rule.** [SPEC-P2](routing-principles.md)

**Status:** implemented.

**Today.** `key_priority` clamps the tier; `x-priority` orders only inside the clamped tier (#402). When
the header and key disagree, the tier wins.

**Proves it.** `tests/test_design_priority.py::test_the_key_tier_and_the_priority_asked_for_decide_order_within_one_account`
— green control.

## SPEC-P3 — a keyless caller queues below every tier

**Rule.** [SPEC-P3](routing-principles.md)

**Status:** implemented, guarded as behaviour.

**Today.** An anonymous principal has no key tier and orders below every keyed caller. The same rule
removes its connection pins and conversation identity (#208) in `routing/priority.py`, `pins.py`, and
`conversation.py`.

**Proves it.**
- Design: `tests/test_design_priority.py::test_a_keyless_caller_waits_behind_every_rung_the_ladder_has`
  and `test_a_fleet_award_does_not_lift_a_keyless_caller_past_a_credentialed_one`.
- Witnesses: `tests/test_anonymous_access.py::test_the_door_gives_a_keyless_request_no_priority_of_its_own`,
  `tests/test_anonymous_access.py::test_no_key_can_be_minted_with_the_keyless_tier`, and
  `tests/test_anonymous_access.py::test_a_keyless_waiter_never_takes_the_owner_rung`.

## SPEC-M1 — model time-slices: run a model long enough for its load to pay

**Rule.** [SPEC-M1](routing-principles.md)

**Status:** implemented on the machine the ruling is about — the lease bounds the hold, the claim is now **written** for the waiters it protects, and both corpus proofs are green; the live-fleet half is still `nodata` (#470), and the fleet is not yet running a build with this in it.

**Today.** `routing/warmth.py` keeps a lease per `(machine, model)`: `model_lease_s` (**180**) starts
when a machine takes the model into its slot, and claims end at
`min(lease start + model_lease_s, last serve + model_lease_idle_release_s)` (idle release **60**). The
grace moves on each serve; the lease does not, and starts only on a fresh claim. `model_swap_cooldown_s`
(60) and `model_swap_cooldown_max_swaps` (12 per 300 s) remain the backstop. Serving a model on a
single-model machine also opens a `quiet` claim for parked rivals (#478); the starvation floor is sized to
the resident (whole lease while wanted, remaining grace when quiet).

**Proves it.**
- Design: `tests/test_design_thrash.py::test_a_model_slice_keeps_its_model_loaded_long_enough_to_be_worth_loading`
  (12 agent turns → 4 loads; control with lease 0 → 12 loads), plus
  `test_a_one_model_machine_gives_every_waiting_model_its_turn`,
  `test_the_waiting_an_agent_pays_does_not_depend_on_which_model_it_wants`,
  `test_a_wanted_model_is_not_handed_over_inside_its_lease`, and
  `test_a_model_nobody_is_asking_for_is_yielded_before_its_lease_ends`.
- Live: `scripts/queue_guard.py` SPEC-M1.

**Measured.** `nodata` (24 h to 2026-11-26): only `box-e` runs single-model mode but served 4 turns,
under the guard's floor; other busy machines have `single_model_mode` off (#470).

## SPEC-M2 — a load is paid because a waiter is standing there

**Rule.** [SPEC-M2](routing-principles.md)

**Status:** implemented, design-proven (#516).

**Today.** `routing/prewarm.py` warms idle machines only, off by default (`prewarm_enabled`, requiring
`warm_guard_enabled`). It targets the most-used pair over `max(60 s, prewarm_window_s)`, prices it from
that pair's own `median_warm_gate_ms` (`None` is unpriced and refused), and caps at
`prewarm_max_warm_ms`. A machine is idle only with no in-flight request, nothing queued, no probe, and not
closed; a model with any live fleet waiter is warmed nowhere. One act per model per pass, at most three
machines per pass.

**Proves it.**
- Design: `tests/test_design_prewarm.py::test_an_idle_machine_pays_the_load_the_next_caller_otherwise_pays`,
  `test_a_machine_answering_someone_elses_turn_is_not_asked_to_load_anything`,
  `test_a_model_somebody_is_waiting_for_is_not_warmed_on_an_idle_machine`, and
  `test_a_pair_the_router_has_never_loaded_is_not_a_warm_target`.
- Witnesses: `tests/test_prewarm.py::test_the_switch_is_off_in_the_shipped_default` and
  `tests/test_prewarm.py::test_a_machine_with_a_request_in_flight_is_not_idle`.

## SPEC-M3 — an unworthy swap is declined before the slot, and never starves a waiter

**Rule.** [SPEC-M3](routing-principles.md)

**Status:** implemented — the rule binds at both doors; one axis of it reaches the walk only, named below.

**Today.** `routing/warmth.py` declines swaps in the candidate walk: the ping-pong hold releases to a
waiter after its wait, the rate cap releases when the machine served nothing for a window, and
`pin_table.holds` stops a pinned resident counting as unused (#344). Since #499 the **award** also
consults the live hold (`ServerScheduler.guard_holds`), so a slot freed on a machine declines a waiter
that machine's guard holds off; the waiter is **queued, not refused** (#165) and wakes at the hold's
deadline. Placement is deliberate: the read is on the take/dispatch side, not in `_may_award`, so a held
waiter keeps its #352 place and is not displaceable (#499 comment 27414). Only the ping-pong hold binds
the award; the rate cap has no per-pair claim.

**Proves it.**
- Witnesses: `tests/test_warm_guard.py::test_the_swap_rate_cap_gives_way_to_a_machine_nobody_is_waiting_for`,
  `tests/test_eviction_shadow.py::test_a_resident_still_in_flight_is_not_unused`,
  `tests/test_swap_guard_award.py::test_the_fleet_award_asks_the_granting_machines_guard`,
  `tests/test_swap_guard_award.py::test_a_waiter_that_has_waited_the_hold_out_is_awarded_anyway`, and
  `tests/test_warm_guard.py::test_a_queued_request_for_a_just_evicted_model_waits_the_hold_and_is_still_served`.
- Live: `scripts/queue_guard.py` SPEC-C1 and SPEC-H1 read the holds these guards produce.

## SPEC-M4 — a model's lease beats the ping-pong

**Rule.** [SPEC-M4](routing-principles.md)

**Status:** implemented — the record is built, and the lease now **prevents** the rotation it was written to record: on the corpus rig a model is never re-loaded inside its own lease. The live half is `nodata` (#470).

**Today.** `routing/lease.py` records a machine asked straight back to what its last swap dropped as
`rotation`, with `shadow_lease_age_ms`; `lease_verdict` reads the same lease clock as
`swap_guard_holds`. `model_swap_cooldown_s` (60) guards the return leg; the lease keeps the resident
model forward. The hand-over price includes swap time plus discarded prefix; authored defaults ship now
rather than waiting for #413's benchmark (#414 asks whether a measured price may override them).

**Proves it.**
- Witnesses: `tests/test_lease_shadow.py::test_being_asked_back_to_what_the_last_swap_dropped_is_rotation`
  and `tests/test_lease_shadow.py::test_rotation_outranks_the_guards_own_reason`.
- Design: `tests/test_design_thrash.py::test_a_model_is_not_dropped_and_brought_back_inside_its_lease`
  (20 `m1` then 20 `m2` turns, one load each, no cycle; before #478: 38 cycles).
- Live: `scripts/queue_guard.py` SPEC-M1 also counts `reloads_inside_lease` and `fastest_cycle_s`.

**Measured.** Live `nodata` (same fleet shape as SPEC-M1); simulated closed.

## SPEC-C1 — prefill thrash, and chains that outlive the machine that built them

**Rule.** [SPEC-C1](routing-principles.md)

**Status:** partial — the reading half #355's ruling asks for is built and records nothing but a shape (2026-11-27), as is #476's identity half (#514, 2026-11-29), and the **forced** half of the move is now built (2026-11-29, maintainer-approved on #355); the priced half — moving a chain off a holder that is up but busy — is not, and stays gated on #414's measured hand-over price. The reading half's **trigger** was widened on 2026-12-13 (#633, option A) to cover conversations the router identifies from the request body's own prefix hash, because armed on a declared parent alone it recorded nothing on this deployment; the ruling also rules these shadows **temporary** — each one earns its place by producing the measurement that retires it.

**Today.** `previous_response_id` routes to the server that produced the response and is a hard route
while that server can serve the turn. When `chain_rehome_enabled` is on and the request carries its own
history, a holder that **cannot serve at all** (`offline`, `owner_parked`, `availability`) releases the
route: the body is replayed on another candidate and the chain is re-recorded there
(`proxy/router.py::_chain_rehome_forced`). A body with nothing to replay keeps the 503. A merely busy
holder keeps the queue; moving off it needs a measured price.

**Reading half.** `routing/chain_shadow.py` records the body shape
(`turn-only` / `messages` / `messages+items` / `referenced`) and what rebuilding it elsewhere would cost.
`chain_shadow_enabled` defaults on. Two triggers write it: a declared `previous_response_id`, and any
conversation turn the router identifies (#633); `conv_parent_verdict` separates the two populations.
No conversation content is stored.

**Three records, one primitive (#476).** The chain, pin, and residency hold remain separate claims; they
share `routing/claims.py` (`tightest` bounds, `DeadlineClock`, `prefix_cost_ms`) and no `strength` field.
A supplied parent is evidence for identity (`confirmed` / `resolved` / `diverged` / `unseen`, #514), not
proof.

**Proves it.**
- Design: `tests/test_design_thrash.py::test_a_chain_returns_to_the_machine_that_holds_its_prefix`,
  `test_a_chain_that_carries_its_history_moves_when_its_prefix_holder_is_gone`, and
  `test_a_chain_that_carries_only_its_new_turn_waits_for_the_machine_that_holds_it`.
- Reading/identity: `tests/test_design_parent_evidence.py::test_a_turn_carrying_only_its_new_turn_is_resolved_by_its_parent`,
  `tests/test_chain_shadow.py::test_a_chat_history_is_replayable_and_priced_on_canonical_bytes`,
  `test_a_tool_thread_in_the_history_is_the_replay_that_keeps_its_trace`,
  `test_a_messages_body_never_points_at_state_the_router_cannot_see`,
  `test_the_shadow_reads_the_field_the_identity_was_computed_from`,
  `test_a_prefix_hash_conversation_is_read_by_the_shadow_too`,
  `test_the_widened_trigger_asks_the_alternate_question_when_its_holder_cannot_start`,
  `test_a_firm_inference_is_not_outvoted_by_a_named_parent`,
  `test_a_resolved_identity_is_never_what_the_residency_machinery_holds`,
  `tests/test_routing_claims.py`, and `tests/test_queue_guard_pin_flip.py`.
- Live: `scripts/queue_guard.py` SPEC-C1 (holds vs saved, chains re-homed, chain refusals, pin-flip
  census #673).

**Measured.** **info** — 101 holds, median 63.8 s, 4,527 s of re-prefill avoided on 516 conversations; 0
`sticky_target_unavailable`; 646 turns returned after a minute, 1 paid a cold load; pins held 4,277 turns
against 69 moves. Shadow read initially recorded all four `chain_*` columns NULL on 14,142 rows, which
led to widening the trigger (#633); re-read needed on a build carrying it.

## Model residency rules

A residency hold claims a **(machine, model) pair** for the conversation warm on it. A **model lease**
(`SPEC-M1`, `SPEC-M4`) claims the machine for the model and defends no conversation's prefix.

The residency rule is a paraphrase in `routing-principles.md`; the fairness rulings below have a
verbatim record (#472), this half does not. The open question is what "a reasonable time" means and in
which order the bounds are fixed.

### SPEC-H1 — a hold should end when the machine stops changing hands

**Rule.** [SPEC-H1](routing-principles.md)

**Status:** implemented, and read live — `router.example`'s deployed build (`dev-4c04327`, since 2026-12-09) carries #446's version of it. **#664 (2026-12-11) reverses the contention half**: *"no, regardless of waiters, a residency should end when 60 seconds AND 3 replies have been met, or if grace period for follow up messages has been exceeded."*

**Today.** A claim ends when `conv_residency_window_s` **and** `conv_residency_min_replies` are both
spent, or when `conv_residency_grace_s` closes — the same whether or not others are parked (#664). The
queue is observational (`residency_pair_waiters`), not a reason to end a hold. `residency_wait_bound`
records which bound fired (`turn` / `window` / `grace` / `borrower-cap` / `hold-cap`).
`conv_residency_borrower_cap_s` (20 s) caps how long another account's claim may hold the machine's own
owner out; `conv_residency_owner_grace_s` (30 s) extends a finished owner claim's grace against another
account (#632, #714). #624 lets an owner's own arrival at a spent boundary release a contested pair
(`claim-expired`); #896 lets a box serve an arrival from a spare slot (`spare-slot`), so a one-slot box
keeps the old behaviour while multi-slot boxes serve another conversation per slot.

**Proves it.**
- Live: `scripts/queue_guard.py` SPEC-H1 (hold distribution, endings, #624's three expiry figures).
- Design: `tests/test_design_claim_expiry.py`,
  `tests/test_design_residency_slots.py::test_the_spare_slots_of_a_box_are_used_while_a_pair_is_defended`,
  and `tests/test_design_thrash_interleaving.py::test_four_mixed_agents_re_prefill_once_a_period`.
- Witnesses: `tests/test_residency_enforcement.py::test_a_finished_run_does_not_re_take_a_pair_somebody_is_waiting_for`,
  `tests/test_residency_enforcement.py::test_a_waiting_conversation_does_not_end_the_run_it_stands_behind`,
  `test_a_run_past_its_window_yields_with_or_without_a_queue_and_is_named_by_the_clock`,
  `test_a_claim_expires_only_when_somebody_is_actually_waiting`,
  `test_the_box_owner_behind_a_borrower_is_bounded_by_the_ruled_total`, and
  `test_the_machines_owner_keeps_a_finished_claim_past_the_guest_grace`.
- Further witnesses: `tests/test_residency_enforcement.py::test_a_claim_expires_only_when_the_run_is_over`,
  `tests/test_residency_enforcement.py::test_a_floor_held_run_bounds_its_waiter_by_a_measured_turn_or_names_its_ceiling`,
  `tests/test_residency_enforcement.py::test_a_hold_cut_by_the_borrower_deadline_says_so`,
  `tests/test_residency_enforcement.py::test_contention_does_not_shorten_a_run_the_floor_says_keeps_the_pair`,
  `tests/test_residency_enforcement.py::test_the_caller_relation_survives_an_unattributable_holder`,
  `tests/test_residency_enforcement.py::test_the_count_on_an_answer_is_the_count_it_was_given_and_nothing_before_it`,
  `test_every_other_pair_of_accounts_keeps_today_s_bounds`,
  `test_the_borrower_cap_switched_off_restores_every_answer`,
  `test_the_borrower_cap_reaches_the_window_bound_of_an_uncontested_run`,
  `test_the_owner_s_grace_does_not_reach_the_owner_s_own_other_conversation`,
  `test_a_guest_s_finished_claim_is_not_lengthened_for_its_machines_owner`,
  `test_a_claim_the_router_cannot_attribute_keeps_the_guest_grace`,
  `test_the_owner_s_gap_still_pays_at_the_hold_cap`,
  `test_an_owner_gap_of_zero_or_less_leaves_one_gap_for_everybody`,
  `tests/test_residency_owner_blind.py::test_the_ruled_cap_ends_the_owner_s_wait_and_the_row_names_it`,
  `tests/test_residency_window_not_the_queue_row.py`, and
  `tests/test_warm_gate_ledger.py::test_the_requests_listing_keeps_which_bound_ran_apart_from_who_was_waiting`.
- Slot witnesses: `test_a_one_slot_box_still_defends_the_pair_against_a_stranger`,
  `test_a_second_pair_waits_for_the_pair_although_a_slot_is_spare`,
  `test_a_residents_own_next_turn_takes_the_second_slot`, and
  `test_waiters_held_for_a_pair_are_taken_by_both_slots_when_it_releases`;
  `tests/test_design_thrash_interleaving.py::test_residency_rations_delays_a_box_without_it_would_pay`.

**Measured.** 5 h on `dev-cf06e32` (2026-12-11): **info** — 604 holds, median 59.8 s, 0 at the 300 s
cap; endings grace 9 / window 28 / award-elsewhere 327; longest 284.7 s. Earlier 24 h to 2026-12-09:
2,419 holds, median 10.4 s, 0 at the cap, bounds populated on every row.

### SPEC-H2 — the reason a hold was declined must describe the arrival

**Rule.** [SPEC-H2](routing-principles.md)

**Status:** implemented for the record (#465, 2026-11-27); what the floor is *applied to* is still open.

**Today.** `residency_declined_by` names the rule that refused the hold and whose conversation it
measured. The floor compares `conv_residency_floor_chars` with the **holder's** chain, spelled
`resident-below-floor`; the old spelling remains readable for old rows (#465). Whether defence should
follow the holder or the arrival is the open policy question.

**Proves it.**
- `tests/test_residency_enforcement.py::test_the_floor_verdict_measures_the_pair_never_the_caller`.
- Live: `scripts/queue_guard.py` SPEC-H2 separates old and current spellings.

### SPEC-H3 — the price gate must be priced in engine work, not caller patience

**Rule.** [SPEC-H3](routing-principles.md)

**Status:** contradicted.

**Today.** Both sides of the gate are milliseconds, so it compares wait to wait instead of measuring
engine work. `conv_residency_enforce_ratio` defaults to 0 and compares the caller's wait against
`chain_chars / 1000 × conv_prefill_ms_per_kchar` (250 ms per 1k chars shipped, against measured ~8 ms
on `box-a` and ~40 ms on `box-b`). #610 ruled the currency should be engine work; re-basing the acting
gate and the card verdicts is still open. #466's mechanism half shipped (one `_price_gate` handles both
classes, names `price` / `price-in-flight`), and #438 is the calibration companion.

**Proves it.**
- Live: `scripts/queue_guard.py` SPEC-H3 reports both the patience verdict and #610's `work` block
  (uncached prefill tokens, output tokens, tokens processed per produced token, per-box continuity).

**Measured.** **gap** — 101 holds cost 12,584 s wait for 4,527 s credited re-prefill, 0 `price`
declines, ratio 0.0. Engine-work read on `box-a`: residency on 102 turns / 2,531 output tok/min at
18.6 tokens processed per token produced; off 35 turns / 1,702 tok/min at 30.3.

### SPEC-H4 — the machine that serves is the machine that is asked

**Rule.** [SPEC-H4](routing-principles.md)

**Status:** implemented (#531, 2026-12-01; its record half built by #532 the same day; the acting residual — the moved caller finishing the hold of the box it left — closed by #572 on 2026-12-05). Was contradicted by #497's fleet award: the acting gate was asked of the candidate the walk stepped up to, and a slot granted by another machine never re-asked it.

**Today.** `_residency_hold_for(asked, …)` takes the machine as an argument; the acting path asks the
parking candidate and, after a fleet-award re-home, the granting machine. If the granting machine owes a
hold, the slot is released, the caller re-parks there with the same `arrival_at`, and one re-ask is
allowed (`rehome_asks`). Each ask has its own columns and machine ids
(`residency_asked_server_id`, `residency_reask_server_id`, `residency_wait_ms`,
`residency_reask_wait_ms`, #532). #572 releases a pre-queue hold immediately when another box grants a
slot (`award-elsewhere`).

**Proves it.**
- Witness: `tests/test_residency_profile_rehome.py::test_a_profile_turn_the_queue_moves_onto_the_residency_box_is_asked_there`,
  plus `test_a_hold_paid_at_the_parking_box_is_recorded_against_that_box` and
  `tests/test_residency_asked_census.py`.
- Live: `scripts/queue_guard.py` SPEC-H4 (never-asked rows; `never_asked` is the only gap bucket).
- Witnesses for the residual: `tests/test_residency_award_then_lost.py::test_a_hold_won_at_the_residency_box_and_then_lost_names_the_box_that_asked_it`
  and `test_the_second_hop_with_no_reask_left_serves_the_residency_box_unasked_and_says_so`.

**Measured.** 24 h to 2026-12-05: 1,992 residency-machine rows, 1 genuine never-asked breach; 63 of 136
holds were on a machine that did not serve (49 % of hold time). On 5 h to 2026-12-11: 1,918 rows, 604
paid a hold, 1,314 owed nothing, 507 carried the second ask.

### SPEC-H5 — a residency claim steers the candidate order, and asks for nothing

**Rule.** [SPEC-H5](routing-principles.md)

**Status:** implemented, witness-guarded (#535, ruled 2026-12-20, comment 27380, which also characterised it: *"it's not a sign of priority, nor is it a sign that it can't go anywhere else, it's just one steering signal"*; the queue-only range is #922, ruled option B 2026-12-23, comment 29350).

**Today.** `proxy/router.py::_aim_resident_claim` runs on the order built by SPEC-Q2. It finds the first
startable candidate whose `(machine, model)` pair this conversation holds and moves it to the front (or
beside a live pin). Nothing is dropped and nothing is waited for while any candidate can start. When no
candidate can start, #922 ranks the home machine first in the queue-only group. It reads
`conv_residency_enabled`, not shadow tables, and has no separate knob.

**Proves it.** Witness: `tests/test_claim_aim.py::test_a_live_claim_moves_its_machine_to_the_front_of_the_candidates_that_can_start`,
`test_a_machine_that_cannot_begin_this_request_is_never_aimed_at`,
`test_the_pin_keeps_first_and_the_claim_ranks_beside_it`, and
`test_when_nothing_can_begin_the_wait_is_ranked_at_home`;
`test_a_conversation_is_aimed_at_the_machine_holding_its_prefix`,
`test_a_claim_does_not_wait_for_a_busy_warm_machine`,
`test_a_live_pin_outranks_a_claim_on_another_machine`,
`test_a_queue_only_home_that_cannot_answer_this_route_is_not_ranked_first`, and
`test_a_pinned_machine_standing_at_the_front_is_not_jumped_in_a_queued_fleet`.

## Fairness over one warm machine

Four rulings from 2026-11-25 ([#472](https://github.com/boristsr/buncha.ai/issues/472)); the mechanism
is the residency hold.

### SPEC-F1 — a warm machine shares itself in slices, one conversation at a time

**Rule.** [SPEC-F1](routing-principles.md)

**Status:** partial — the bound is built (#480) on the enforcement path only; the fleet that was measured had nothing bounding it. **#664 (2026-12-11) ruled what the bound is**, retiring #480's reply cap and rewriting "whichever comes first" as an AND.

**Today.** A run ends when `conv_residency_window_s` (60) **and** `conv_residency_min_replies` (3) are
both spent (#664 retired the reply cap and made it an AND). Past the clock the pair stops being defended
for that owner; a fast conversation keeps its whole window. The queue's own key still produces
rotation. Both `conv_residency_enabled` and the server's `residency_enabled` must be on.

**Proves it.**
- Design: `tests/test_design_fairness.py::test_a_conversation_keeps_its_window_and_gives_up_the_machine_at_its_clock`
  and `test_conversations_with_equal_demand_are_served_one_at_a_time`.
- Witnesses: `tests/test_residency_enforcement.py::test_a_fast_run_keeps_its_window_and_no_turn_count_cuts_it_short`,
  `test_the_maintainer_s_example_holds_a_run_its_clock_ran_out_on_until_it_has_its_turns`, and
  `test_the_reply_floor_keeps_a_short_run_open_and_bounds_the_waiter_by_the_grace`;
  `test_a_floor_held_run_bounds_its_waiter_by_a_measured_turn_or_names_its_ceiling`,
  `test_a_new_owner_starts_its_own_slice_rather_than_inheriting_the_last_one_s`,
  `test_floor_zero_leaves_the_clock_alone_to_end_a_run`, and
  `test_the_slice_counts_turns_that_reached_the_engine_not_only_answers`.
- Live: `scripts/queue_guard.py` SPEC-F1 (run-length histogram and monopoly read #473/#749).

**Measured.** 5 h to 2026-12-11: **info** — 18 pairs with 2+ conversations, 0 runs past boundary while
another waited; 34 overruns with nobody asking; 132 runs held open by the reply floor. 7 d read: 1 of 33
pairs a contended overrun (`box-b`), with `residency_off_machines_in_window` naming 8 ungoverned boxes.

### SPEC-F2 — priority outranks the machine's turn order

**Rule.** [SPEC-F2](routing-principles.md)

**Status:** implemented (#473 item 1, 2026-11-27). Was contradicted by the residency path.

**Today.** A caller owing a residency hold parks in the fleet's queue first at its own arrival time and
pays while standing (`ResidencyStand`). `ServerScheduler._stand_head` keeps the next slot from
lower-ranked traffic while the best candidate is mid-hold. Three bounds keep it a rank service: capability
gates first, a free outranking waiter takes the turn, and the hold is worth at most one served turn
(EWMA). A freed slot elsewhere still awards the waiter (#497). The wait is recorded in the residency
column, not `queue_wait_ms`.

**Proves it.**
- Design: `tests/test_design_fairness.py::test_a_higher_priority_request_beats_the_machine_even_while_a_hold_is_in_play`
  and `test_rank_orders_the_queue_when_no_hold_is_in_play`.
- More design: `tests/test_design_residency_award_release.py::test_a_reheld_caller_re_enters_the_line_at_the_arrival_it_asked_at`
  and `tests/test_design_residency_slots.py::test_waiters_held_for_a_pair_are_taken_by_both_slots_when_it_releases`.
- Live: `scripts/queue_guard.py` SPEC-F2 (displacement rows; per-tier waits with `MIN_QUEUED_PER_TIER`).

**Measured.** Simulated: High arrival behind medium backlog = second of seven with residency on and
off (was fifth of seven before #473). Live 7 d to 2026-12-09: displacement read recorded nothing
(mechanism idle); proxy medians High 8,206 ms / Medium 7,010 ms / Low 10,166 ms, reported `info` because
owner Medium outranks stranger High (#386).

### SPEC-F3 — the slice boundary beats the connection pin, and the re-prefill it costs is intended

**Rule.** [SPEC-F3](routing-principles.md)

**Status:** partial — the boundary is built (#480), and what it costs is still not priced, so it can be shipped and not tuned.

**Today.** A slice ends when `conv_residency_window_s` **and** `conv_residency_min_replies` are spent
(#664); it consults no pin table, so a pinned client cannot extend another conversation's run. What
cutting a run costs is still unpriced (`conv_residency_enforce_ratio` live 0.0); it can be shipped but
not tuned.

**Proves it.**
- Design: `tests/test_design_fairness.py::test_a_conversation_keeps_its_window_and_gives_up_the_machine_at_its_clock`.
- Live: `scripts/queue_guard.py` SPEC-F3 pre-flight read of reply durations vs the configured floor.

**Measured.** 24 h to 2026-11-26: **info** — clock can bind on 4 of 11 pairs; floor alone binds on 1
(earliest cut 336 s = 5.6× the 60 s window); 6 pairs never reached 3 replies. 350 of 4,299 replies
exceeded 60 s alone; router credited 2,607,191 ms of prefix value across 36 rows and priced no cuts.

### SPEC-F4 — a newcomer gets no carve-out: under load it is refused

**Rule.** [SPEC-F4](routing-principles.md)

**Status:** partial — the direction is built (#513); the cap half stays a later decision.

**Today.** At `queue_global_depth`, an arrival with a strictly better ladder key displaces the
lowest-ranked waiter in its line, returning that waiter to the tail unchanged except `enqueue_time`
and `seq`. Nothing in flight is touched; a held waiter and a same-rung waiter are not victims; the
per-key bound is never displaced. `queue_displacements`, `queue_times_displaced`, and
`queue_pushed_by_rank` count both directions. A newcomer gets no admission carve-out; under overload
refusals at `queue_wait_ms = 0` come from #342's per-key bound, not patience eviction.

**Proves it.**
- Design: `tests/test_design_displacement.py::test_an_arrival_that_outranks_the_weakest_waiter_is_admitted_and_the_weakest_keeps_waiting`,
  `tests/test_design_displacement.py::test_a_rank_number_alone_never_buys_a_place`,
  `tests/test_design_displacement.py::test_a_waiter_paying_a_hold_on_this_machine_is_not_a_victim`, and
  `tests/test_design_displacement.py::test_a_waiter_pushed_repeatedly_ends_in_a_visible_timeout_carrying_its_counts`.
- Open cap test: `tests/test_design_fairness.py::test_a_newcomer_is_not_admitted_while_the_contenders_that_asked_first_are_refused`
  (xfail, SPEC-F4).
- Live: `scripts/queue_guard.py` SPEC-F4.

**Measured.** Scheduler-measured; guard `nodata` on an uncontended fleet. Newcomer simulation (#505):
1-slot box, 28 turns, patience 1 s — `queue_full: 20`, `queue_timeout: 3`, all `queue_full` at 0 ms;
newcomer waited 951 ms and overtook 0 of 16 (576 ms under shipped bounds, still 0 overtakes).

## SPEC-R1 — refuse only at the fleet bound

**Rule.** [SPEC-R1](routing-principles.md)

**Status:** implemented, guarded as behaviour.

**Today.** Two admission bounds only: `queue_global_depth = 256` (fleet waiting room) and
`queue_per_key_depth = 8` (#342, checked first). Displacement (#513) lets a better-ranked arrival take a
place, so `global_queued()` may exceed the bound by displaced waiters. `queue_wait_timeout_s = 600`
stays the patience bound. The per-machine `queue_per_server_factor × max_concurrent` cap is retired
(#393); a stored row is logged `setting_retired`. `Retry-After` is omitted on per-key refusals (#642)
and narrowed to measured candidates on all-candidates refusals (#548).

**Proves it.**
- Design: `tests/test_design_queue_shape.py::test_a_caller_is_turned_away_only_when_the_fleet_bound_is_reached`
  and `tests/test_design_residency_award_release.py::test_a_residency_reentry_is_still_an_admission_and_the_depth_bound_answers_it`.
- Unit: `tests/test_routing_units.py::test_the_retired_per_machine_waiting_cap_is_gone`.
- Live: `scripts/queue_guard.py` SPEC-R1 (refusals by `error_class`, `admission_note`), with the
  per-model monitoring read pinned by `tests/test_queue_guard_model_exposure.py`.

**Measured.** Per-model bound considered and declined (#648 option A): 30 d / 348,928 rows had 25 depth
refusals (0 at fleet bound, 22 at one key's share, 3 unrecorded); no new bound. #548's mixed-fleet test:
`tests/test_queue_full_hint.py::test_an_unmeasured_candidate_does_not_answer_for_a_fleet_that_has_one`.

## SPEC-R2 — a cold load is waited out, and a doomed load is paid once

**Rule.** [SPEC-R2](routing-principles.md)

**Status:** implemented, guarded as behaviour.

**Today.** `routing/warmth.py` waits out an engine-reported load for `warm_wait_timeout_s = 120`,
answering `503 model_warming` with `Retry-After`. A timed-out load records a load failure; the refusal
is `model_load_failed`, and `warmth.load_failed` remembers the `(server, model)` pair for
`warm_cooldown_s` so later waiters do not pay the same doomed load. The memory ends on evidence.

**Proves it.**
- Design: `tests/test_design_load_failure.py::test_a_doomed_load_is_paid_once_by_the_line_behind_it`
  and `test_the_memory_is_the_pair_not_the_machine`.
- Witnesses: `tests/test_warm_guard.py::test_a_failed_load_is_remembered_so_no_waiter_pays_the_wait_twice`
  and `tests/test_admission_note.py::test_a_load_the_engine_failed_is_named_on_the_refusal_that_never_asks_again`.

## SPEC-R3 — a caller who hangs up stops the router's work

**Rule.** [SPEC-R3](routing-principles.md)

**Status:** implemented, design-proven (#517).

**Today.** `proxy/router.py` cancels a queued waiter on socket close and, since #322, cancels a
dispatched attempt: the slot returns, the caller is named, and `499 client_cancelled` is recorded with
no failover and no health penalty. The engine's own work after release is the engine's business.

**Proves it.**
- Design: `tests/test_design_departure.py::test_a_vanished_caller_ends_the_walk_and_its_row_names_the_machine_it_held`,
  `test_an_abandoned_turn_is_never_asked_of_the_machine_that_was_idle`,
  `test_a_flaky_caller_cannot_damage_the_standing_a_machine_earned`, and
  `test_the_slot_a_vanished_turn_held_is_the_next_callers`.
- Witnesses: `tests/test_client_cancel.py::test_client_socket_close_cancels_queued_waiter` and
  `tests/test_client_cancel.py::test_abandoned_dispatch_returns_its_slot_and_names_the_caller`.

## SPEC-R4 — a refusal never exposes another tenant's machine

**Rule.** [SPEC-R4](routing-principles.md)

**Status:** implemented, design-proven (#520).

**Today.** Refusal bodies are translated message ids (#353) and name no shared server's load state;
machine details go to the log. A note names a machine only when it is the one this caller should wait
on (#341). The last rung's transport failures keep `host:port` private (#289).

**Proves it.**
- Design: `tests/test_design_refusal_opacity.py` — six two-tenant proofs comparing caller body and
  ledger row across shared, private, and parked boxes.
- Witnesses: `tests/test_admission_note.py::test_a_queue_full_refusal_blames_no_server_and_carries_no_prompt`,
  `tests/test_admission_note.py::test_a_capacity_refusal_names_the_offline_machine_the_caller_is_not_told_about`, and
  `tests/test_admission_note.py::test_a_switched_off_machine_names_the_switch_in_the_note`.

## SPEC-S1 — what a machine is good at should survive a restart

**Rule.** [SPEC-S1](routing-principles.md)

**Status:** implemented.

**Today.** `routing/metrics.py` keeps scores in memory, snapshots `ServerMetrics` on the health cadence,
and reloads them at boot (`load_scores_from_db` in `main.py`'s lifespan): the newest row per live server
seeds the three EWMAs and the 1 h error window, dropping snapshots older than 24 h. A final snapshot is
written on shutdown (#396). The error window stores counts (`ok_1h`/`bad_1h`, NULL when unmeasured) and
re-lays them across wall-clock time so the restored hour ages correctly (#491). Models loaded and
residency pins still come back cold.

**Proves it.**
- Design: `tests/test_design_state.py::test_the_router_still_avoids_the_slow_box_after_a_restart`,
  `test_a_box_measured_slower_is_not_the_one_the_next_request_is_sent_to`, and
  `test_the_router_still_avoids_the_box_that_was_failing_after_a_restart`.
- Mechanics: `tests/test_error_window_persistence.py`.
- Live: `scripts/queue_guard.py` SPEC-S1 (waits after boot boundaries).

**Measured.** Pre-fix read: 3 boots, +2,544 ms mean wait after boot against the hour before. #490/#491
close latency and error-window restoration; re-measuring needs a deploy. Open: #413 benchmarks.

## What a machine may be believed to be

`SPEC-E*` entries decide what the router may conclude about a machine; they have no queue behaviour to
slice. They are heavily behaviour-tested and least tested as design.

### SPEC-E1 — warm beats score

**Rule.** [SPEC-E1](routing-principles.md)

**Status:** implemented, design-proven (#515).

**Today.** `routing/scoring.py` ranks a warm candidate above an eligible cold one regardless of EWMA
score: `_WARM_TIER` is the primary sort key, score orders only within a tier. Capability outranks warmth,
and a proven-absent route outranks both (`SPEC-E3`).

**Proves it.**
- Design: `tests/test_design_warmth.py::test_a_warm_box_keeps_the_traffic_when_the_cold_box_is_measured_faster`
  and `tests/test_design_warmth.py::test_the_warm_preference_ends_when_the_model_is_no_longer_resident`.
- Witnesses: `tests/test_routing_units.py::test_scoring_warm_beats_cold_even_if_cold_is_faster` and
  `tests/test_capability_routing.py::test_the_capability_tier_outranks_the_warm_preference`.

### SPEC-E2 — absence of evidence is not evidence of absence

**Rule.** [SPEC-E2](routing-principles.md)

**Status:** implemented, design-proven (#518).

**Today.** A capability answering `false` excludes; no answer keeps the candidate and ranks it last
(`routing.md` §4). `unmeasured` never folds into `unsupported` (#64, #239). `proxy/eligibility.py` and
`proxy/route_matrix.py` thread the capability penalty through `rank_candidates` and `order_pool` (#519).

**Proves it.**
- Design: `tests/test_design_capability_silence.py` — six proofs on booted engines whose capability
  answers come from their own `/v1/models`.
- Witnesses: `tests/test_route_matrix.py::test_a_door_that_was_not_probed_leaves_its_routes_unmeasured`
  and `tests/test_thrash_analytics.py::test_a_server_neither_path_can_read_is_unmeasured`.

### SPEC-E3 — an answer's source decides its authority

**Rule.** [SPEC-E3](routing-principles.md)

**Status:** implemented, guarded as behaviour.

**Today.** `proxy/route_matrix.py` and `proxy/eligibility.py`: `origin-answer` and `known-by-version`
may exclude and skip a load; `native-read` may rank but never exclude; declared word outranks probe, a
live answer outranks a stored verdict, and proven-absent removes the machine from candidacy (#305, #317,
#327, #330).

**Proves it.**
- Design: `tests/test_design_route_authority.py::test_a_route_its_own_engine_proved_absent_takes_that_machine_out_of_the_running_for_that_route`.
- Witnesses: `tests/test_route_knowledge.py::test_a_version_is_matched_only_where_the_table_was_measured_at_that_version`
  and `tests/test_route_gap_memory.py::test_answering_the_route_otherwise_is_positive_knowledge`.

### SPEC-E4 — resident is what three current facts agree on

**Rule.** [SPEC-E4](routing-principles.md)

**Status:** implemented, guarded as behaviour.

**Today.** `routing/startability.py` combines this process's warm flags, the engine's load-state answer,
models in flight, and (for oMLX/LM Studio) the last-served model (#375). `unknown` is never `loadable`;
an engine calling a model absent does not lift a router hold (#366, #397). `routing/warmth.py` prefers
the engine's native publish (Tier 1) and falls back to a 1-token probe (Tier 2).

**Proves it.**
- Design: `tests/test_design_residency_facts.py::test_an_engines_own_loaded_answer_admits_while_silence_has_to_be_proven_again`.
- Witnesses: `tests/test_startability.py::test_no_fact_is_unknown_and_never_loadable`,
  `tests/test_startability.py::test_the_projection_expires_when_the_warm_proof_does`, and
  `tests/test_startability.py::test_a_model_in_flight_here_is_resident_whatever_the_mirror_says`.

### SPEC-E5 — inference about a one-model machine only ever turns the flag on

**Rule.** [SPEC-E5](routing-principles.md)

**Status:** implemented, design-proven (#521).

**Today.** `proxy/single_model.py`: discovery may set `single_model_mode` true, never false; any surface
where a human names the value stamps `single_model_human_set_at`, after which inference refuses to run.

**Proves it.**
- Design: `tests/test_design_one_model_inference.py` — five proofs on a booted one-box fleet.
- Witness: `tests/test_single_model_inference.py::test_a_human_stamped_flag_is_never_touched_by_the_first_fingerprint`
  and `tests/test_single_model_inference.py::test_lmstudio_that_cannot_answer_is_a_stated_absence`.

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
