# Routing, queueing and prioritisation — the current state

What routing, queueing and prioritisation do **today**, in request order, as implemented by the
shipped tree. This file is current state only.

- **#309** is the **decision history**: why a rule exists,
  what it cost, and which measurement moved it. Read it for history; read this file for behaviour.
- Changing routing without reading §11 first can silently undo a recorded decision. Reversals need
  the maintainer (`AGENTS.md`, #295) and a #309 log entry.
- Other documents own adjacent surfaces and are not restated here:

| Document | Owns |
| --- | --- |
| [`docs/api.md`](api.md) | Caller-visible `/v1` surface: endpoints, bodies, refusal shapes, `Retry-After`, realtime. |
| [`docs/settings.md`](settings.md) | Every settings key, environment variable, bounds and meaning. §13 here is only an index. |
| [`docs/admin-api.md`](admin-api.md) §4.4e | Operator route matrix: server card, REST, MCP. |
| [`docs/routing-principles.md`](routing-principles.md) + [`docs/routing-spec.md`](routing-spec.md) | Ruled design contract and each rule's status/proof. §11 carries the `SPEC-*` ids. |

## 1. What this file is, and what it is not

- **Current state only.** Unbuilt ideas belong in §12, labelled as not built.
- **Derived from code.** Each section names the implementing module. If code and this file disagree,
  the code is the bug and the disagreement gets a ticket.
- **Rewritten with behaviour changes**, in the same commit (§14). `tests/test_docs_currency.py`
  checks the required headings and §13 defaults.
- **Not a tuning guide.** §13 indexes defaults; the reasoning for a default is in #309.

## 2. The words the router uses about what it knows

| Question | Answers | Source |
| --- | --- | --- |
| Does this engine mount this route? | `supported` / `unsupported` / `unmeasured` | Route matrix: the engine's probe (`origin-answer`), or the shipped family/version table (`known-by-version`). `native-read` is a name nothing produces yet. |
| Can this model do what the request asks? | `true` / `false` / unreported | Operator capability tags, then the engine's door answer, then the family floor (#64). |
| Is this model resident now? | `ready` / `loading` / `unloaded` | Engine load-state endpoint where published (LM Studio, Ollama), else the warm gate's probe. |
| Is this server usable for this caller? | live / not live | Enabled, owner active (#292), tunnel connected or not degraded (#121). |

The vocabularies live once in `proxy/route_matrix.py` and `models.py`. Rules:

- **`unmeasured` is inert.** An unreadable battery or unmeasured family dispatches as before (#239,
  #66). An unknown is never a refusal.
- **A `false` capability excludes; an unreported one is kept** and ranked last, so engines that
  report nothing (oMLX) still serve (#64).
- **A verdict's source decides its authority** (#330). Only `origin-answer` and `known-by-version`
  may exclude a host. A `native-read` inference may cancel a probe and rank, never exclude a host or
  skip a load (#317). An unnamed source proves nothing.
- **A live answer outranks stored knowledge.** A route answered on a real request in this process is
  a candidate again even if its stored column says absent (#233), so a mis-probe costs one answered
  request.

## 3. Credential, limits, and door

**Identity and limits.**

- A client key resolves to a principal. A keyless caller is admitted only with
  `allow_anonymous_access` on (default off, #208). It is held to `anonymous_max_request_body_bytes`
  (`1048576`), not `max_request_body_bytes` (`67108864`), sees no virtual models, and queues below
  every credentialed request (§9).
- Token-bucket limits are counted where the credential authenticates: per key
  (`rate_limit_per_key_per_min`, 0 = off), per source address for unauthenticated or unresolvable
  credentials (`rate_limit_per_ip_unauth_per_min`, `60`, charged before the credential lookup, #290),
  and optionally per address after authentication (`rate_limit_per_ip_per_min`, off). A capped
  caller gets `429` + `Retry-After`. Counts are per router process.
- **Source address** is `net.client_ip`: the TCP peer, unless the peer is in `trusted_proxy_cidrs`, in
  which case the forwarded chain is read from the right (#443). With no trusted proxy named, the
  proxy's address is charged for all callers; a forged header from an untrusted peer is ignored.

**Door and model ids.**

- The wire chooses the door: `/v1/chat/completions`, `/v1/completions`, `/v1/responses`,
  `/v1/messages` (including `count_tokens`), `/v1/embeddings`, images, audio, realtime. A candidate
  must speak that dialect (#192); a cross-protocol request answers `404` like an unknown model.
- A model id may name a machine (`<server>/<model>`), a shared profile (`<user>/<profile>`), or a
  bare id resolved across authorized servers with a unique-profile fallback.
- **Prefixes fold** (#797): `box-d/llama` matches machine `Box-D`; `ALICE/Fast` matches pool
  `alice/fast`. Exact spelling wins whenever anything matches, so an id from `GET /v1/models` is
  never re-routed. The part after the first slash is compared byte-for-byte.
- **A leading slash is stripped only as a fallback** (#981): try the exact string first; never move a
  literal `/something` row; leave interior doubled slashes alone. Conversation identity and pins use
  the normalised spelling. A leading-slash miss names the stripped spelling in `did you mean`.
- **Virtual models** are an ordered pool plus a strategy: `any` (least-loaded, warm first),
  `preferred_order` (pool order), `fastest` (highest EWMA tokens/sec, warm first), `custom` (pool
  order). `routing/virtual.py` orders the pool and ignores §5's score weights. A fresh last-used
  model in the pool (`last_used_model_ttl_s`, `300`, boot-only) is offered first because it is known
  resident (#82).
- Inside `any` and `fastest`, order is **capability, reachability, warmth, then the strategy's
  measure** (free slots or EWMA throughput), with cost and server id as tie-breakers. Reachability
  (#556) puts a machine the router is currently avoiding behind every other candidate. It sits below
  capability and above warmth: slot headroom and stored warmth can look healthy on a dead engine.
- `preferred_order` and `custom` apply the same step-over (#557): the owner's order decides first
  among machines believed able to answer; the sort is stable; if all members are unreachable the
  pool is returned untouched. It reads `routing/reachability.py`. Backoff still ranks; trip is a hard
  exclusion since #1111.
- Ordering does **not** read server status. `degraded` already removes a machine in eligibility (§4).
  A **direct** row's `offline` stays, because `offline` is also the never-probed default; traffic is
  meant to discover. An `offline` machine whose backoff window closes returns to the top of its
  owner's order.

**Being avoided (`routing/reachability.py`).** Two facts make a machine avoided:

- **`backoff`** — #32's offline-backoff window, opened by the health cycle after a failed probe (or
  no probe possible), closed by the first success.
- **`trip`** — three consecutive **counted** engine-side dispatch failures (§7: transport error,
  upstream 5xx, dead stream; not an upstream 4xx, recorded `count=False`). It covers engines that
  answer `GET /v1/models` but fail every inference request (#556). A trip holds 30 s and doubles per
  opening up to 300 s (matching `backoff_max_s`); escalation is per trip, not per failure.

Under **#1111**, an open trip is a **hard dispatch exclusion**: no slot, no engine attempt, sole
candidate included; other candidates are walked normally. If only tripped candidates remain, the
request is refused fast with `503 model_unavailable`, `Retry-After` set to the soonest trip expiry,
and admission note `<server_id>:tripped` (null-server refusal row). A counted success or a
successful discovery/health probe clears the trip; an expired hold re-admits the machine and the
first request is the re-test. Threshold and timings are constants in `routing/metrics.py`, not
settings.

Load measures do not credit free slots to a machine being avoided: neither `virtual.py` headroom nor
`scoring.py`'s load term counts capacity on a failing candidate.

## 4. Eligibility — who may serve this request

`proxy/eligibility.py::candidates_for_model` builds candidates in this check order; an earlier rule
removes the host for later rules.

1. **Authorization** (#141, #208, #691, #693). Share scope and privacy mode decide usable servers;
   this list is the envelope for all later steps, including virtual-model expansion (a pool selects
   models inside the envelope, never machines; #712). The caller's blacklist filters inside the same
   envelope after private-key confinement; a server both unshared and blacklisted records
   `not_shared`. A sharing schedule narrows the envelope by time, not audience: out-of-window hosts
   are absent from candidates and model listings and refuse as `not_shared` (#693). Schedules gate
   other accounts only; a machine's own account always routes to it. The cache carries no clock, so
   schedule edits apply next request.
2. **Liveness**, in order: owner parked (#292; deactivated/tombstoned), manually disabled (#33), then
   tunnel connection and `degraded` (#121, #556). Order matters for refusals: a parked owner's host
   produces `403 owner_disabled` (no `Retry-After`), not retryable `model_unavailable`. A model with
   another genuinely retryable host still answers `503`. The tunnel gate reads the connection alone;
   an agent-reported build never decides routing (#626). The guard is `tests/test_agent_build_report.py`.
3. **Federation gate** (#1177 part 3, #1186). A server whose catalog came from a peer
   (`Server.peer_id`) is a candidate only for a request that named its `<handle>/` prefix. A bare id
   never reaches another organisation's machines, and a virtual pool cannot federate implicitly
   because a profile's members resolve through this clause. Excluded hosts record `peer_unnamed`, so a
   refusal distinguishes "nothing has this model" from "the peer that has it was not named".
4. **A model row exists** on the server for that id.
5. **Availability mode** (#99): `disabled` advertises nothing; allow/block lists filter ids. A
   blocked id is `404`, not `503`.
6. **Capability demand** (#64): a host answering `false` for a needed flag is excluded. If every host
   of a resolvable model refuses, the router answers `400 capability_not_supported`, a null-server
   row because it is the router's decision.
7. **Route knowledge** (#327, #330): a stored verdict of absent from a **trusted source** removes the
   host from candidacy. Deliberate non-exclusions: `unmeasured`, `native-read`, and paths outside the
   battery registry (chat floor, `/v1/messages`, realtime). An unkeyed probe is trustworthy (#319),
   and the battery requires `unsupported` plus an agreeing probe-control `404` (#310). **A caller
   naming the machine is exempt** (`<server>/<model>`); a profile member carrying `server/` is not.
8. **Sorting**: capability penalty first (reported flag beats silent), then warmth, then server id.

**Empty-list refusal precedence** — retryable outranks pointless outranks unrelated:
`503 model_unavailable` (+ `Retry-After` from offline backoff or soonest trip, with `tripped` in the
note) → `403 owner_disabled` if all hosts are parked → `400 capability_not_supported` →
`404 endpoint_not_supported`, naming excluded hosts and verdict kind → `404 model_not_found`. Capacity
refusals describe only the caller's view and never name machines the caller may not use (#699;
wording in [`docs/api.md`](api.md)).

Other exclusions: policy-guard servers are disabled rows (#277 save-time private-address guard;
#289 standing address check on the health cadence, disabling under its own guard cause until a person
re-enables it — a lookup failure is an outage, not a violation); nested routers are refused unless
`allow_nested_router` (#139, #296) — a peer's server row sets it on purpose, because the box behind a
peer address really is another router and the namespacing is the feature rather than the accident
(#1177 §4.1); tombstoned servers/models (#168, #88) are excluded by queries, and
a discovery cycle finishing after deletion writes nothing (#973).

**Admission cache (#630).** `proxy/admission_cache.py` reads live `Server` rows, the caller's
`ServerUser` grants, and `ServerModel` rows for the asked id once and keeps them in-process (instead
of per-request reads, #530). The cache has **no clock**: any write to those tables invalidates the
dependent entries before the next admission. Consumers get detached copies. Warm-up is bounded by
periodic writers (discovery/health change a row at most once per interval; no-op beats invalidate
nothing). Routing settings are not in the read-set; key revocation stops at the key cache (#449).
Before use, one indexed read of the shared `cacheepoch` row checks for writes from another worker;
a mismatch drops all entries (#839).

## 5. Ordering — who is tried first

`routing/scoring.py::rank_candidates` ranks a bare model id. Virtual pools use `routing/virtual.py`
instead and never see these weights.

**Final sort key:** `(warm_tier, -score, active, server_id)`. Warmth beats score always: `ready` before
`loading` before `unloaded`; then score descending, fewest running requests, server id. A cold
candidate stays eligible; load state only moves it down.

**Score:** `w_tps·throughput + w_lat·(1−latency) + w_err·(1−error_rate) + w_load·headroom +
w_node·node_affinity` over the EWMA registry. Weights are relative, not normalised.

- Only the two **measured** terms (throughput, latency) are min-max normalised across candidates; an
  unmeasured value is neutral `0.5`, not zero (#66). Min-max gives any non-zero gap full weight, so
  only side matters.
- Error rate and headroom are raw (`1 − error_rate_1h`; free-slot ratio). Their unmeasured defaults
  are the flattering ones: no metrics entry reads `error_rate` `0.0`; no scheduler reads headroom
  `1.0`.
- **Headroom is not free slots:** on a busy `single_model_mode` box holding another model, headroom
  is 0 (#98). A machine in backoff or tripped also gets no headroom credit (#556).
- **Node affinity is ask-relative** (#6.1): high priority prefers fast nodes, low prefers slow nodes
  with headroom, medium neutral.
- **Throughput ranks; latency is a tie-breaker** (#492). Min-max prices any non-zero gap at full
  weight, so throughput wins unless they tie. Raising `score_w_lat` above `score_w_tps` would flip
  the head-to-head.

**Persistence across restart (SPEC-S1, #490/#491).** `routing/metrics.py` seeds scores at startup from
each live server's newest `ServerMetrics` row, and writes a final snapshot during shutdown beside
`flush_pins()` (#396). The error window is stored as counts (`ok_1h`, `bad_1h`; NULL means an empty
window) and re-laid across the span of the row's wall-clock `ts`, so it ages out naturally. A snapshot
older than 24 h is dropped. The monotonic window stamps are never stored.

**Affinity overrides ranking.** Three records claim affinity — `previous_response_id` chains,
connection pins, conversation residency holds — plus a model lease (§7) one level up. They keep
separate tables, TTLs and invalidation rules so a preference rule never fires as a hard route; shared
arithmetic lives in `routing/claims.py`.

- **`previous_response_id`** (`routing/sticky.py`, `response_state_ttl_s` = `3600`) routes to the
  producing server. Deleting the chain (`DELETE /v1/responses/{id}`) drops the mapping once the
  engine confirms the delete. **Chain re-home** (`chain_rehome_enabled`, `true` by default, #355):
  when the holder cannot serve the turn at all — offline, switched off, owner parked (#292), or
  availability mode blocking the model (#99) — and the request body carries a reconstructable
  history, the id stops being a route: the turn goes through normal eligibility/scoring, the row
  records `chain_rehome_server_id` and `chain_rehome_reason`, `previous_response_id` is not forwarded
  to the new engine, and the chain is re-recorded there. Deliberately **not** re-homed: a body with
  only the new turn plus the id (bare `input`) keeps the hard route and `503 sticky_target_unavailable`;
  a holder that is merely **busy** stays pinned and queues.

  `chain_shadow_enabled` (#633) records the same four `chain_*` columns for any forwarded conversation
  the router identifies by prefix hash, with holder inferred rather than declared. No acting rule reads
  that wider population. A caller-supplied parent is **evidence** for conversation identity (#514):
  it can confirm the fingerprint or supply an identity for `input` bodies; a disagreement records
  `conv_parent_verdict` and leaves the inferred identity standing. It moves no pin, lease, hold or
  candidate, and a parent from another key supplies nothing (#141).

- **Connection pin** (`routing/pins.py`, `pin_ttl_s` = `600`) is a **preference**, jumping to the
  front only when eligible, ready, and worth jumping (#122): no headroom for this model, a full
  queue, or **any** parked waiter (`sched.queued > 0`) loses the pin to ranking. Nothing is asked of
  the engine. Pins are persisted (#396). A **tunnel** disconnect invalidates pins
  (`tunnel/endpoint.py`), as does the admin clear-pins control (#394); a **direct** server going
  degraded/offline keeps pins until `pin_ttl_s` ages them out.

  A pin is keyed on **conversation, not credential** — `(conversation_id, model)` (#868). `None`
  (keyless caller, realtime door) reads and records nothing, with no fallback to the credential.
  Replaying identical messages through two A/B arms is one conversation and one pin. The migration
  replaced the table, so deploys start with an empty pin table and re-pin within a TTL. A pin is not
  moved while its pair is cooling (`pin_flip_cooldown_s`, `90`, keyed per `(key, model)`): a
  completion on a different machine holds the pin where it is (#643). A response on the pinned
  machine still refreshes its TTL; only a `displaced` verdict re-arms the window; a pair with no live
  pin records where the client actually reached. Held writes count as `writes_held` on
  `GET /admin/api/v1/pins`.

**Startability re-grouping** (`proxy/router.py::_prefer_startable`, #314). After ranking, candidates
that can start this instant — slot available, no waiter ahead, no probe in flight, stored load state
`ready`, no remembered route gap (#233) — go first, each group preserving ranked order. The rest stay
as fallback (reorder, never drop). A candidate whose model is not proven resident is never startable:
a load dwarfs generation speed (#312).

**Residency aim** (`proxy/router.py::_aim_resident_claim`, #535, #922). Inside the startable group,
the machine this conversation's pair is warm on moves to the front, ahead of score but beside a live
pin. Nothing is dropped. When nothing can start now, home ranks first in the queue-only group if it
is resident, has no route gap, scheduler open and no probe in flight; the caller joins the **back** of
home's line. The pin keeps precedence; the aim reads `conv_residency_enabled`, never the shadow
tables or `conv_residency_floor_chars`.

**Warm-wait shadow** (`warm_wait_shadow_enabled`, `true` by default, #475) records both sides when
startability picks an idle machine over a warm-but-busy one: which machine was passed over, its
projected free-up, and the expected rebuild cost (§10). It dispatches nothing. The same comparison
may decide the rotation-cooldown pass-over in §7 under `warm_wait_enforce_enabled` (off by default).

**Per-request cost.** `proxy/route_matrix.py::load_matrices` does one batched verdict read;
`inactive_owner_ids` is one query; capability views are computed per candidate from small blobs.

## 6. Admission and queueing

**One fleet queue.** Waiters live in one `WaitQueue` owned by `scheduler_registry` and injected into
every scheduler (#393). A freed slot searches the whole queue for the best waiter whose allowed-machine
rule covers this machine (`ServerScheduler._may_award`): parked here, or this machine in
`QueueEntry.allowed` (the §4 candidate list recorded by `acquire_slot`, #315). That predicate is used
for pops, peeks, `outranking_waiters`, and displacement. Three facts follow the award:
`QueueEntry.granted_by` names the granting machine; `Slot(granted=…)` returns there and
`Slot.server_id` names the holder (the proxy re-homes and rebuilds for it, §5); `_unpark` decrements
the **parking** machine's `queued` (used by `Retry-After`, #362). An empty `allowed` means no rule
recorded — a bound, not a wildcard: realtime and hand-built waiters stay on their parked machine.

Per-machine facts remaining in selection: capability gates (`#98` model gate, `#103` probe window,
`#400` quiet period, `#499`/`#333` ping-pong hold) enforced ahead of order in `_may_award`'s `where`
half; and local depth facts `wait_facts` / `oldest_wait_s`. The swap guard is **not** in `_may_award`:
the dispatch path reads live holds once per dispatch (`ServerScheduler.guard_holds`) into its
exclusion set, and `_may_take`/`try_acquire` consult them per pair; a parked waiter waits the hold
rather than being refused, with #333's starvation floor applied (#499, #165). It stays out of the
predicate because displacement and `outranking_waiters` need a hold to be a *when*, not a *who*. The
rate-cap axis has no per-pair claim and remains a walk rule.

**The queue's backend seam** (#1176 stage 3, `routing/queue_backend.py`). Boot chooses the backend
from the same `workernode` registry #985's claim just stamped: one live worker selects the
in-process backend, whose `WaitQueue` **is** the queue this section describes — every hook the
scheduler takes from the seam is gated on `shared`, and one worker behaves identically with the
backend installed (the stage's acceptance bar, `tests/test_queue_hooks.py`). The shared mode #1219
ruled (comment 39474, option 1) exists behind the same seam: waiting entries and awards as
`queueentry` rows ordered by the ladder through columns and one `ORDER BY`, the fleet cap as
`slotreserve` units an arrival's grab atomically reserves before its slot grab, a ~50 ms wake poll
per waiting row whose watcher mirrors a cross-worker award into this process's grant, and whoever
frees a slot awarding it through one atomic `UPDATE`. It is **dormant groundwork**: the boot guard
stays up, so no production install runs two workers, and the shared path is exercised by tests
(`tests/test_queue_backend.py`, `tests/test_queue_hooks.py`). Lifting the guard is a later ticket,
and what it must settle first — the cross-process slot accounting a live fleet would expose — is
listed in `SqliteQueueBackend`'s docstring.

**Slots.** Each server has `max_concurrent` (default 1, #145). **0 means no router-side ceiling**
(#697): nothing refills, no queueing against it, engine limit left to the engine. A request first
tries a non-blocking slot grab; failing that it enqueues. A freed slot is awarded by comparing one
award key across the queue. **No preemption** — a running request is never terminated for a
higher-priority arrival.

**Queue bounds and displacement.**

- **Per server — retired** (SPEC-R1, #393). `queue_per_server_factor` (`10`) × `max_concurrent` no
  longer gates admission; the knob is retired at boot (§13). `queued` remains a per-machine **drain**
  fact for `Retry-After`, eviction price and startability.
- **Fleet-wide:** `scheduler_registry.global_queued()` at `queue_global_depth` (`256`) answers
  `503 queue_full`. Since #513 rank decides before refusal: an arrival strictly outranking the
  weakest waiter on its line takes that waiter's place.
- **Displacement at the bound** (#513, SPEC-F4, `queue_displacement_enabled`, `true`): a full queue
  lets a strictly better-ranked arrival take the place of the **lowest-ranked** waiter on its line
  (`_displace_for`, filtered by `_may_award`). The victim goes to the **tail** with `enqueue_time`
  and `seq` reset; future, `allowed`, key, model, shadow verdict and **patience deadline** survive,
  so a pushed caller ends in the same `504 queue_timeout`. Exclusions: a waiter paying a residency
  hold **on this machine** (SPEC-F2), a waiter on the **same rung** (arrival order inside a rung
  stays fair), and the per-key bound. Nothing running is interrupted (SPEC-Q4). A displacement
  releases no depth credit, so `global_queued()` can sit above `queue_global_depth` by the displaced
  count. Displacements count in `queue_displacements` / `queue_times_displaced` /
  `queue_pushed_by_rank` (§10); `queue_guard.py`'s SPEC-F4 check reads them. Off restores flat
  refusal and no counts.
- **Per key** (#342): `key_waiting(key_id)` across the fleet queue; at `queue_per_key_depth` (`8`)
  the next arrival is refused `503 queue_full` with **no `Retry-After`** (#642) — the caller's own
  line is not a drain, and the remedy is the key's `waiting_bound`. The fleet bound keeps its hint;
  since #548 it takes the min over candidates that were measured rather than an unsampled 1-second
  floor, publishing the floor only when no candidate was measured. `queue_bound` records which bound
  spoke (`fleet` / `per_key`). The per-key check runs before the fleet bound and is never displaced.
  `0` disables; `ClientKey.waiting_bound` overrides per key (admin-only: `NULL` inherits, `0`
  unbounds, a number tightens). Keyless callers are not counted.
- **Per model — declined** (#648): no bound exists. `queue_guard.py` reports per-model exposure as a
  monitoring instrument only; the two bounds above are all admission depth gates.

**Award order** (`_ladder_order`, SPEC-P1, #494): `(band, owner, rank, arrival, seq)`. `band` is
`routing/priority.ladder_band`: ranks 1–6 band 0, ranks 7–9 band 1. Owner flag lifts one rung and no
further: Owner High > Owner Medium > Other High > Other Medium > Owner Low > Other Low. A keyless
waiter has null `user_id` and `ANONYMOUS_RANK` in the bottom band. `fleet_wide_queue_enabled` is
retired. Priority reaches no machine that cannot start the model.

**Other queue rules.**

- **Single-model gate** (#98): while a `single_model_mode` server is busy, a freed slot goes only to
  waiters for an in-flight model; other waiters stay until it drains.
- **Family affinity** (#154): a drained single-model server prefers the family it just served (chat
  vs embeddings), bounded by `family_affinity_max_wait_s` (`30`); after that plain global order wins.
- **A machine stops serving** (#406): `ServerScheduler.not_serving` reads `closed` (gone: tunnel
  closed, revoked) or `out_of_service` (live but unusable: operator switch, admin disable, #277/#289
  address guards). It dispatches nothing, including freed slots; an in-flight caller keeps its slot
  and stream. `SchedulerRegistry._release_parked`: waiters with another live allowed machine stay in
  the fleet line; those with none stop at once with `503 server_offline`. `out_of_service` is
  reversible, `closed` is not. `fail_server` fails every waiter it held. Tunnel-close cleanup is
  shielded (#999) so cancellation mid-teardown cannot leave stale state.
- **A model mid-warm-up grants nothing** (#103): a probe in flight refuses even a free slot.
- **Stateless routes pay no residency hold** (#690, extended #984): speech, image, embedding, and
  structured-decision routes (`/v1/systemone`, `/v1/decisions`) carry no conversation identity and
  ask no residency question. Embeddings warm gate and decision-door exclusion remain separate.
- **Residency stand** (#473 item 1, SPEC-F2): a caller paying a hold is parked in the queue at its
  arrival time and pays the hold while parked. `_stand_head` holds a freed slot for the best-ranked
  held candidate, bounded by: capability gates first, a free higher-ranked waiter wins, and the hold
  is worth at most one served turn priced from the EWMA. The stand binds the machine the decision
  was made against; a freed slot elsewhere can still award it (#497), triggering a re-ask (#531).
  Since #896 the acting gate asks whether this machine has a slot for **this** arrival besides the
  resident's slot; if so it is served (`spare-slot`) and the resident keeps its prefix. The resident's
  slot counts whether generating or not, so a one-slot box behaves as before; an N-slot box serves N
  conversations.
- **Fleet award re-asks residency** (#531, SPEC-H4): after a re-home, the gate is asked of the
  granting machine. If it owes a hold, the slot is returned before the wait and the caller re-enters
  that machine's queue at its original arrival time. One re-admission per request (#532), one hold
  ceiling per request, and a re-entry `queue_full` is a hop (#314). Each ask has its own wait column
  (`residency_wait_ms`, `residency_reask_wait_ms`) and machine id; total wait is their sum. Since
  #572 a grant elsewhere wakes the old stand immediately with `award-elsewhere`.
- **Queue entry conversation identity** (#446): `QueueEntry.conv_id` feeds `pair_waiters`, a
  descriptive count of live waiters for one machine/model pair excluding the pair's owner and the
  caller. Nothing in award order, ladder, or bounds reads it; `None` counts as another's contention.
- **One request ceiling** (#616, SPEC-Q5): `request_timeout_s` (`3600`, runtime, read once by
  `RequestPatience.started_now`) bounds queue wait, residency hold, #104 pause, and each attempt's
  head wait. Queue window is `min(queue_wait_timeout_s, remaining)`; whichever clock expires first
  names the refusal (`queue_timeout` vs `request_timeout`). An arrival already past patience is
  refused before joining the line (after the per-key bound, before displacement). `_head_within_patience`
  clamps only the wait for a response head; a started answer is never truncated (#432). Realtime takes
  the same ceiling per `response.create`, not per socket (#877).
- **Patience belongs to the caller** (#409): `queue_wait_timeout_s` (`600`) is the backstop, not the
  intended wait; abandonment (`status 0`/`499`) rather than refusal count measures a fleet under this
  policy. Queue depth bounds hold connections.

**Refusals.**

| What happened | Caller gets | Downstream detail |
| --- | --- | --- |
| Queue at cap, another candidate exists | Nothing — walk moves on | #314 hop; served row records `queue_full_skipped_ids` (#609). |
| Slot taken after order built, earlier candidate can start | Nothing — walk moves on | #876 re-check at park point; `queue_wait_ms` 0, stepped-past machine in `queue_full_skipped_ids`. |
| Every candidate full | `503 queue_full`; `Retry-After` only for fleet bound | Null-server row with `queue_bound` (#642) and #362 drain estimate (waiters × mean served time, clamped `[1, queue_wait_timeout_s]`; #548 min over measured candidates). Per-key bound publishes no hint. |
| Waited `queue_wait_timeout_s` | `504 queue_timeout`, terminal | No retry on another server (SPEC-Q3). Since #805 carries drain estimate as `Retry-After` unless it is the 1 s floor. Retry is a fresh arrival at the back. |
| Request's `request_timeout_s` expired | `504 request_timeout`, terminal | No `Retry-After`; no machine blamed; row is null-server if no engine started, or an uncharged attempt row (`status` 0, `count_error=False`) if one was asked. No truncation of started answers. Realtime: `error` event per turn. |
| Server switched off while waiting | `503 server_offline` for waiters with no other live machine; others stay | #406 release. |
| Server died while waiting | `503 server_offline`, terminal | Tunnel/health path releases waiters with no live alternative. |
| Client hung up while queued | `499 client_cancelled` | Waiter cancelled immediately (#169); no engine attempt, pin or last-used effect. |

**Queue visibility.** `GET /admin/api/v1/analytics/queue` (#314) reads
`scheduler_registry.backlog_by_model()`, grouping waiters by target model across servers, most-urgent
first. Read by the queue view, #333's starvation floor, and #334 pre-warm; never on the request path.
`ServerScheduler.oldest_wait_s` serves #400's quiet-period floor locally.

**Shared-backlog shadow** (`backlog_shadow_enabled`, `true`, #315). At each freed slot,
`SchedulerRegistry.shared_backlog_pick` computes what one shared backlog in plain
`(rank, enqueue_time, seq)` order (no owner rung) would have picked among waiters whose `allowed`
permits this machine and whose model it may take. `routing/shared_backlog.decide` compares it with
the actual choice using `_pick_reason`'s branch order — batch, family, ladder — and records a verdict
on the waiter's row (§10): `same`, `owner_pass`, `batch`, `affinity`, `cross_server`, `idle_fill`.
The verdict is about the **first** disagreeing slot, not the final one. It models `#98` model gate,
`#103` probe, and #606 owed residency; it excludes queue shape and shadows. Since #497 the award is
fleet-wide, so `cross_server`/`idle_fill` should not be produced by current builds. It never filters
or dispatches.

**Startability projection** (`routing/startability.py`, #397). `warmth` pushes per-(machine, model)
state and its deadline into `SchedulerRegistry.load_states`; `startability(server_id, model)` is
synchronous, no engine/database read, and available without a scheduler. States: `resident`,
`loading`, `loadable`, `held`, `quiet`, `refused`, `unknown`. Key facts: `unknown` is never
`loadable`; `loadable` is not ready (a load dwarfs generation); an engine reporting absence does not
lift `held` or `quiet`; `quiet`'s deadline moves with every serve; rate cap and capacity are not in
the projection. The shadow records `backlog_alt_startable` and never filters on it. A day on the
measured fleet read 967 `resident` and 1 `unknown`, zero of the others. Fleet-shape caveats:
`cross_server`/`idle_fill` need a bare id allowed on multiple machines; `batch`/`affinity` need
`single_model_mode`; `owner_pass` needs multiple accounts.

**Realtime slots.** Sockets and turn backlog hold slots without being HTTP requests: `realtime_max_*`
(#270). A realtime turn takes and releases a slot like a request; queue refusals are terminal per
turn.

## 7. Warm handoff on a single-model engine

`routing/warmth.py`. `warm_guard_enabled` (`true`) holds traffic out of the model-swap window on
`single_model_mode` servers. Off restores pre-#103 admission, but two things still run:

- **#312 load-failure memory:** `warmth.load_failed` is consulted regardless of the flag, so a
  remembered pair can still produce `503 model_load_failed` for up to `warm_cooldown_s` (`30`).
- **Residency bookkeeping:** `warmth.confirm` on served dispatch and `warmth.demote` on instant 5xx
  run regardless of the flag, keeping warm flags, stored verdicts and #397 current.

The gate runs only on `single_model_mode`, with a body and resolved model, on `_WARM_GATE_PATHS`
(chat, completions, embeddings, messages, `count_tokens`). Realtime never runs it (`warm_gate_ms`
null).

**Tier 1 — read the engine.** Load state from LM Studio/Ollama, cached for `warm_state_cache_s`
(`2`), serialised. `loaded` admits; `loading` waits up to `warm_wait_timeout_s` (`120`, #312/#410;
the 120 s/180 s bounds were kept despite the 600 s queue ceiling), polling; expired wait records a
load failure. The cache is written only by admission reads; discovery also records the plain
residency fact every `health_check_interval_s` (`60`) (#366), so a machine nobody routed to is not
seen as empty. Reads from before a router-corrected swap/refusal are dropped (#226).

**Tier 2 — probe.** An opaque engine gets an internal 1-token request on the target path, same wire
as the client (#163); on a JIT engine that probe is the load (`warm_probe_timeout_s`, `180`).
`count_tokens` warms through `/v1/messages` and counts once resident. Probes are single-flight per
engine; another model waits `warm_probe_wait_s` (`45`) then re-evaluates (`probe_busy`, no engine
round trip). A warm model is trusted for `warm_valid_s` (`120`), ending immediately when a different
model is served.

**Gate verdicts.**

| Verdict | Admit? | Meaning |
| --- | --- | --- |
| `guard_off` | yes | Switch off. |
| `warm` / `native_loaded` / `native_warmed` | yes | Resident, or resident by wait end. |
| `probed` | yes | Probe answered below 400. |
| `probe_4xx_warm` | yes | Engine spent > `warm_instant_failure_ms` (`150`) before rejecting: it loaded. |
| `probe_refused` | yes | Fast 4xx: not a warmth verdict; real request goes through. |
| `cooldown` | no | Probe cooldown, `warm_cooldown_s` (`30`). |
| `loading_timeout` | no | `loading` exceeded `warm_wait_timeout_s`; records load failure. |
| `probe_busy` | no | Another model's probe owns engine past `warm_probe_wait_s`. |
| `probe_failed` | no | 5xx/transport. Fast 5xx (>=500 inside `warm_instant_failure_ms`) cools `warm_busy_cooldown_s` (`3`) and is not a load failure (#181); fast transport failure counts as real failure. |
| `key_unreadable` | no | Stored engine credential cannot be decrypted (#247); configuration fault, not warming. |

**Candidate declines before a slot.** Four rules, each with no queue time, probe, engine round trip
or attempt row:

1. **Route-gap memory** (#233): process already saw "no such route" for that engine/path. No expiry;
   re-derived by family/version change or *Refresh models*.
2. **Load-failure memory** (#312): real-time failed probe or expired load wait marks server/model
   for `warm_cooldown_s`. Ends on evidence (residency proved, served request, answered probe,
   `invalidate_server`) or the clock. Instant swap-signature refusal never remembered.
3. **Swap cooldown** (#333): evicting a resident model is refused by ping-pong hold
   (`model_swap_cooldown_s`, `60`) or swap-rate cap (`model_swap_cooldown_max_swaps` `12` per
   `model_swap_cooldown_window_s` `300`, `0` disables). Both are inert when a load evicts nothing.
   Each guard has its own release:
   - ping-pong hold releases to a waiter on that machine/model that has waited at least the
     **remaining** hold (`warmth.py:661`, #333 starvation floor);
   - rate cap releases when the machine served nothing for a whole window (`warmth.py:836`), and its
     `Retry-After` is when the oldest swap leaves the window.
4. **Proven-absent route** (#327/#330): excluded at eligibility (§4).

A swap both axes allow goes to #400's quiet period, which decides last. **Resident** is the union of
three current facts (#366): warm flags, engine load-state answer, and in-flight models. Serving a
model also corrects cached native reads for evicted models.

**Quiet period / model lease** (#400, #478, SPEC-M1/M4). A resident model is not evicted until it has
served nothing for `model_lease_idle_release_s` (`60`), unless its claim cap
`lease_taken_at + model_lease_s` (`180`) is reached; the grace renews on activity, the lease does
not. The lease is the ceasing bound; a quiet period one-slot machine yields to another model with
demand. The swap-rate cap backs pathological churn only (`12` per 300 s). A quiet period **defers,
never declines**: the caller joins the machine's queue and pays `queue_wait_ms`, with `504
queue_timeout` only past patience. It is mirrored as `quiet` (§6) so dispatch does not evict either;
an idle machine re-runs its dispatcher at the deadline. The floor that releases a held waiter is the
whole `model_lease_s` while the resident is still being asked for, and the grace's remaining time
when quiet. Serving a model on a `single_model_mode` machine also opens a `quiet` claim for every
model its own parked waiters want (#478). `model_lease_idle_release_s: 0` or `warm_guard_enabled`
off disables the hold; `model_lease_s: 0` leaves grace as the only bound. The guard is consulted
after both #333 axes.

**Rotation-lease shadow** (`lease_shadow_enabled`, `true`, #381 Phase 1). At the guard's decision
point it records `shadow_lease_verdict`, owner, hold/wait/waiters/age (§10) without changing
dispatch. Verdicts: `burst`, `rotation`, `released`, `granted`, `cooldown`, `unknown`. `rotation`
outranks #333's reason and measures the ping-pong interval. Off leaves columns NULL. The acting lease
is in `routing/warmth.py`, not this shadow.

`warm_wait_enforce_enabled` (off by default, #381) may make the rotation-cooldown hold keep the
machine and queue the caller when #475's start-vs-wait comparison says waiting is cheaper, using that
machine's rest-of-hold wait and #165's rebuild cost over the measured chain. Otherwise it falls
through to another candidate.

**Cooldown reporting (#718).** `GET /admin/api/v1/analytics/cooldowns` reports each window's own
value and outcome, read from `admission_note` (#341) for out-of-queue refusals; the two windows that
write no row (`warm_busy_cooldown_s`, `notify_spike_cooldown_s`) are `scope: process` from the live
process. It measures; it decides nothing.

**Gate timing and disconnects.** The gate runs after the slot is granted; its window is
`warm_gate_ms` (#211): `queue_wait_ms + warm_gate_ms + latency_ms` is wall time. A hold-out spends
the slot and one of two attempts; only `probe_failed` writes a failure row (the only hold-out that
touched the engine, #404). The attempt clock resets after the gate. A client hanging up during the
gate is classified `499 client_cancelled` after the wait ends (#361/#404), keeping `server_id` and
`warm_gate_ms` and staying out of `_faults`; `loading_timeout`/`probe_busy` still book their memory
(#602). The wait itself is not cancelled because warm-up is machine work (#360).

**When nothing serves**, refusal precedence: `model_load_failed` (with `Retry-After` rest of window)
→ `model_swap_cooldown` (with `Retry-After` rest of hold) → `model_warming` → `queue_full` →
`endpoint_not_supported` → `server_misconfigured` (#247) → `502` fallback. The first two are
conditional on no warm-gate hold-out: if any candidate was held out, the answer is `model_warming`.
A quiet period is absent (it queues). A refusal carries one null-server row with its
`admission_note`; declined machines ride the log line, not the refusal (#206).

**Idle pre-warm** (`routing/prewarm.py`, `prewarm_enabled` `false`, inert without warm guard, #334).
Every `prewarm_interval_s` (`30`) ranks models actually served in `prewarm_window_s` (`3600`), takes
the top five, and finds an idle `single_model_mode` machine (nothing in flight/queued, no probe, no
cooling). Never queues; skips models with waiters. Load is priced from that pair's median
`warm_gate_ms`; no history means skipped, above `prewarm_max_warm_ms` (`30000`) left alone. Never
evicts pinned, wanted, or demanded residents; swaps still pass #333 and #400. One ask per model per
pass, one per machine, at most three cold loads per pass; fast refusal/unreadable key memoised
`warm_cooldown_s`. Each ask writes one ledger row.

**On-demand benchmark** (`routing/benchmark.py`, #413): server card model table or
`POST /admin/api/v1/servers/{id}/benchmark`, one pair per press. Fixed job: same prompt of
`benchmark_prompt_chars` (`4000`) and `benchmark_output_tokens` (`64`) across machines, three
non-streaming round trips: first `max_tokens: 1` (pays load + cold prefix), second immediately (no
load), third full output. First − second = load plus discarded prefix; third − second over reported
tokens = decode rate. Guarded as a load: refused with anything in flight or queued, holds the warm
gate probe lock (#180), aborts if traffic arrives mid-run, bounded by `benchmark_max_runs_per_day`
(`4`, `0` off). Writes no ledger row; stores immutable figures in `modelbenchmark`. Measured and
observed figures are never averaged: `observed_load_ms` sits beside measured figures. #438's
`conv_prefill_ms_per_kchar` (`250`) is the global constant for discarded prefix.

## 8. Upstream call, failover, and the caller leaving

**Two-attempt budget** (`_MAX_ATTEMPTS`). An upstream `404`/`405`/`406`/`501`, or a `200` whose body
is a top-level `error` object (#231), teaches `proxy/route_gaps.py` a missing route (#233). Marking
a gap writes `route_gap_noted`; answering one writes `route_gap_answered`. Read via
`GET /admin/api/v1/servers/{id}/route-gaps` (#924). A 404-shaped `unsupported_endpoint` gap is
permanent; a 200+error `unsupported_error_body` gap expires after 15 minutes (#925) and a re-probe
reads `gap_reason: expired`. A served `2xx` clears either; an upstream 4xx rejection or cold-model
503 clears a gap too, on both HTTP and realtime doors (#927). A 5xx or transport failure clears
nothing and pauses `failover_backoff_s` (`0.25`) before the next server.

**Patience.** Upstream connect `upstream_connect_timeout` (`5`) and read `upstream_read_timeout`
(`300`). Tunneled requests also get first-byte patience `tunnel_head_timeout_s` (`300`, #432; defaults
to read timeout). Expiry writes `upstream_timeout` (status 0, keeps machine, excluded from faults and
rolling outcome window; #432 also for direct reads closing before first byte, #613). The boundary is
first byte: silence before is the wait, charged to nobody; a timeout after the answer started remains
the machine's (`transport_error`/`stream_error`). Caller answer is `504 upstream_timeout`; the hint
names the applicable knob or the request's actual window; non-streamed vs streamed wording explains
the remedy. Unreachable machines keep `502 upstream_error`. `request_timeout_s` (§6) caps the total;
the earlier of machine window and request patience decides. Buffered answers are capped by
`max_response_body_bytes` (`67108864`, boot-only, #266) and refused `502 response_too_large`. Health
probes run every `health_check_interval_s` (`60`) via `GET /v1/models`; `health_failure_threshold`
(`3`) consecutive failures mark degraded and exclude until recovery (#121). Transitions log
`server_health_changed` with cause (#739).

**Stream-to-upstream** (#434). A server's `stream_to_upstream` lever (`NULL` = family default,
`True`/`False` owner override) sends `stream: false` requests upstream as `stream: true` on
`/v1/chat/completions` and `/v1/completions`; `proxy/reassemble.py` rebuilds one JSON body. It changes
the **wait**, not bytes, and adds no window of its own (rides §8 patience; with tunnel head timeout
no longer the ceiling). The response is one JSON body, row says `streamed=False`, token columns come
from reassembled `usage`. An unreassemblable stream is refused `502 stream_not_reassemblable`,
terminal and attributed to the machine; no-usage reassembly is served with NULL cost columns and
logs `stream_reassembled_without_usage`. No family ships on; family default requires
`stream_to_upstream_evidence` (machine, version, date, #329), guarded by
`tests/test_stream_to_upstream_flag.py`.

**Caller leaving** (#322, extending #169; `client_disconnect_poll_s` `0.25`).

- **Connected:** attempt runs.
- **Gone:** closes in #264's capacity-first order (response, client, slot; tunnel sends `cancel`),
  records `499 client_cancelled` with `server_id` and latency, ends the walk (no failover, fault, or
  metrics). Works through tunnel and direct.
- **No client:** `disconnect_check is None` (router-authored pre-warm), never treated as a
  disconnect.

Switches read per request: `cancel_queued_on_disconnect` (`true`, #169) and
`cancel_inflight_on_disconnect` (`true`, #322; scoped to the engine call, not the warm-gate wait,
whose row #361 corrects to `499 client_cancelled` with `warm_gate_ms`). Streams already did this.

**Realtime door.** A client vanishing mid-turn aborts upstream and logs a completed stream (no `499`
row, no polling). That completed hook is what releases the slot (#901). The door shares engine facts
before first delta (#615): `tunnel_head_timeout_s` and direct read timeout write `upstream_timeout`
with `count_error=False`; socket gets `error` with streamed wording. No door quotes a transport
failure to a caller (#613); terminal frames log `dispatch_transport_failure` or `engine_stream_died`
(#650). Each `response.create` takes the #616 ceiling once per turn (#877), using the shared helper:
null-server row when no engine started, uncharged attempt row when asked; `error` event, socket stays
open.

## 9. Prioritisation

`routing/priority.py`. Key tier **bounds** rank; `x-priority` (default `medium`) orders **within** a
tier (#402). Nine ranks, lower dispatches first.

| key tier | `x-priority: high` | `medium` | `low` |
| --- | --- | --- | --- |
| high | 1 | 2 | 3 |
| medium | 4 | 5 | 6 |
| low | 7 | 8 | 9 |
| *(no key)* | `ANONYMOUS_RANK` (`10`) — header ignored (#208) | | |

A keyless caller sits below all tiers and times out first on saturation; no API/form/header mints
`anonymous`. Priority affects routing in exactly two places: queue order and #6.1 node affinity in
§5. The owner rung (§6, SPEC-P1) is a separate account privilege lifting one rung inside its band.
Ledger records `key_priority` and `request_priority` (NULL for keyless, #66).

## 10. What routing records

`models.RequestLog`, written by `routing/log_writer.py`. Shadows are temporary: each earns its place
by producing the measurement that retires it, and removal is part of the decision (#633). The #355
chain shadow widened by #633 has not yet produced a readable population here, so the next re-home
decision has no evidence on this deployment yet.

| Column | Meaning |
| --- | --- |
| `error_class` | Router's name for how the request ended (groups below). |
| `admission_note` | #341 hosts ruled out and rule (`route(origin-answer)`, `capability(tools,vision)`, `offline(disabled)`, `tripped`, `load_failed`, `swap_cooldown`, `queue_full`, `warming`, …), ordered/grouped by code before `(`. NULL = nothing ruled out. |
| `queue_full_skipped_ids` | #609/#876: machines the walk hopped past at `queue_full` or stepped past at the park point; order of `admission_note`, bounded `(+N more)`, masked across accounts (#206). Dispatch rows only. |
| `queue_bound` | #642: `fleet` for `queue_global_depth`, `per_key` for `queue_per_key_depth`; from `QueueDepthRefusal`, refusal rows only. |
| `queue_wait_ms` | Wait for a slot: 0 on non-blocking grab, >0 when queued. Since #531 the sum of waits on a re-ask after fleet award. |
| `warm_gate_ms` | Warm handoff window per attempt (#211); NULL if gate did not run, 0 if resident. |
| `router_flip`, `router_gate_estimate_ms` | #1102 gate-less machines: did this dispatch follow a different model than the previous successful turn, and estimated TTFT penalty `max(0, ttft_ms − median clean TTFT)` (in-memory 51 samples). Separate from `warm_gate_ms`; excluded for nested routers (`llm_router`) and non-dispatch/Responses state-relay rows. NULL means not derivable. |
| `pin_state` | `hit` / `created` / `renewed` / `sticky` describing the **dispatch**, not the write. Analytics "Re-pinned" counts dispatches leaving a pin; held writes are `writes_held` on the pins endpoint (#643). |
| `model_status` | Stored verdict only, never synthesized (#227). |
| `auth_source` | `key` or `anonymous` (#208). |
| `key_priority`, `request_priority` | §9. |
| `cached_tokens` | Re-prefill economics (#159). |
| `ttft_ms`, `streamed` | First-token clock and caller's response shape (#159). One-piece answers write `ttft_ms` as `latency_ms` and are refused from prefill rates (#620); Strata stamps first token before prefill completes and is also excluded from prefill samples. |
| `conversation_id`, `conv_turn_no`, `conv_prefix_blocks`, `conv_chain_chars` | #165 instrument; no routing reads them. Carry resolved identity (#514); NULL on stateless routes (#690). Since #629 a resumed identity keeps the same id, continuing turn number; mutations/forks open a new identity (#165 §2). |
| `conv_parent_verdict` | #514: `confirmed`, `resolved` (`input` body), `diverged` (inferred stands), `unseen` (unknown/expired/another key's). NULL = no parent. Records only. |
| `shadow_conv_*` | #165 Phase 2b residency counterfactual when `conv_shadow_enabled` (`false`); `shadow_residency_server_id` names machine evaluated (#532), masked cross-account. |
| `residency_wait_ms`, `residency_reask_wait_ms`, `residency_saved_ms`, `residency_declined_by`, `residency_wait_bound`, `residency_pair_waiters` | #439/#473 acting residency: first ask wait vs re-ask wait (#532; total is their sum), saved re-prefill, decline/end reason, last-evaluation bound (`turn`/`window`/`grace`/`borrower-cap`/`hold-cap`), and `pair_waiters` (excluding pair owner and caller). Decline names: whose conversation measured (`resident-below-floor`), `over-capacity`, `grace-elapsed`, `window-elapsed`, `cap-spent`, `price`, `price-in-flight`, `hold-cap-reached`, `award-elsewhere` (#572), `borrower-cap-spent` (#632), `claim-expired` (#624), `spare-slot` (#896). Legacy only: `turns-elapsed`, `pair-contended`. NULL = never asked; policy faults log `residency_planner_failed` (#783) and unasked re-ask logs `fleet_award_residency_unasked`. |
| `residency_asked_server_id`, `residency_reask_server_id` | #532: machines each ask was about; non-NULL together except a first hop to a residency-off box (only re-ask id). Wait columns pair with their id; neither equal to `server_id` means seconds defending an unused box. Bare ids masked cross-account (#206). |
| `residency_holder_same_account`, `residency_holder_owns_asked`, `residency_caller_owns_asked` | #569/#765 relations (not account ids): holder same account, holder owns asked box, caller owns asked box. The capped population requires caller owns asked, holder is another account, holder is not asked box's owner (#632). NULL = residency unanswered or holder unknown. |
| `flip_verdict`, `flip_pinned_server_id`, `flip_cost_ms`, `flip_outranking` | #352 pin-displacement shadow (`pin_flip_shadow_enabled`, `true`): `displaced`/`cooldown`/`load`/`no_alt`; `flip_outranking` counts waiters with better rank (#673). Records only. |
| `chain_reconstructable`, `chain_replay_cost_ms`, `chain_alt_startable`, `chain_alt_count` | #355 chain shadow (`chain_shadow_enabled`, `true`), written for declared `previous_response_id` and any forwarded identified conversation (#633). Body shape, replay cost, best alternate startability and count when holder cannot take the turn. Widened rows distinguish via NULL `conv_parent_verdict`. Records only; no content stored; owed removal when re-home decided (#633). |
| `chain_rehome_server_id`, `chain_rehome_reason` | #355 acting re-home (`chain_rehome_enabled`, `true`): server left and reason (`offline`, `owner_parked`, `availability`). NULL = did not move. Bare id masked cross-account (#206). |
| `queue_displacements`, `queue_times_displaced`, `queue_pushed_by_rank` | #513 acting displacement (`queue_displacement_enabled`, `true`): places taken, times this request was pushed to tail, and rank of last pusher. NULL when not asked. |
| `shadow_evict_*` | #344 eviction shadow (`model_evict_shadow_enabled`, `true`), record-only. |
| `shadow_lease_verdict`, `shadow_lease_owner`, `shadow_lease_hold_ms`, `shadow_lease_wait_ms`, `shadow_lease_waiters`, `shadow_lease_age_ms` | #381 rotation-lease shadow (`lease_shadow_enabled`, `true`), record-only (§7). |
| `backlog_verdict`, `backlog_alt_rank`, `backlog_alt_wait_ms`, `backlog_alt_model`, `backlog_alt_count`, `backlog_alt_startable` | #315 shared-backlog shadow (`backlog_shadow_enabled`, `true`), record-only; `idle_fill` on passed-over waiter rows; `backlog_alt_startable` from #397. |
| `warm_wait_verdict`, `warm_wait_spared_server_id`, `warm_wait_ms`, `warm_wait_cost_ms`, `warm_wait_drain_measured` | #475 start-vs-wait shadow (`warm_wait_shadow_enabled`, `true`): passed-over server, projected wait, rebuild cost, whether wait was measured or 1 s floor. Verdict `start-cheaper`/`wait-cheaper`/`unpriced`. Records only. |
| `server_id` | Null on refusal rows (#133), including state-door refusals (#670). |
| `relay_server_id` | #752 route-level refusal machine on state door, while `server_id` stays null; read into "Failed chain reads" per-server view, not rates. NULL elsewhere. |

**`error_class` groups.**

- **Engine fault:** `upstream_5xx`, `upstream_4xx`, `transport_error` (status 0), `stream_error`,
  `warm_probe_failed`, `decrypt_failed` (#247), `upstream_error` (state door, #670).
- **Router patience:** `upstream_timeout` (status 0, #432/#613).
- **Router translation:** `stream_not_reassemblable` (#434; charged as attempt, distinct remedy).
- **Route absence:** `unsupported_endpoint`, `unsupported_error_body`, with `gap_reason` (`known`,
  `never_tried`, `route_answered`, `forgotten_version`, `forgotten_refresh`, `forgotten_reset`).
  Remembered-gap skips write no row.
- **Admission answer:** `model_unavailable`, `owner_disabled`, `capability_not_supported`,
  `endpoint_not_supported`, `model_not_found`, `model_warming`, `model_load_failed`,
  `model_swap_cooldown`, `queue_full`, `queue_timeout`, `server_offline`, `sticky_target_unavailable`,
  `server_misconfigured`, `rate_limit_exceeded`, `response_too_large`, `request_too_large` (#751),
  realtime `realtime_session_limit_exceeded` / `realtime_queue_full`; `decrypt_failed` vs
  `server_misconfigured` differ by door (#247/#670).
- **Caller:** `client_cancelled` (#169/#322/#361/#404).
- **Router in engine's place:** `router_estimate` (#617, a served 200 with NULL tokens; stays in
  traffic aggregates, not `ROUTER_OWNED_CLASSES`).
- **Router's own work:** `prewarm_load` (#334).

The only caller-side 4xx recorded is `request_too_large` (#751); `model_not_found` and state-door
`response_not_found` write no row (#133, #670). An oversized body writes one null-server row on both
`Content-Length` and chunked paths, with the route in `model_requested`. Realtime per-frame refusal
writes no row.

**Aggregate predicates.** `_faults` excludes gap rows, caller-gone rows, `upstream_timeout` and
`router_estimate`. `_failed` keeps them. `ROUTER_OWNED_CLASSES` (`prewarm_load`) is excluded from
every traffic aggregate and from pre-warm demand/price reads; only request listings label it as
router work. **Served** is `status < 400` and no `error_class` (#614); status-0 attempts are not
served. `unsupported_error_body` and `router_estimate` are not served. `_ADMISSION_ROWS` (null-server
minus `ROUTER_ANSWER_CLASSES`, #831) is the refusal-heading predicate; the queue histogram's
`refused` remains the null-server predicate for depth-bound sizing. Thrash report drops non-served
rows before deciding (#614).

**Readers:** `queue_backlog`, `errors_by_class`, `refusals_by_model`, `_routing_metrics`,
`flip_report`, `evict_report`, `speed_report`, `monitor/thrash.py`; route verdicts on server card,
REST and MCP (`docs/admin-api.md` §4.4e). `routing_digest` (#408) answers a whole window as one
plain-text block (`/digest`, `/digest.txt`), with totals, quantiles, buckets and shadow cross-tabs;
percentiles use a read-only SQLite worker thread (#603). `/requests/{log_id}` shows one row and its
shadow verdicts.

## 11. Rules that are policy, not tuning

A rule below is a decision. Changing one is a **reversal**, which needs the maintainer (AGENTS.md's
triage rule, #295): it goes on #309 as a new log entry, and #309's `decision` label is where a
maintainer looks for what waits on them.

Each rule carries the `SPEC-*` id it shares with
[`routing-principles.md`](routing-principles.md) (the ruled wording) and
[`routing-spec.md`](routing-spec.md) (its status, proof and measurements), so a red corpus test, a live
guard verdict and a ticket all name the same rule (#474). Thirteen rules below are decisions with no queue
behaviour to prove, so they get no id and are catalogued that way in the principles file — the nine
newest of them are #504's ruling of 2026-12-13 on whether the router judges a thinking level it is about
to forward, #573's ruling of the same day on whether the router ever asks whether a request fits the
machine it is about to send it to, #542's ruling of the same day on where the candidate-side reads get
widened first and how the caching that remains stays event-driven, #434's ruling of the same day on who may
turn a machine's stream-to-upstream lever on and what a family has to do to get it on by default, #690's of
the same day on which endpoints conversation residency reaches, #712's of the same day on what a virtual
model may not do to a private key, #630's of the same day on what may leave admission answering from a
cached read-set, #980's of 2026-12-23 on why the router exposes no mid-stream reasoning control, and
#1186's of 2026-12-28 on whether a bare model id may reach a federated peer's machines. The five
objectives at the end of this section are the tie-breakers those rules trade between.

* **SPEC-E1.** Warm tier beats score — a warm node always beats an eligible cold one.
* **SPEC-E2.** A capability that answers `false` excludes; an unknown capability is kept (#64).
* **SPEC-E2.** `unmeasured` must never read as unsupported (#239, #66).
* **SPEC-E3.** A verdict's source decides its authority: `origin-answer` and `known-by-version`
  may exclude and may skip a load (#330, 2026-11-04); a `native-read` inference may cancel a probe
  and rank, never exclude (#317); an operator's declared word outranks a probe (#305); a live
  answer outranks a stored verdict (#305/#233). **Two amendments on 2026-11-04 widened this**: a
  proven-absent route removes the machine from candidacy rather than being stepped around (#327,
  reversing #305's narrower boundary), and the shipped table carries the same authority as an
  origin's answer (#330).
* **SPEC-E3.** A route verdict is one of three inputs — route, capability, load state (#305).
* **SPEC-C1.** A pin is a preference; sticky `previous_response_id` holds while its machine can take the
  turn (§5). #355 ruled the sticky half may yield **only when the conversation can be reconstructed**,
  judged from the request in hand and never from anything the router kept: `chain_shadow_enabled`
  records that judgement per chained turn (§10), and `chain_rehome_enabled` acts on it for the one case
  ruled without a price — a holder that cannot serve the turn at all. A body with nothing to replay, and
  a holder that is merely busy, both stay pinned. #633 widened the **record** and deliberately not the
  rule: since that ticket the same four columns ride any conversation turn, including the traffic this
  fleet serves that never names a `previous_response_id`, with the holder inferred from §6.4's pin
  rather than declared by the caller (§10). Nothing in the acting half reads a body the caller did not
  declare, so a conversation the router *inferred* still moves for no reason at all — which is the
  ruling's point: the widened columns exist to decide whether that would be worth doing, and they are
  owed a removal once it is decided.
* **SPEC-Q5.** One ceiling over a request's whole life (#616, ruled 2026-12-13): `request_timeout_s`
  bounds the **sum** of a request's queue wait and every attempt it is given, never one half against the
  other, and it may end a wait without ever truncating an answer that has begun. The refusal says the
  router ended it — `504 request_timeout`, no `Retry-After`, no machine blamed — and while any of the
  ceiling remains the candidate walk runs untouched. Both doors take it (#877, ruled 2026-12-17): once per
  request at the HTTP door, once per turn on the realtime socket, with no per-session clock anywhere.
* **SPEC-Q4.** No preemption of an in-flight request.
* **SPEC-Q3.** A queue-timeout waiter is not retried on another server (§6), and #393's one fleet line is
  what makes that the right shape rather than a leftover from the per-machine heaps it preceded: in one
  line the waiter already contested every machine it may run on, so the 504 is a fleet verdict and the
  caller has already paid that wait.
* **SPEC-Q1 — the queue's shape (#393 ruled 2026-11-09, #497 landed 2026-11-27).** One `WaitQueue` for
  the fleet, each waiter carrying the machines it may run on, and **a slot freed anywhere is awarded by
  the fleet's order**: `_may_award` searches the whole queue, `granted_by`/`Slot(granted=…)` carry the
  grant to the machine that freed the capacity, and the depth follows the machine that parked the waiter.
  The award order it selects on is SPEC-P1's ladder (#494); the switch that used to hold both halves back
  is retired. What stays per-machine is capability and the machine's own `queued` (§6). On the #439/#473
  re-entry the depth answers as it answers any arrival at *that* machine, so the bound that applies is the
  one at the machine whose line the caller joins, not the one that first parked it (#531).
* **SPEC-Q2.** A request is never parked in a queue when another candidate can **start it now**
  (#314, landed 2026-11-02); `queue_full` falls through to the next candidate (#314), and a machine whose
  slot was taken in the instant between the ranking and the walk is stepped past the same way — the read
  is taken again at the park point, and the only reason built to wait anyway is this conversation's own
  warm pair (#876, ruled 2026-12-19).
* **SPEC-P3.** A keyless caller queues below all nine priority levels (#208).
* **SPEC-P2 — a key's tier bounds the rank it can be given (#402, landed 2026-11-13):**
  `x-priority` may order within a tier, never above it, so a low-priority key cannot promote
  itself to a high-priority slot by setting a header.
* **SPEC-E5.** `single_model_mode` inference only ever turns the flag **on**, and a human-set
  value wins forever (#255).
* **SPEC-R2.** A cold load the engine reports as loading is waited out for **120 s**, then
  answered with a `Retry-After` rather than a silent skip (#312, landed 2026-11-04; the refusal
  after an expired wait is its own class, `model_load_failed`).
* **SPEC-R2.** A failed load is remembered per server-and-model, so a queue pays one doomed load
  (#312).
* **SPEC-E4 — what counts as resident** is the union of three current facts — this process's warm
  flags, the engine's own load-state answer, and the models in flight on the scheduler (#366) —
  and the scheduler is told about it through **one-way projection, never by reaching into
  `warmth`** (#397). Every mirrored claim carries the deadline of the claim it mirrors, so a copy
  cannot outlive the fact; `unknown` is never folded into `loadable`, and an engine saying a model
  is absent does not lift a router's hold.
* **SPEC-M3.** A swap the router can show is not worth it is declined before the slot, and never
  starves a real waiter (#333). Both axes say nothing when the load evicts nothing; the ping-pong
  hold releases to a waiter that has already waited as long as the hold has left, the rate cap
  releases when the machine has served nothing for a whole window. **The rule reaches the dispatch
  as well as the candidate walk** (ruled 2026-12-14 on #499, option A): the dispatcher reads the live
  `held` claim from #397's projection once per dispatch and declines a freed slot for that pair, so a
  parked waiter — or one that won the slot from another machine under #497's fleet award — **waits the
  hold instead of being refused** (#165), on the same starvation floor the walk applies. The hole
  #403 recorded is closed; what the ruling left as it found it is the rate-cap axis, which has no
  per-pair claim to mirror and so still binds the walk only.
* **SPEC-M1 — a loaded model is loaded *for* a bounded slice, and a model with no traffic for it yields
  early (#400 landed 2026-11-13; bounded by the maintainer's ruling of 2026-11-26, #478):**
  `model_lease_s` (`180`) and `model_lease_idle_release_s` (`60`) — *"When a model is loaded, it is loaded
  for X minutes. IF no requests come in for that model in Y seconds, it can be yielded early. A starting
  value could be 3 minutes, and 60 seconds grace period."* A resident's claim on the machine ends at
  `min(lease_taken_at + model_lease_s, last_service + model_lease_idle_release_s)`: **the grace renews on
  activity, the lease does not**, and that asymmetry is the rule. Unlike every other swap rule this one
  **defers rather than declines** — *"eviction waits out a quiet period, it is not a refusal"* — so the
  caller that wanted the other model is admitted to that machine's queue, pays `queue_wait_ms`, and is
  answered `504 queue_timeout` only past the router's own patience; the hold releases early on #333's
  starvation floor, the guard is consulted last, and because the eviction happens at the dispatch the claim
  is mirrored into the dispatch predicate as the `quiet` state. The lease is the half #400 did not build,
  and it is what #386 ruling 4's ceiling and `SPEC-M4`'s prevention both need: before it a resident with
  steady traffic renewed its own deadline on every turn and no other model with demand on that machine ever
  got it. #414's "no acting default until a hand-over is priced" is reversed by this ruling — #413's
  benchmark prices it and `scripts/queue_guard.py` measures it. The swap-rate cap moved from `4` to `12` on
  #400 and stays as the backstop for pathological churn; a 12-per-`300 s` cap permits a swap every 25 s, so
  it is looser than the lease and no longer what prevents a rotation. **The claim is now written as well as
  renewed (#478):** serving a model on a `single_model_mode` machine opens a `quiet` claim for every model
  this machine's own parked waiters want and would have to load, so a waiter that arrived *before* any
  candidate walk asked about the pair is held by the lease instead of handed the freed slot; measured on the
  corpus rig that is what turned **12 loads for 12 turns** into **4 loads for 12 turns**. The floor that
  releases a held waiter is sized to the whole lease while the resident is still being asked for (§7), which
  is the difference between a resident that yields at 0.66 s and one that runs its 1.80 s slice.
* **SPEC-M4 — a machine being asked straight back to the model its last swap dropped is recorded
  as the rotation it is, ahead of whatever else refused it (#381 Phase 1, 2026-11-18).** #333's
  own reason still rides the log line, but the request-log verdict is `rotation` and its
  `shadow_lease_age_ms` is the interval between the two swaps. The precedence is the whole point
  of filing it that way: the default fleet refuses a swap back inside `model_swap_cooldown_s`, so
  `cooldown` would have swallowed every interval a rotation ceiling is chosen from, and the shadow
  would have measured nothing while producing rows. **The ceiling has since shipped** (#478,
  2026-11-26): `model_lease_s` is in the acting guard, which reverses this entry's original clause
  that no ceiling could ship until the hand-over was priced. The *reason* that clause was written
  survives — a hand-over costs swap time *plus the prefill cache it discards*, and #413 measures the
  second term — which is why the authored 180 s is a bound to check rather than a target to tune, and
  #414's remaining question is whether a measured figure may move it by default. The lease now also
  **prevents** the rotation on a machine, not only records it (#478): on the corpus rig — one slot, two
  models each with a continuous stream — a model is no longer re-loaded inside its own lease, and the
  shortest ping-pong cycle the box produces is 1.97 s against a lease scaled to 1.80 s. The half that makes
  a rotation *visible* on an engine that cannot be asked landed earlier (#375, `SPEC-M1`); the machine to
  measure the rotation on is still #470, and `SPEC-M1`'s measured shape reports both.
* **SPEC-F2 — rank outranks the machine's turn order, including while a residency hold is being paid
  (#472 measured it, #473 item 1 landed it, 2026-11-27).** *"Priority decides"*: the A/B/C rotation assumes
  equal priority, and a higher-priority arrival wins the turn — so **being held is not being queued afresh**.
  The mechanism is §6's residency stand: the caller is parked at its arrival time before it pays the hold, and
  `_stand_head` refuses to give a freed slot to lower-ranked traffic while the best-ranked candidate for it is
  mid-hold on that machine. The three bounds that keep the reservation from becoming a stall — capability asked
  first, a higher-ranked free waiter takes the turn, and the hold is worth at most one served turn priced from
  this machine's own EWMA — are part of the rule, not tuning: without the third, a hold pinned to
  `conv_residency_hold_cap_s` would idle a machine for a ceiling nobody ruled as machine idleness. Rank already
  won *inside* the queue; what this rule settles is the machine's turn, which the queue could not see while the
  held caller was not in it.
* **SPEC-H1 — a residency claim ends at its window, and a wait must name its bound (#446's instrument,
  #664's ruling, 2026-11-29 and 2026-12-11).** *"A hold ends when the machine stops changing hands"* was settled
  by the clock alone, and the clock cannot see the queue: 22 holds in 24 h ran the whole of
  `conv_residency_hold_cap_s` with nothing on the row naming the ending, and SPEC-F1's read showed the loneliest
  of those callers watching 19 other turns from 14 conversations inside its own wait. #446's answer was to end
  the claim early while requests were parked on the same (machine, model) pair; #664 reversed that half — *"no,
  regardless of waiters, a residency should end when 60 seconds AND 3 replies have been met, or if grace period
  for follow up messages has been exceeded"* — so the queue no longer moves the boundary and the pair's own clock
  is the same whether or not anybody is standing. What is rule rather than tuning now is the yield and the
  instrument: a run ends at `conv_residency_window_s` **and** `conv_residency_min_replies`, both spent, so
  a floor still holds a short run open and nobody waiting the full window still applies, which is the entire point
  of the mechanism; `residency_wait_bound` names `turn` / `window` / `grace` / `borrower-cap` / `hold-cap` so a
  wait always has an author; and `residency_pair_waiters` still counts the waiters, excluding the pair's own owner
  (an agent loop's next turn is the traffic residency exists to serve) and the caller asking, which would
  otherwise read ≥ 1 on every held row and measure the instrument. The count is descriptive, and it is what makes
  a wait legible rather than merely long. `conv_residency_hold_cap_s` stays a starvation floor, never a service
  length. What the reversal changes is who pays for a busy pair: a waiter's cost is bounded by one window plus the
  turn in flight, not by whoever happened to knock, and a cap-length wait therefore names one bound to argue with
  rather than two. #624's ruling (2026-12-13, Option A) settles the half #664 left unwritten: what happens when
  the boundary is reached and the pair's *own* conversation asks next. Until then the boundary verdict landed on
  whichever stranger happened to ask — `window-elapsed` — while the resident's next turn met the continuation
  branch, was answered "nothing owed", and re-armed a run that had already ended: one residency box read 99
  replies over 847 s as 98 continuations plus one boundary verdict, and the ticket's finding was that no code
  path produced the moment the ruling described, a pair that is free and somebody entitled to it. Now the
  resident's own arrival is asked #664's two conditions, and when both are spent **and another conversation is
  standing for the pair**, the claim is deregistered: the row reads `claim-expired`, the arrival joins the queue
  instead of taking a free slot out of order (`acquire_slot`'s `must_queue`, because `try_acquire` compares
  ranks and not arrivals, so inside one rung nothing else stopped it), and the freed pair goes to the
  conversation that has waited longest for it. Three things this is *not*, all ruled: it does not shorten a run
  (the window and the reply floor are both already spent — this is the difference from `pair-contended`, which
  #664 retired for ending runs on a knock); it does not fire with nobody waiting (¶3 gates it on a genuine
  waiter, because an uncontested erasure would end a warm claim to hand the machine to nobody); and it does not
  touch the ladder above the rung — SPEC-P1 and the capability gates that run ahead of it are listed by the
  ruling as not up for review, and are untouched. A re-entering run comes back as a **new** claim: its own
  `owner_since`, its own reply count, and its warm prefix left where it is, since this module has never told an
  engine to unload anything (warmth owns what is loaded).
* **SPEC-H4 — the machine that serves is the machine that is asked (#531, ruled on #532, 2026-12-01).** A
   residency hold protects a pair on one machine, so the hold question belongs to the machine that will
   dispatch, not to the machine the candidate walk first stepped up to. When SPEC-Q1's fleet award moves a
   waiter onto another box, the gate is asked of the box that granted; if it owes a hold, the slot is returned
   before the wait and the caller stands in that box's queue at its original arrival until the hold ends. One
   re-admission per request, one hold ceiling per request, a full queue on the re-entry is a hop (#314) — and
   a virtual model and a direct `server/model` spelling are held the same way, because the ruling is about
   which machine serves, not about how the model was named. The record half (#532, same day) puts both asks on
   the row: `residency_asked_server_id` names the box the walk queued against and `residency_reask_server_id`
   the box that granted, and #532's ruling of 2026-12-20 gave each of them its own wait column, so the seconds
   spent defending a box the request never served are countable **on their own** rather than only as part of a
   total, and a row where **neither** id is `server_id` is the measurement a future "ask residency once, at
   dispatch" would have to shrink. Reading only the first id is the trap: a hop onto a residency-off box never
   asks, so its row carries the re-ask id alone and its whole wait is `residency_reask_wait_ms`, with
   `residency_wait_ms` NULL. What the caller really waited is the **sum** of the two columns, which is what
   #531's single summed column reported directly: reversing that reading is the ruling, so every consumer that
   wants the total adds the two — `monitor/retention.py`'s rollup, `monitor/thrash.py`'s enforcement view and
   `scripts/queue_guard.py`'s `Row.hold_wait_ms` all do.
* **SPEC-H3 — a residency verdict is priced in engine work, and queue waiting only bounds it (#610, ruled
  2026-12-08).** What residency is for is the first four objectives at the end of this section, all measured
  on the machine; what its waiting is for is bounding it — a ceiling, a starvation floor, a number an operator
  sees. So a hold's cost is only the wait it **adds beyond** what that caller would have queued for a free slot
  anyway, and `residency_saved_ms` / `residency_wait_ms`, `scripts/queue_guard.py`'s SPEC-H3 ratio and the thrash
  card's `saved_over_added` are a **patience** reading, which may not be quoted as *the* verdict without naming
  the unit it is in. The measurement that ruled it: one box (`box-a`, one model, one slot), 33
  minutes each side of the operator clearing its `residency_enabled` flag — residency on, **102 turns and 2,531
  output tokens/min at 18.6 tokens processed per token produced**; off, **35 turns and 1,702 tokens/min at
  30.3**, with consecutive turns of the same conversation falling from 71 % to none while the box's cache-read
  rate fell from 81 % to 36 %. Re-basing the acting gate and the card's verdicts onto engine work is
  #610's open half; the guard's SPEC-H3 check prints both readings today — the wait, and beside it each
  box's uncached prefill tokens against its output tokens, its tokens processed per token produced, its
  output tokens per observed box-minute, and the share of turns that continued the conversation that box
  had just served — while the acting gate's own arithmetic stays in milliseconds. Until that lands,
  `not-worth-enforcing` means *"does not pay in caller patience"*, which is a different statement from
  the one a reader takes from it.
* **SPEC-H5 — a residency claim steers the candidate order, and asks for nothing (#535, ruled 2026-12-20,
  comment 27380; #922 ruled B, comment 29350).** The machine this conversation's prefix is resident on ranks
  first among the candidates that can begin this turn now, behind a live pin (§5). *"Not priority"* and
  *"not exclusivity"* are the ruling's words, and they are enforced by construction: while anything can
  start now, only candidates #314's read calls startable may be promoted, so no waiter is overtaken and no
  caller is held out of an idle machine waiting for a warm box that cannot take the turn. When nothing can
  start, the caller waits anyway, so home ranks first **inside the queue-only group** and joins the back of
  its line — the choice there is where to wait, and #922 puts home in front of it on capacity alone. It has
  no knob of its own — `conv_residency_enabled` is the switch, and with enforcement off the claim is
  recorded and the order does not read it. Nothing else from #535 remains: Q1/Q2's fleet-wide refusal and
  wording are built, Q3 chose this claim-aim rather than a separate per-conversation pin, and the
  per-model waiting bound half was declined by #648 ruling A on the live SPEC-R1 read (no bound, no unit).
* **SPEC-S1 — what the router measured about a machine survives a restart (#386 ruling 5, built by
  #490, 2026-11-26, and #491, 2026-11-28).** Everything a ranking decision is made from is the
  process's knowledge, so a boot re-reads each live server's newest `ServerMetrics` row instead of
  starting the ranking blind; a deploy also writes one final snapshot on the way out, as pins do
  (#396). Three bounds are part of the rule, not tuning: a snapshot older than a day is dropped
  rather than trusted; the 1 h error window is restored from the **counts** behind its ratio and not
  from the ratio itself, because a ratio has no denominator and inventing the outcomes behind it
  would be publishing a measurement nobody took (#491); and a restored window is laid across the
  span the row actually covered, so it ages out at the rate the live hour would have rather than
  buying the machine a free extra hour of being believed broken — or believed healthy.
* **SPEC-M2.** A load is paid **because a waiter is standing there**. A load paid for a model with
  no waiters is allowed only on a machine doing nothing else, targets the model the fleet actually
  used most, is priced from that pair's own history, and is **off until an operator asks** (#334,
  from the maintainer's #313 answer of 2026-11-04: *"pre-warming should never be needed under
  active queue conditions, but yes you can pre warm a server based on most used model when the
  queue is empty"*).
* **SPEC-R3.** A caller that hangs up ends the router's work **mid-attempt**, not only while
  queued (#322, reversing #169's waiting-phase-only boundary, 2026-11-04): no failover, no health
  penalty, and a `499 client_cancelled` row rather than a transport failure.
* The engine-address guard is a **standing check on the health cadence**, not a save-time-only one
  (#289, 2026-11-04): a stored hostname that resolves somewhere policy forbidden disables the server
  under its own guard cause until a person re-enables it; a lookup failure is an outage, not a
  violation. The boundary it leaves in place: the switch governs what may be saved, a hard address
  guarantee means storing a literal IP, and a tunnel server's agent dials its own `ENGINE_URL` with no
  guard at all (#331, parked by that answer).
* A virtual model does not widen a key's privacy envelope (#712, ruled by the maintainer
  2026-12-13). Privacy is a property of the caller, and a model list is not a place to renegotiate it:
  a private key resolves a pool's entries against **its own** servers, and when none of them serves a
  listed model the request is refused with the restriction named rather than routed onto another
  account's hardware. Pointing at a pool is therefore not a way to reach somebody else's machines.
  The ways that are, are named so the rule is not a dead end: mint the credential without the privacy
  flag, or be shared to explicitly — and #748 is what will make switching the flag off an explicit,
  warned edit rather than a recreate. #691's blacklist composes inside this envelope: private key
  first, then the blacklist, then what the model lists.
* A peer's federated models are reachable only under their full `<handle>/` id (#1186, ruled by the
  maintainer 2026-12-28: *"Route only the full id for now, but that may change in future"*). A server row
  marked `Server.peer_id` is a candidate only for a request that named that prefix, so a bare `llama-3`
  keeps meaning "a local box that has it" and a request that reaches another organisation's machines is
  one that asked to. A virtual pool cannot federate implicitly either, because a profile's members
  resolve through the same clause. The refusal is distinguishable rather than silent: an excluded peer is
  recorded as `peer_unnamed` (#341), so "nothing has this model" and "the peer that has it was not named"
  are two different answers. This is a rule about which machines a caller may ever reach, like #712's
  above, so it has no queue behaviour to prove; its proof is `tests/test_peering_catalog.py`. Widening it
  is #1179's decision, because a bare id federating would put a remote queue in this router's scheduling
  before that queue is honest about itself.
* Conversation residency does not reach the stateless single-shot endpoints (#690, extended to
  embeddings and the structured-decision doors by #984, ruled by the maintainer 2026-12-23). Speech,
  image, embedding and decision requests answer one request and forget it, so they carry no conversation
  identity and therefore ask no residency question: the hold that keeps a machine warm for a chat is not
  made for them and they are not held behind one. The exemption is **evidence-based, not permanent** —
  #690's "exempt until we see evidence that something is going wrong here" and #984's "for now ... we may
  get evidence in the future" — so it is reopened by a measurement showing an engine keeping per-session
  state on one of these routes, or a client that interleaves chat and another turn and loses its prefix.
  Moderations is still single-shot but was not named by either ruling and remains on the conversation
  default.
* A model row is either the engine's own claim or the router's, and says which (#523, ruled by the
  maintainer 2026-11-29). A `GET /v1/models` that answers 404/405/501 used to end the cycle, which left
  an engine that publishes no model list permanently unroutable behind a healthy tunnel. Such a server
  is now admitted **only** when the engine family was detected and that family can name its models on an
  endpoint the engine does answer, or states the single model that family ships; every other refusal —
  a 401 or 403, which is a credential problem, a 5xx, which is an engine failing, or an engine this
  router cannot classify — still refuses the server, because #139's lesson is that a dressed-up
  misconfiguration looks healthy. The engine's own list always outranks an inferred one, and
  `ServerModel.source` records which cycle made which kind of row. What the ruling deliberately does not
  buy: `proxy/route_matrix.py`'s registry leaves `chat` unprobed because a server that answered
  `GET /v1/models` has proven the chat floor by construction, and an inferred catalog carries no such
  proof — so a text request naming an inferred id can reach an engine that does not mount that wire, and
  fails at the origin. That is #239's rule for a surface nobody read, bounded by the shipped bands
  settling the other eight surfaces for both audio families this router classifies.
* **SPEC-R4.** A refusal never names a shared server's load state (#206); the machines ride the
  log line.
* A router-authored row is excluded from traffic aggregates and shown as the router's work (#334).
* **Admission's cached read-set is invalidated by writes and never by a clock (#630, ruled by the
  maintainer 2026-12-13).** Every write that changes what eligibility may answer — sharing a server
  (#141), `Server.enabled`, `model_access_mode` and the block-list (#99), a discovery cycle that moves
  `ServerModel.status`, a tombstone (#88) — throws away the cached rows before the next request is
  admitted. None of them gets a lag bound, because an admission that answers from a fact which stopped
  being true is a correctness bug with a security shape: a machine shared away still serving, a blocked id
  still a candidate. #227's "one beat stale" ruling stays where it was, on ranking, and does not extend to
  eligibility's `ready` tier. Two of the ruling's bullets are satisfied upstream rather than here, and are
  named so the mechanism is not read as narrower than the ruling: **revoking a key** stops at the key
  cache's eviction on both revoke surfaces (#449), and **parking an owner** is refused by #395's gate,
  which both account write paths flush and which keeps its ruled ≤60 s window for a row no path touched
  (#168 gap 4) — this cache deliberately holds no copy of the parked-owner fact, because tightening that
  window from here would reverse a decision rather than honour it. Routing settings are ruled **out** of
  the read-set rather than assumed out: eligibility answers from rows and account state, and the residency,
  warmth and queue decisions read `get_settings()` later in the request, so a settings save invalidates
  nothing. The width is the accepted cost and it is measured: invalidation is on any column a row changes
  rather than on a list of eligibility's columns, because the same cached rows are what the door reads
  `max_concurrent` and `backoff_until` from, and a forgotten column with no clock to correct it is the bug
  this rule exists to prevent. That makes the periodic writers the warm-up rate — one refill per health
  beat, none per request. **A second worker's copy is bounded by a shared generation, and still never by a
  clock (#839, ruled by the maintainer 2026-12-14).** A write to a watched table bumps a single-row
  `cacheepoch` **inside its own transaction**, so the bump is published at the instant the write is and
  never before, and a rollback takes it back; every admission reads that row before it may use a cached
  entry, and a value it does not remember means every entry — fleet, grants, opt-outs, model rows — is
  dropped and re-read. Staleness is bounded to one admission, event-driven, and the read is one indexed
  row per admission whatever the worker count. The worker that wrote adopts the value at its own commit,
  which keeps the invalidation above as narrow as it was: a mismatch means *another* worker wrote. An
  absent row is read as "trust nothing" — every admission re-reads, because the alternative is an answer
  no invalidation can reach.
* **The candidate-side reads: SQLite is widened first, and the caching that remains stays
  event-driven (#542, ruled by the maintainer 2026-12-13).** The measured cost on the tunnel path
  is the read layer — eligibility, grants and verdicts re-read from SQLite on every request — but
  the ruling's read of the profile found the cost above SQLite, in the ORM machinery around each
  query, not in SQLite itself. So the sequence was ruled: first the configuration pass every pooled
  connection now carries (`cache_size` 8 MiB, `mmap_size` 64 MiB shared pages, `temp_store=MEMORY`),
  then event-driven caching of the candidate-side data for what remains — invalidated by the events
  the router already witnesses, the same generation-counter shape as the rule above, never by a
  clock. The ruled **must-stay-live list** bounds both halves, and is the reason half two is a
  decision rather than a refactor: the 1 h error-rate window and warm scores (#490), residency
  holds, leases and turn order (#446/#472/#480), queue state (#497/#513), and settings freshness
  (#432) are never cached views — a stale answer about who holds a machine is a correctness bug.
  Measured on the first half: a saturated ladder (3×8000 requests, c=192, zero-latency engines,
  cores pinned, fresh data dir and fresh registrations per row, #447's rig) moved router CPU per
  request from 3.94 ms to 3.99 ms and throughput 280.2 to 277.3 req/s — flat within noise, zero
  pool exhaustion on either side, which is itself the ruling's point: the PRAGMAs insure the SQLite
  layer against a ledger too large for the default 2 MiB page cache, and the lever itself was half
  two. Half two landed the next day, as #630: `proxy/admission_cache.py` holds detached copies
  of the fleet's `Server` rows, the caller's `ServerUser` grants, and the `ServerModel` rows for the
  model being asked — the model→server index and its advertised lists, which is the ruling's list —
  with the caller's blacklist added by #691, and empties the entries for a table whenever a write
  touches it (insert, delete, bulk statement, or a flush that actually changed a value). There is no
  TTL in it: an idle fleet keeps its read-set indefinitely, and another worker's view is bounded by
  a one-row epoch table read once per admission (#839), which is the same event-driven property
  across processes rather than a clock standing in for one. What keeps the ruled list out is
  structural rather than a comment — `tests/test_admission_cache_invalidation.py` fails the moment
  the module imports the warmth, queue, residency, window or settings code it must not read. The
  measurement the ruling still owes is its own named risk: that a cached candidate view dispatches to
  a machine which just dropped the model mid-swap, which is `scripts/loadtest batchsoak
  --pool-phase`'s shape (#363) and sits on #384's coalesced live window.
* **A conversation under a live residency claim is not evictable, and a taken identity may be resumed
  (#629, ruled by the maintainer 2026-12-13).** The conversation registry's two shrinkage rules — the
  `conv_ttl_s` idle window and its defensive ceiling — spare whatever the residency planner is still
  defending, because a claim that protects an identity nobody remembers protects nothing: the holder's
  next turn resumes cold, which is the exact waste the claim exists to prevent (it follows from #624's
  ruling that a claim is a thing that ends, not a status). The spare is a stay, not a TTL extension —
  the sweep after the claim lapses drops the conversation on the same idle rule — and the surplus past
  the ceiling is bounded by the claims themselves, since the planner holds at most one per
  machine-and-model pair. What the ceiling does take leaves a record of that chain's id, its turn, and
  the deepest hash it ended at, so the chain's next turn continues that identity rather than opening a
  new one at **turn 1 beside deep known prefix** — #442's self-contradictory row, and the reason a
  residency gate read a warm chain as having no standing. The resume key is that deepest hash and not
  the deepest shared block, which is what holds the ruling's edges: a mid-chain mutation and a sibling
  fork do not reproduce it, so #165 §2's rule that a rewritten history re-identifies as a new
  conversation stands untouched, and a record belongs to the owner that made it, so one caller's row
  cannot name another's conversation (#141). An identity that **expired** leaves no record, because the
  idle window is the instrument deciding its engine cache went with it: #442's two endings stay two
  behaviours, not two spellings of one. The claim is the planner's own hold rule answered over every
  pair — inside `conv_ttl_s`, at or above `conv_residency_floor_chars`, inside the horizon — not a second
  definition of it, and `routing_digest` prints what the ceilings cannot forget beside what they took.
  The ceiling **numbers** are deliberately untouched: #442 item 1's `at the cap` counters are read on the
  deployed build before any number moves, so this rule decides what happens when a number is bad rather
  than moving one.
* **A machine's stream-to-upstream lever is its owner's, and no engine family has it on (#434, ruled by
  the maintainer 2026-12-13).** Ruling 23210 put the lever on the server rather than on the router —
  *"i fear there is edge cases where this would be bad. So why don't we make it a server flag, and enable
  it by default for now"* — and 23215 settled what "by default" reaches: on for the engine families a
  probe measured, off for families nobody measured, with the per-server flag overriding the family's
  statement **both ways**. Three things there are rule and not tuning. **The column is nullable because
  the ruling has three answers, not two**: `NULL` is "the family's statement decides", which is what stops
  a freshly registered host from reaching the mechanism on its own, and a hand-back to `NULL` is a real
  edit rather than a no-op. **The direction is inherited from #439**: switching the lever on is the owner's act, and an
  operator or admin may switch it off — and the gate judges the **resolved** verdict, so handing a `NULL`
  back to a family a probe has switched on is refused exactly as `true` is, because what is refused is the
  outcome (a non-streamed request that starts going upstream as a stream), not the spelling of it. **A
  family's default is earned by a measurement** and stated beside the evidence that earned it (#329's rule
  that a claim names machine, version and date — `scripts/loadtest/streamprobe.py` sends one prompt three
  ways and prints that evidence sentence when a family passes); every family ships off today, because what
  23210 made the
  verification gate — the ledger's token counts surviving reassembly — has been measured on no engine yet,
  and two guard tests make a family switched on without that evidence a red run. What the ruling does not
  allow, and the reason the mechanism is a lever at all: a stream whose chunks do not add up to one body is
  **refused, not shortened** (§8), so the worst an unreadable engine costs this caller is one refusal
  instead of an answer with a clause quietly missing.
* **The router never asks whether a request fits the machine it is about to send it to (#573, ruled by
  the maintainer 2026-12-13).** Ruling 23319 is Option 4: the engine's own refusal is the answer, and a
  candidate walk keeps reading what it reads today — authorization, door and protocol, route surface,
  answered capability, residency, measured score — with no estimate of prompt size anywhere in it. The
  measured cost is accepted, not argued away: 29 turns of one conversation were refused in one day on
  `router.example` by `box-b` after crossing its 131,072-token window, while wider-window machines served
  that same conversation 144 times. Three things make the stance a rule rather than an omission. **The
  window is read in exactly one place, and it widens there**: residency's capacity decline
  (`_over_capacity`, #439) drops a hold over a prefix that cannot fit, because a conversation larger than
  the window has no warm prefix to defend — so that read releases machines, and has never taken one out of
  a candidate list. **The refusal keeps the engine's own wording**: an upstream 4xx is forwarded unchanged
  ([api.md §7](api.md)) and the row records its status, the machine that answered it, and
  `upstream_4xx` (§10) — which is what a revisit would be argued from, and the reason the ruling calls the
  ledger the compensating control. **Options 1–3 are parked, not rejected**: refuse when no candidate
  fits, route around the mismatch, and the pin rule that would stop a conversation re-anchoring on the
  too-small machine. The revisit starts from 23319, which records the estimate-risk argument (over-estimating
  costs a candidate for one turn, under-estimating lets one refusal through, which is today's status quo)
  and the re-anchoring loop, so neither has to be re-derived. #193's follow-up — that `context_length`
  plays no role in routing — is discharged by this ruling rather than by a build, and a context-fit filter
  added to eligibility or ordering is a reversal of it. Proof: `tests/test_design_context_fit.py`.
* **A thinking level is the engine's to accept or refuse, never the router's to judge (#504, ruled by the
  maintainer 2026-12-13).** Ruling 23312 is Option 1 — *"I think 1 for now as it is safest"*: the router
  stores the level an operator pinned, injects it into the requests that left the field unset
  ([api.md's](api.md) fill-missing-only rule), and relays what the engine answers — including the engine's
  own `unknown reasoning effort 'default': use none, low, medium or high`, which is how **every** request
  through `apoc` failed once `default` was pinned on a Strata box whose template takes four other
  spellings. That refusal is an engine answer reaching a caller, and the ruling keeps it that way. Three
  things make the stance a rule rather than a missing validation. **The router checks the channel, never
  the value**: a request carrying `reasoning_effort` requires the `reasoning` capability, so a machine that
  has answered `reasoning: false` refuses it (#64's door, which passes an unknown and refuses an explicit
  `false`, guarded by `tests/test_client_config.py::test_a_model_this_router_would_refuse_for_thinking_offers_no_menu`),
  while a level spelled outside every list the router holds is forwarded to the one thing that has ever
  read a chat template. **The cost stays countable**: the engine's 4xx is relayed in the engine's own words
  with no pin and no verdict, and the row keeps its status, the machine, and `upstream_4xx` (§10) — the
  same instrument #573's ruling above calls the compensating control, and the reason this ruling can afford
  to build nothing. **#502's level list is a menu, not a gate**: what the blob stores is what a client is
  offered (#503's picker) and `declared` beating `engine-read` decides who is *quoted*, not what may be
  *sent*. Options 2 and 3 are parked rather than rejected — validate the value when the form saves it, and
  refuse at dispatch on engine-read evidence — and the objection is recorded with them, because the measured
  box's own template defaults to `xhigh`, a level its own error sentence does not name: either list can be
  wrong about the engine it was read from, and a form's answer is a snapshot of a template that gets
  rewritten. A revisit starts from 23312, and a router that refuses, drops, or rewrites a level on the
  strength of what it knows is a reversal of this. Proof: `tests/test_reasoning_effort_authority.py`.

* **A mid-stream reasoning-control door is a deliberate non-surface (#980, ruled by the maintainer
  2026-12-23).** A call such as `reasoning_end` addresses one in-flight decoding attempt on one machine,
  while this router's queue is fleet-wide (#393), a conversation can be displaced (#513), and a stream
  can be reassembled from a different host than it started on (#434). A control door would need a rule
  for which attempt it interrupts, and "the one you think is running" is exactly what the router cannot
  promise. A caller that wants thinking cut short sends a lower `reasoning_effort` on the next request or
  cancels the stream.

The five objectives every decision above trades off (maintainer, 2026-11-02), ranked as *what is being
minimised*, not as a priority order: re-prefill from conversation pinning; prefill thrash between
conversations; model-load thrash (a load dwarfs generation, so a machine that swaps constantly is not
fast in real terms); tokens per second while generating; time spent in queue. Churn is expected and
bounded by cooldowns and metrics, not banned. "A large queue" has no fixed definition — it is tuned by
measurement, not declared.

## 12. Approved, and not built

Nothing here is current behaviour; it exists so an approval is not mistaken for a mechanism.

* **#315 shared backlog:** built (§6: one fleet queue, ladder, cross-machine award). Two residues remain.
  A machine dying mid-wait is still terminal for a waiter whose last allowed machine it is; since
  #406 a status flip to degraded/offline or a disable releases waiters with **no other live machine**
  immediately, while a waiter with a live alternative keeps waiting for #497's award. Mid-wait
  re-route of a waiter whose machine died remains open with its ledger question (#133/#341). The
  award's re-home does re-ask #333's swap guard since #499 (dispatch-side, not `_may_award`, so held
  waiters keep their #352 place and are non-displaceable). Startability remains a shadow, not a
  dispatch decision (#393's increment 2 is on hold, ruled 2026-12-20).
* **SPEC-R1 built — per-machine wait cap retired.** `queue_per_server_factor` no longer gates
  admission; `queue_global_depth` and `queue_per_key_depth` are the bounds. `queued` remains a drain
  fact for #362/#344/#314. A stored `queue_per_server_factor` row is read at boot, logged
  `setting_retired`, and dropped; writing it is refused. The third candidate bound (per model) was
  **declined** by #648 ruling A: no bound, unit, or setting exists; the guard's per-model read is
  monitoring only.
* **SPEC-F4 built — full-queue displacement.** `queue_displacement_enabled` (`true`) lets a strictly
  higher-ranked arrival take the lowest-ranked waiter's place, sending that waiter to the tail with
  its patience deadline intact. Nothing in flight is interrupted (SPEC-Q4); victims exclude held
  waiters on that machine (SPEC-F2), same-rung waiters (arrival stays fair), and the per-key bound;
  same-rung and per-key rules are not displacement candidates. A displacement releases no depth
  credit, so `global_queued()` may exceed `queue_global_depth` by the displaced count. Counts are in
  §10 and checked by `queue_guard.py` SPEC-F4.
* **#393's old award order is superseded** by SPEC-P1's one-rung ladder (§6); `fleet_wide_queue_enabled`
  is retired at boot like `queue_per_server_factor` (stored row logged and dropped, writing refused).
* **#312/#313 replication:** reactive second copy on a saturated machine approved; idle-time pre-warm
  is built (#334, §7). Two resident copies still require #98/#255 evidence and are not built.
* **Explicit load call** for engines that do not load on request: not built. LM Studio's cold-probe
  `400 "No models loaded"` stays inconclusive (#103); a control endpoint would need live confirmation
  because a wrong call can evict the resident model.
* **#165/#439 residency planner acts, off by default.** With `conv_residency_enabled` and the
  server's `residency_enabled` both on, a conversation at/above `conv_residency_floor_chars` keeps
  its (server, model) pair, and a different conversation waits while standing in that machine's queue
  (#473), never occupying an engine slot. With either switch off, dispatch matches the shadow build.
  Since #535 the same switch also aims §5's order with no wait. The acting wait is rebuilt around
  current facts:
  - **In flight, protected.** The resident's running turn is never cut off. Since #896 a residency
    claim reserves the **slot its conversation is warm on**, not the machine's capacity: an arrival
    with another free slot is served (`spare-slot`), no floor/capacity/price question asked. The
    resident's slot counts whether generating or not, so a one-slot box behaves as before; an N-slot
    box serves N conversations. A single-prefix-across-slots engine is not defended against (ruling:
    the engine's problem). A hold in progress is released when a spare slot frees, named nothing on
    the row except a ceiling.
  - **Finished, then grace.** `conv_residency_grace_s` (`10`) keeps the pair through a think gap;
    past it the claim is spent (`grace-elapsed`). When the finished claim belongs to the machine's
    own owner and the arrival is another account, `conv_residency_owner_grace_s` (`30`, #714) applies,
    the longer of the two settings.
  - **Ownership is bounded by a slice.** A run ends when `conv_residency_window_s` (`60`) **and**
    `conv_residency_min_replies` (`3`) are both spent (#664's AND; #480's reply cap retired). Past
    the boundary arrivals are refused the hold (`window-elapsed`), queue behind the in-flight turn
    and ahead of the owner's next turn; an in-flight turn is not cut off. The reply floor holds a
    short run open; at floor `0` the clock alone yields. Replies count every turn that reached the
    engine, served or not. `residency_pair_waiters` is descriptive only; contention no longer ends a
    run (#664 reversed #446; `pair-contended` and `turns-elapsed` are legacy vocabulary).
  - **Owner's own arrival at the boundary (#624 Option A).** If the owner's run has spent window and
    reply floor and another conversation is waiting for the pair, the claim is deregistered
    (`claim-expired`), the arrival joins the queue instead of taking a free slot out of order, and the
    pair goes to the longest waiter. With nobody waiting the continuation is waved through; nothing
    shortens a run, and the ladder/capability gates above it are untouched. A re-entering run is a
    fresh claim.
  - **Caller re-asks in slices**; the row records spent, not proposed. A turn that never reports
    completion expires after the hold cap (`cap-spent`), so a machine cannot become unclaimable.
    `conv_residency_deficit_turns` no longer feeds acting; it shapes only the shadow and #344's
    eviction window.
  - **Owner-protection bounds (#570/#632/#714).** Across account boundaries only:
    `conv_residency_borrower_cap_s` (`20`) caps total time another account's warm claim may keep the
    owner out (cumulative over the caller's holds; then the owner queues behind the turn, ahead of
    borrower's next turn); `conv_residency_owner_grace_s` (`30`) lengthens the owner's think gap.
    Both read #569/#765 holder/caller relations as `is True`/`is False`, never account ids; an
    unattributable pair gets the pre-rule answer. A longer grace is still bounded by
    `conv_residency_hold_cap_s`.
  - **Per-server switch, measured.** Interleaving cost ~10 ms/1k chars on a non-retaining box
    (#438) versus a 1.97× interruption penalty on a retaining box, so the switch is per server.
    `GET /admin/api/v1/analytics/thrash` and `python -m scripts.thrash_report` show enforcement beside
    shadow. `conv_residency_enforce_ratio` defaults `0` (eligibility alone decides; positive
    reinstates the price gate). The currency for a hold is engine work (#610): waiting is the bound,
    never the denominator. Re-basing the acting gate/card onto engine work remains #610's open half,
    and per-engine pricing remains #438 for the benchmark pass.
* **#352 flip shadow and #344 eviction shadow** are measurement-only; defaults on, routing identical
  either way.
* **#381 rotation lease:** the Phase 1 shadow records (§7) and dispatches nothing; the acting ceiling
  is `model_lease_s` in `routing/warmth.py` (#478), needing no switch. Whether a measured figure may
  move the authored 180 s is #414, open.
* **#331** — guard on a tunnel agent's `ENGINE_URL`: parked by #289's answer.

## 13. Knobs on this path

Every knob the routing path reads, with its current default. `docs/settings.md` owns the full
reference — environment variable, bounds, and meaning — and the Settings page's cards come from
`settings_catalog.py`, so this table is an index, not a second source.

| Knob | Default | Where it acts |
| --- | --- | --- |
| `allow_anonymous_access` | `false` | §3 — whether a keyless caller is admitted at all (#208) |
| `anonymous_max_request_body_bytes` | `1048576` | §3 — the body cap on that caller |
| `max_request_body_bytes` | `67108864` | §3 — the cap on a credentialed one |
| `rate_limit_per_key_per_min` | `0` | §3 — per key; 0 is off |
| `rate_limit_per_ip_unauth_per_min` | `60` | §3 — per address before authentication |
| `rate_limit_per_ip_per_min` | `0` | §3 — per address after authentication; off |
| `realtime_max_sessions_per_key` | `8` | §6 — sockets held without being requests (#270) |
| `realtime_max_sessions_per_ip` | `0` | §6 — off |
| `realtime_max_queued_events` | `32` | §6 — the turn backlog |
| `queue_global_depth` | `256` | §6 — a fleet-wide refusal cap, not a shared queue (#315); since #513 it is also the bound at which rank decides *whose* place an arrival takes (SPEC-F4) |
| `queue_displacement_enabled` | `true` | §6 — at that bound, an arrival that outranks the weakest waiter on its line takes their place and that waiter goes to the back rather than being refused (#513, SPEC-F4); off restores the flat refusal, and stops writing the counts too |
| `queue_per_key_depth` | `8` | §6 — how many requests **one credential** may have waiting at once (#342); `0` = off, and `ClientKey.waiting_bound` names one key's exception |
| `queue_wait_timeout_s` | `600` | §6 — the wait a `504 queue_timeout` answers, and #362's hint ceiling. Raised from `60` by #409: the caller owns its own patience, so this is the backstop, and queue depth is what protects the router. |
| `request_timeout_s` | `3600` | §6 — one ceiling over a request's **whole** life: its queue wait, its residency hold, #104's pause and every attempt's wait for a response head. It is what `queue_wait_timeout_s` never was, because that window bounds only the queue half and the attempt half had no bound against it (#616, SPEC-Q5). Spent, the answer is `504 request_timeout` with no `Retry-After`, and it is never a truncation of an answer that has begun. |
| `family_affinity_max_wait_s` | `30` | §6 — #154's starvation bound |
| `cancel_queued_on_disconnect` | `true` | §8 — #169's queue watch |
| `cancel_inflight_on_disconnect` | `true` | §8 — #322's watch over the **dispatched engine call**; not the warm gate's wait, whose abandoned row #361 classifies as `client_cancelled` (#360 asked whether that wait should be watched, and was closed as superseded 2026-11-18) |
| `client_disconnect_poll_s` | `0.25` | §8 — the one cadence both watches share |
| `backlog_shadow_enabled` | `true` | §6 — #315's shared-backlog counterfactual, record-only |
| `warm_wait_shadow_enabled` | `true` | §5/§10 — #475: what §5's startability order gave up on a machine already warm, record-only |
| `score_w_tps` | `0.35` | §5 |
| `score_w_lat` | `0.2` | §5 |
| `score_w_err` | `0.15` | §5 |
| `score_w_load` | `0.2` | §5 |
| `score_w_node` | `0.1` | §5 |
| `node_fast_tps_threshold` | `50` | §5 — what counts as a fast node |
| `pin_ttl_s` | `600` | §5 — the pin preference (#122) |
| `response_state_ttl_s` | `3600` | §5 — how long a hard `previous_response_id` route lives |
| `last_used_model_ttl_s` | `300` | §3 — boot-only; the profile's resident-model preference (#82) |
| `conv_telemetry_enabled` | `true` | §10 — #165 Phase 1's instrument |
| `conv_block_chars` | `4096` | §10 — the prefix block size the instrument counts |
| `conv_ttl_s` | `1800` | §10 — how long a conversation identity lives, and §11 — since #629 not while a residency claim is defending it |
| `conv_shadow_enabled` | `false` | §10/#12 — Phase 2b's residency counterfactual |
| `conv_residency_enabled` | `false` | §12 — #439: lets residency act — the hold, and since #535 also the aim in §5 — and only on a server whose own `residency_enabled` is on too |
| `conv_residency_floor_chars` | `32768` | §12 — the residency floor: the shadow applies it, enforcement acts on it |
| `conv_residency_window_s` | `60` | §12 — how long one conversation may own a machine for, and since #664 the only upper bound on that run; enforced against an owner whose turn is still running (#446). The shadow still reads it as #165 §3's base |
| `conv_residency_min_replies` | `3` | §12 — #480: the fewest replies a run is given before its clock may end it, and since #664 the only reply figure in the rule — the run ends at the window **and** this floor, both spent. Where the clock has fired under it the arrival waits the owner's turn or grace, never the cap. `0` yields on the clock alone |
| `conv_residency_grace_s` | `10` | §12 — #441: how long a finished conversation keeps its claim while it thinks between calls |
| `conv_residency_owner_grace_s` | `30` | §12 — #714, #570's second ruled clause: the same think-gap when the finished claim belongs to **the machine's own owner** and the arrival is a different account, so the owner's prefill is not the first thing a stranger's late arrival re-prefills. The owner's gap is the longer of the two, so it can only lengthen, and 0 leaves owner and guest on one gap as before the rule |
| `conv_residency_deficit_turns` | `3` | §12 — since #441 shapes only the shadow's horizon and #344's eviction window, not a real wait |
| `conv_residency_hold_cap_s` | `300` | §12 — the starvation floor on a real wait once enforcement is on |
| `conv_residency_borrower_cap_s` | `20` | §12 — #632, #570's ruled owner clause: the one residency bound that asks who is waiting, and it only ever caps. The most total time another account's warm claim may keep a machine's **own owner** out of it, counted over that caller's cumulative holds; 0 turns it off |
| `conv_residency_enforce_ratio` | `0` | §12 — #439: 0 means eligibility alone decides; positive reinstates #165 §12's price gate |
| `conv_residency_credit_turns` | `1` | §12 — #439: how many re-prefills one hold is credited with |
| `conv_prefill_ms_per_kchar` | `250` | §10/#12 — the price both shadows rebuild a prompt at, and what enforcement prices a hold against. #438 measured one global value cannot be right across a fleet |
| `pin_flip_shadow_enabled` | `true` | §10 — #352's displacement verdict, record-only |
| `pin_flip_cooldown_s` | `90` | §5 — #643: the window that refuses to move a client twice, and holds the pin where it is while it runs |
| `chain_shadow_enabled` | `true` | §5/§10 — #355: what a conversation turn's own body carried, record-only. Triggered by a caller-declared `previous_response_id`, and since #633 by any turn the router identifies a conversation on (any prefix-hash conversation), whose holder is inferred rather than declared |
| `chain_rehome_enabled` | `true` | §5/§10 — #355's acting half: a chained turn whose holder cannot serve it at all continues elsewhere when its body carries the conversation; off restores the hard route and its 503 |
| `model_evict_shadow_enabled` | `true` | §10 — #344's eviction verdict, record-only |
| `warm_guard_enabled` | `true` | §7 — the gate, its cooldowns, its swap memories |
| `warm_state_cache_s` | `2` | §7 — Tier 1's read freshness, and the load-wait poll cadence |
| `warm_valid_s` | `120` | §7 — how long a proven-warm model is trusted |
| `warm_probe_timeout_s` | `180` | §7 — the probe, which on a JIT engine *is* the load |
| `warm_probe_wait_s` | `45` | §7 — the engine-wide single-swap gate's bound (#180) |
| `warm_wait_timeout_s` | `120` | §7 — how long a reported load is waited out (#312) |
| `warm_cooldown_s` | `30` | §7 — a failed probe, and #312's load-failure memory |
| `warm_busy_cooldown_s` | `3` | §7 — the mid-swap signature (#181) |
| `warm_instant_failure_ms` | `150` | §7 — what separates a swap signature from a failed load |
| `model_swap_cooldown_s` | `60` | §7 — #333's ping-pong hold |
| `model_swap_cooldown_window_s` | `300` | §7 — #333's rate window |
| `model_swap_cooldown_max_swaps` | `12` | §7 — #333's router-caused swaps per window, now the pathological-churn backstop (#400); `0` turns the cap off (#407) |
| `model_lease_idle_release_s` | `60` | §7 — the idle grace before a resident model is yielded; `0` off (#400, renamed by #478) |
| `model_lease_s` | `180` | §7 — how long a loaded model is loaded *for*: the bound the grace never had (#478); `0` leaves the grace as the only bound |
| `lease_shadow_enabled` | `true` | §7 — #381 Phase 1's rotation-lease verdict, record-only, and the only shadow that defaults on: the intervals a future ceiling is chosen from have to be produced by the fleet that is running, not by an operator who remembered to click (§12) |
| `warm_wait_enforce_enabled` | `false` | §7 — #381: #475's start-vs-wait figure, promoted by ruling to decide whether a rotation-cooldown hold passes this machine over or keeps it and queues the request on it. Off, and the defer is clocks-only exactly as it has always been |
| `prewarm_enabled` | `false` | §7 — off until an operator asks (#334) |
| `prewarm_interval_s` | `30` | §7 — the cadence |
| `prewarm_window_s` | `3600` | §7 — the demand window |
| `prewarm_max_warm_ms` | `30000` | §7 — the price cap above which a machine is left alone |
| `benchmark_prompt_chars` | `4000` | §7 — the fixed prompt size #413 measures prefill against |
| `benchmark_output_tokens` | `64` | §7 — the fixed output size a decode rate is measured at (#413) |
| `benchmark_max_runs_per_day` | `4` | §7 — presses one machine may take per rolling day; `0` off (#413) |
| `failover_backoff_s` | `0.25` | §8 — the pause before the next candidate (#104) |
| `health_check_interval_s` | `60` | §8 — the probe cadence, and #289's standing address check |
| `health_failure_threshold` | `3` | §8 — failures that mark a server degraded (#121) |
| `keepalive_interval_s` | `15` | §8 — tunnel keepalive |
| `upstream_connect_timeout` | `5` | §8 |
| `upstream_read_timeout` | `300` | §8 — the patience #321 measured against |
| `tunnel_head_timeout_s` | `300` | §8 — how long a tunneled request waits for its first byte (#432) |
| `max_response_body_bytes` | `67108864` | §8 — boot-only (#266); the buffered-answer cap |
| `backoff_base_s` | `1` | §4 — boot-only; the doubling `Retry-After` on an offline host (#32) |
| `backoff_max_s` | `300` | §4 — boot-only; its ceiling |

## 14. Changing this file

* **Routing behaviour moves ⇒ this file is rewritten in the same commit** as the change, and #309 gets a
  log entry naming what changed, which knob or module moved, what it costs, what measures the effect, and
  the commit. One ticket per commit still holds: the commit names its implementation ticket, never #309.
* **A disagreement between this file and the code** is a bug in one of them. Say which, with evidence, in
  its own ticket — do not quietly reword either.
* **A reversal** needs the maintainer. `docs/development.md`'s release procedure carries the same step,
  because a release is the moment an operator reads this file.
* **Prose stays a human read.** `tests/test_docs_currency.py` checks that the file exists with these
  headings, that every knob it names exists and carries its live default, and that no key it names is
  one the catalogue lacks. Whether the *description* of a guard is right is yours.

## 15. Reading list

`docs/api.md` (§7's refusal table, and the prose blocks on startability, warm-gate windows, swap
cooldowns, pre-warm, disconnect) · `docs/admin-api.md` §4.4b (single-model mode), §4.4e (the route
matrix), §4.6 (health marking), Analytics (§`queue`, §`flips`) · `docs/settings.md` ·
`docs/security.md` (the posture keys) · `docs/development.md` (§ *Where each concern lives*, §
Documentation currency) · [`docs/routing-principles.md`](routing-principles.md) (the ruled wording, one
entry per decision) and [`docs/routing-spec.md`](routing-spec.md) (its status, proof and what a live fleet
measured against it) · **#309** — the decision history for everything above.
