# Routing, queueing and prioritisation — the current state

**What the routing, queueing and prioritisation do today**, in the order a request travels them.
Written from the shipped tree, not from a design document: everything below is what the code at this
commit does. Nothing here is history.

#309 is the **decision history** — a dated, append-only log of every change to this behaviour, what it
cost, and which measurement showed the effect. Read this file to know what the router does; read
#309's comments to know why it came to do that, and to see a rule that has been reversed. Changing
routing without reading §11 first is how a change silently undoes a decision the maintainer made.

Other documents own surfaces this one touches, and none of them is restated here:

| | |
| --- | --- |
| [`docs/api.md`](api.md) | The **caller-visible** surface: endpoints, request bodies, the refusal table, `Retry-After` shapes, realtime protocol. What a client codes against. |
| [`docs/settings.md`](settings.md) | Every settings key, its environment variable, and its full meaning. §13 lists only the knobs this path reads and their defaults. |
| [`docs/admin-api.md`](admin-api.md) §4.4e | The route matrix as an operator reads it: the server card, REST, MCP. |
| [`docs/routing-principles.md`](routing-principles.md) + [`docs/routing-spec.md`](routing-spec.md) | The **design contract**: what was ruled, in the maintainer's words, and whether the code matches it. §11's bullets carry those `SPEC-*` ids; this file stays what happens today. |

## 1. What this file is, and what it is not

* **Current state only.** A section that describes something not built is wrong, and §12 exists so an
  approved-but-unshipped idea is *labelled* rather than quietly merged into the description.
* **Derived from code.** Each section names the module that implements it. If the two disagree, the
  code is the bug and the disagreement gets its own ticket.
* **Rewritten when behaviour moves**, in the same commit as that change (§14). Its currency is
  machine-checked in `tests/test_docs_currency.py`: the headings, and every knob it names with its
  live default.
* **Not the tuning guide.** §13 is an index of defaults; the reasoning behind a default belongs in
  #309's log entry for the ticket that moved it.

## 2. The words the router uses about what it knows

Three vocabularies carry every routing decision, and they are deliberately separate — one question
each. A fourth, availability, is a row state rather than a verdict.

| Question | Answers | Where it comes from |
| --- | --- | --- |
| **Does this engine mount this route?** | `supported` / `unsupported` / `unmeasured` | The route matrix: the engine's own probe answer (`origin-answer`), this router's shipped family-and-version table (`known-by-version`). `native-read` is a third name in this vocabulary that **nothing produces yet** (#317's tier-1 inference). |
| **Can this model do what this request asks?** | `true` / `false` / *unreported* | The operator's capability tags first, then what the engine answered for that door, then the engine family's floor (#64). |
| **Is this model resident right now?** | `ready` / `loading` / `unloaded` | The engine's own load-state endpoint where it publishes one (LM Studio, Ollama — #103 Tier 1, #227), else the warm gate's probe. |
| **Is this server usable for this caller?** | live / not live | Enabled, owner active (#292), tunnel connected or not marked degraded (#121). |

The rule that ties them together, and the reason the words are spelled once in
`proxy/route_matrix.py` and `models.py` instead of at each call site:

* **`unmeasured` is inert.** An engine the battery could not read, or an engine family the shipped
  table has not measured, is dispatched exactly as it was before any of this existed (#239, #66).
  An unknown is never read as a refusal.
* **A `false` capability excludes; an unreported capability is kept** and ranked last, because
  dropping silent rows would refuse every model on an engine that reports nothing (oMLX) (#64).
* **A verdict's *source* decides its authority, not its verdict word** (#330). Only `origin-answer`
  and `known-by-version` may take a host out of candidacy. A `native-read` inference — if anything
  ever writes it — may cancel a probe and may rank a candidate, never exclude a host or skip a load
  (#317's tier rule, which #330 kept). A source this build does not name proves nothing.
* **A live answer outranks stored knowledge.** A route that has answered on a real request in this
  process is a candidate again even while the stored column still says absent (#233's memory), so a
  mis-probe or a wrong shipped claim costs a host nothing beyond one answered request.

## 3. Credential, limits, and door

A client key resolves to a principal. A keyless caller is admitted only when `allow_anonymous_access`
is on (default off, #208), and is then held to `anonymous_max_request_body_bytes` (`1048576`) instead
of `max_request_body_bytes` (`67108864`), sees no virtual models, and queues below every
credentialed request (§9).

Token-bucket rate limits are counted where the credential is authenticated: per key
(`rate_limit_per_key_per_min`, 0 = off), per source address for unauthenticated or unresolvable
credentials (`rate_limit_per_ip_unauth_per_min`, `60` — charged *before* the database lookup a bad
credential triggers, #290's shape), and optionally per address after authentication
(`rate_limit_per_ip_per_min`, off). A capped caller gets `429` + `Retry-After`. Counts are per router
process. "Source address" is the one value `net.client_ip` resolves: the TCP peer, unless that peer is a
proxy listed in `trusted_proxy_cidrs`, in which case the forwarded chain is read from the right (#443) —
so an operator who names no proxy is counting the proxy's address for every caller behind it, and a
caller who forges the header is still charged to its own peer.

The wire decides the door: `/v1/chat/completions`, `/v1/completions`, `/v1/responses`,
`/v1/messages` (including `/v1/messages/count_tokens`), `/v1/embeddings`, images, audio, realtime. A
server is a candidate only if it speaks that dialect (#192): a cross-protocol request answers `404`
like a genuinely unknown model, because there is no route for it here either.

A model id may name a machine (`<server>/<model>`) or a shared profile (`<user>/<profile>`); a bare
id resolves across every authorized server offering it, and falls back to a uniquely-named profile.
The prefix folds (#797) — `box-d/llama` is the machine advertised as `Box-D`, and `ALICE/Fast` the
pool offered as `alice/fast` — with an exact spelling winning whenever anything matches exactly, so an
id copied from `GET /v1/models` is never re-routed; the half after the first slash is the engine's
identifier and is compared byte-for-byte. A leading slash is stripped only as a last-chance fallback
(#981): the exact string is tried first, a literal row named `/something` is never moved, interior
doubled slashes are untouched, and the normalised spelling is what conversation identity and pins use.
The 404 for a leading-slash miss names the stripped spelling as `did you mean '...'?`.
A virtual model is an ordered pool plus a strategy — `any` (least-loaded, warm first), `preferred_order` (pool
order, the admin's ranking), `fastest` (highest EWMA tokens/sec, warm first), `custom` (pool order) —
and its pool is ordered by `routing/virtual.py`, which **ignores the score weights of §5**. Where a
server has a fresh last-used-model signal for that pool (`last_used_model_ttl_s`, `300`, boot-only),
that model is offered instead of the pool's first entry, because it is known resident (#82).

Inside `any` and `fastest` the order is **capability, reachability, warmth, then the strategy's own
measure** (free slots, or EWMA throughput), with cost and server id as tie-breakers. Reachability is
#556's addition and means: a machine the router is currently avoiding goes behind every candidate it is
not. Nothing else in the key can express "not answering": headroom measures slots (a dead engine frees
its slot in a tenth of a second, so the corpse looked the *least* loaded thing in the pool), warmth
reads a stored verdict that survived the outage because nothing had disproved it, and throughput carries
a pre-outage EWMA that a failed attempt never clears. It sits below the capability tier, which is a fact
about the endpoint surface, and above warmth, because a residency claim about a machine that is not
answering is a claim it cannot honour.

`preferred_order` and `custom` apply the same step-over (#557, ruling option B) and add nothing else: **the owner's
order decides who is tried first among the machines the router currently believes can answer.** The sort
is stable, so every believed-in member keeps the place eligibility handed it and the stepped-over ones
keep their own order behind them; a pool that is unreachable all the way down comes back untouched,
because then the owner's ranking is the only ranking there is and dropping a candidate would strand
traffic the least-bad machine could have served. What this reads is `routing/reachability.py`, the same
one reading `any`/`fastest` use — #32's window or a dispatch-path trip. It is not a verdict on the
owner's judgement for the **backoff** half: that machine still ranks and its own traffic is its probe.
The **trip** half is a hard dispatch exclusion since #1111 (below), sole candidate included, so a pool
that is tripped all the way down is refused with `503 model_unavailable` rather than tried.

What this does **not** read is a status, and that is deliberate. The health loop's `degraded` mark —
which #553 made routing-consequential for both connect modes — already removes the machine from
eligibility (§4), so no ordering ever sees it to step over. A **direct** row that says `offline` does
arrive here, because eligibility keeps it on purpose: `offline` is that column's default, so a machine
the router has never probed looks exactly like a machine that has stopped answering, and #32's design is
to try it and let real traffic find out. The belief the ordering acts on is therefore the *window* the
health cycle opens when it decides to stop asking — which is why an `offline` machine whose window has
closed is back at the top of its owner's order, taking the probe it needs to recover.

Two facts make a machine avoided (`routing/reachability.py`), and both are things the router wrote
rather than judgements layered on top of its own measurements:

* **`backoff`** — #32's offline-backoff window, opened by the **health cycle** after a failed probe (or
  a cycle that could not probe at all) and closed by the first success. 35242a2 shipped this half.
* **`trip`** — three consecutive **counted** engine-side failures on the dispatch path (§7's fault: a
  transport error, an upstream 5xx, a stream that died — not an upstream 4xx, which is recorded with
  `count=False` because the client's payload is not the machine being broken). This half exists because
  the health cycle does not always make a probe failure soon enough: a machine that answers
  `GET /v1/models` and fails every inference request is *healthy by probe and useless by traffic*, so
  #32's window never opened, the badge stayed `online`, and `any` ranked it first on every request
  because its slot freed itself immediately. That is #556's measured hour — 205 dispatches at one
  machine, 150 failures, first choice on each, and no admission refusal naming it.

A trip holds for 30 s and doubles on each subsequent trip up to 300 s, matching #32's
`backoff_max_s` default; the hold escalates **per trip that opens**, not per failure, so a burst cannot
sentence a machine in seven requests. Under **#1111** (amending #556's rank-last wording) the trip is a
**hard dispatch exclusion**: an open trip gets no slot and no engine attempt, sole candidate included;
other candidates are still walked and served. A request left with only tripped candidates is refused
fast with `503 model_unavailable`, `Retry-After` set to the soonest remaining trip, and admission note
`<server_id>:tripped` (null-server refusal row, no attempt row). A counted success **or a successful
discovery/health probe** clears the trip; an expired hold admits the machine again without waiting for
a success, and the first request after expiry is the re-test. The threshold and the two timings are
module constants in `routing/metrics.py`, not settings: this is a heuristic with no measured optimum,
and a settings key implies an operator who knows which way to turn it.

The same fact also stops the load measures crediting a machine being avoided with free slots — neither
`virtual.py`'s headroom nor `scoring.py`'s weighted load term counts room on a candidate that is failing
attempts. In `order_pool` the effect is invisible (the reachability tier already sorted it last); in
`rank_candidates`, where a direct model id walks and load is a weighted term rather than a tier, it is
the whole difference between a request that tries the corpse first and one that does not.

## 4. Eligibility — who may serve this request

`proxy/eligibility.py::candidates_for_model` builds the candidate list, and the order of its checks is
part of the behaviour: a host ruled out by an earlier rule never reaches a later one.

1. **Authorization** (§6.5, #141, #208): share scope and privacy mode decide which servers a key may
   use at all. The list this rule produces is the envelope every later step selects from, including
   the expansion of a virtual model: a pool's entries choose *which models* are asked for inside the
   envelope, never which machines join it, so a private key naming a pool of somebody else's models is
   refused rather than routed (#712, §11). #691's blacklist filters inside the same envelope rather
   than widening or replacing it: the caller's own opt-out — one server, or one account's whole
   fleet, present and future — is evaluated after the private-key confinement, so the two compose
   rather than compete, and a server that is both unshared and blacklisted is recorded as
   `not_shared` because the envelope's answer comes first. A #693 sharing **schedule** narrows the same
   envelope in the other direction — it says *when* the machine is offered, not to whom — so it is tested
   here rather than as a later step: an out-of-window host is absent from the candidate list and from the
   model listing exactly as an unshared one is, and the refusal is the door's existing `not_shared`, with
   no code of its own (ruling 24662 ¶3, so a window leaks nothing to a caller). It gates other accounts
   only: the machine's own account routes to it whatever its windows say, and the cache this step reads
   carries no clock, so a schedule is re-evaluated per request and an edit lands immediately.
2. **Liveness**, in this order: **owner parked** (#292 — a deactivated or tombstoned account's servers
   serve nothing, whatever the row looks like), then **manually disabled** (#33), then the tunnel
   connection **and** the degraded mark (#121, #556: the mark disqualifies a tunnel server too, because
   the health loop probes through a live tunnel and is what catches an engine down behind one). The
   order matters for the refusal: a parked owner's host
   produces `owner_disabled` (403, no `Retry-After`, only an administrator can change it), not a
   retryable `model_unavailable`. A model with at least one genuinely retryable host still answers 503.
   The tunnel gate is the **connection** alone: what an agent reports about its own build never decides
   anything here (#626) — the host writes that value about itself, so it is shown on the server card and
   read by no routing or admission code, and a machine running a build nobody has seen routes exactly
   like one running the newest. The guard is `tests/test_agent_build_report.py`.
3. **A row for that model id exists** on the server.
4. **Availability mode** (#99): `disabled` makes a server advertise nothing; allow-list and
   block-list filter ids. A blocked id is `404`, not `503`.
5. **Capability demand** (#64): a host that answers `false` to a flag this request needs is not a
   candidate for it. When every host of an otherwise-resolvable model refuses, the router answers its
   own `400 capability_not_supported` — attributable in the ledger with no `server_id`, because it is
   the router's decision, and naming the capability an engine's opaque "unsupported task type" never
   does.
6. **Route knowledge** (#327, #330): a host whose stored verdict says this surface is absent, from a
   **trusted source**, is dropped from candidacy. This is where #311's narrow pass-over used to live;
   since #327 the host is not a candidate at all, so the request goes to a machine that mounts the
   route instead of being dispatched onto one that cannot answer it. Three exclusions are deliberate
   non-exclusions: `unmeasured`, a `native-read` inference, and a path outside the battery's registry
   (the chat floor, `/v1/messages`, realtime have no rows and so prove nothing). #319 keeps an
   unkeyed probe trustworthy — an engine reachable without a credential *is* the engine the router
   routes to — and the battery's own discipline is that the word must be `unsupported` and the
   route's `404` must agree with the control path (#310).
   **A caller who named the machine is exempt** (`<server>/<model>`): that caller asked for a host,
   not for a host that supports a surface. A profile member carrying a `server/` prefix is the
   profile owner's choice and is *not* exempt.
7. **Sorting**: capability penalty first (a host that reported the flag beats one that stayed
   silent), then warmth, then server id.

When the list comes back empty, the refusal is chosen in this precedence, because "retrying is
honest" outranks "retrying is pointless", which outranks "nothing to do with you":
`503 model_unavailable` (+ `Retry-After` from the offline backoff, #32; or from the soonest open engine
trip, #1111, with `tripped` in the admission note) → `403 owner_disabled` when
every host is parked → `400 capability_not_supported` → `404 endpoint_not_supported`, naming which
hosts were ruled out and by which kind of verdict (#330: a probe finding and a shipped table claim
need the same fix but describe different facts) → `404 model_not_found`.
The two capacity refusals describe the caller's own view in their sentence — whether anything in it is
online, and for a private key that the key is the restriction — and never mention a machine the caller
may not use (#699; wording in [`docs/api.md`](api.md) §4).

Servers taken out of rotation by a policy guard are invisible at step 2 as disabled rows
(#277's private-address guard at save time, **#289**'s standing address check on the health cadence,
which disables a host under its own guard cause and leaves it until a person re-enables it — a failed
lookup is an outage, not a violation). Nested routers are refused unless `allow_nested_router`
(#139, #296). Tombstoned servers and models (#168, #88) are excluded by the queries that find them, and a
discovery cycle that finishes after a deletion writes nothing onto the tombstone (#973): the cascade has
already deleted the machine's model rows, so an upsert there would create live rows for a server that no
longer exists.

**Where these rows come from since #630.** The live `Server` rows, the caller's `ServerUser` grants, and
the `ServerModel` rows for the id being asked for are read once and kept in-process
(`proxy/admission_cache.py`) instead of being queried on every request — #530's F3 measured that read at
7.0 % + 4.3 % of GIL samples. The cache has **no clock**: a write to any of those tables throws away what
depends on it before the next request is admitted, so an admission cannot answer from a fact that stopped
being true (§11). The rows handed to the rest of the request are detached copies, so a consumer cannot
mutate the cache or write a cached row back. What sets the warm-up rate is the periodic writers, not the
request rate: discovery and the health beat change a row at most once per interval per machine, and a beat
that finds the state it already recorded writes nothing and invalidates nothing. Routing settings are not
part of this read-set; revoking a key stops the caller at the key cache (#449), not here. Before any of it
is used, one indexed read of the shared `cacheepoch` row says whether a *different* worker has written a
watched table since these entries were filled; a mismatch drops all of them, which is what bounds an
admission in a second worker as tightly as one in the worker that wrote (§11, #839).

## 5. Ordering — who is tried first

`routing/scoring.py::rank_candidates` ranks a bare model id; a virtual model's pool is ordered by
`routing/virtual.py` instead and never sees these weights.

**Warmth beats score, always.** The final sort key is
`(warm_tier, -score, active, server_id)` — `ready` before `loading` before `unloaded`, score
descending within a tier, then fewest requests already running, then server id as the deterministic
stand-in for "then random". A cold candidate stays eligible; load state only moves it down.

The score is `w_tps·throughput + w_lat·(1−latency) + w_err·(1−error_rate) + w_load·headroom +
w_node·node_affinity` over the EWMA metrics registry. Weights are relative, not normalised. Only the
two **measured** terms — throughput and latency — are min-max normalised across the candidates, and
there a factor nothing has measured reads as `0.5` neutral rather than zero: an unmeasured value is not
a guessed one (#66). The error and load terms are not normalised at all — error rate goes in as
`1 − error_rate_1h` and headroom as the free-slot ratio — and their unmeasured defaults are the ones
that *do* flatter a machine: a server with no entry in the metrics registry reads `error_rate` `0.0`,
so it takes full marks on the error term, and a server with no scheduler yet reads headroom `1.0`, so
it takes full marks on the load term. #66's rule as it is enforced here therefore covers the two terms
that are compared across candidates; on the two raw ones, a machine nobody has measured yet is scored
as though it were the fleet's best. Two terms are shaped by the fleet rather than the formula:

* **Headroom is not free slots.** On a `single_model_mode` server busy with a different model, free
  slots cannot take this request, so headroom is 0 (#98).
* **Headroom is not free slots on a machine being avoided either** (#556): a candidate inside #32's
  backoff window, or tripped by its own run of counted engine failures, is credited none, whatever its
  scheduler says. A dead engine's slot frees itself in a tenth of a second, so the raw ratio on the
  machine #556 measured read full-to-empty on every request while the healthy boxes were genuinely busy.
* **Node affinity is ask-relative** (#6.1): a high-priority request prefers fast nodes, a low-priority
  one prefers slow nodes that have headroom (preserving fast capacity), a medium one is neutral.

**Throughput ranks; latency is a tie-breaker** (maintainer, 2026-11-28, #492). The objective is tokens
generated off this fleet's own infrastructure, so between two machines that both hold the model the one
measured better at producing output is the one to use, and latency's job is to separate boxes the
throughput term cannot. The weights shipped say precisely that — throughput `score_w_tps` 0.35, latency
`score_w_lat` 0.20 — and the normalisation above is why the pairing has to be written down rather than
left implied by the formula: min-max prices a measured term at its full weight for *any* non-zero gap
between two candidates, so the size of a difference never enters the arithmetic, only which side of the
other candidate a machine sits on. Measured on #490's two boxes — 100 tok/s at 800 ms against 92 tok/s
at 54 ms — the machine fifteen times slower scored 0.75 against 0.60, on an eight per cent throughput
advantage. That behaviour is the goal rather than a bug, so it is stated rather than fixed. Two
consequences follow from stating it. The latency weight is not the router's way of avoiding a slow
machine, so an operator reading the Settings label that way is reading the wrong control; and because
the weights are compared with one another rather than against any absolute scale, raising
`score_w_lat` above `score_w_tps` is what would flip which term wins a head-to-head.

**The registry is not cold at boot** (SPEC-S1, #490 and #491). Every score term above is a
measurement, and `routing/metrics.py` seeds them at startup from each live server's newest
`ServerMetrics` row — the same rows the 60-second snapshot loop writes for the dashboard, which
nothing used to read back — and writes one final snapshot during shutdown beside `flush_pins()`
(#396), so a deploy loses neither what it knew nor the interval since its last snapshot.

The error term comes back too (#491), and it needed columns of its own to do it. A ratio is not a
measurement that can be re-read: it has no denominator, so `0.30` cannot say whether it saw three
failures of ten or three hundred of a thousand, nor how much traffic must arrive before it is
superseded. The row now stores the pair of counts it was computed from (`ok_1h`, `bad_1h` — NULL
when the window held nothing, which is not the same answer as a clean hour). The window's own
stamps are `time.monotonic()` and process-relative, so they are deliberately never stored; the
counts are re-laid across the span the row's wall-clock `ts` says it measured, which is what makes
a restored hour age out at the rate the real hour would have, rather than the machine being believed
broken — or believed healthy — for a free extra hour. What the read-out still does **not** bring
back is a stale one: a snapshot older than 24 h is dropped rather than trusted, because a machine
the router has not watched for a day is not the machine that number measured.

Affinity **overrides** the ranking rather than joining it:

Three records make affinity claims — the `previous_response_id` chain, the connection pin below, and a
conversation's residency hold (§6) — plus a model lease (§7) one level up. #476's ruling (comment 15147,
2026-11-28) keeps them separate tables, three TTLs and three invalidation rules, because that separation is
what keeps a rule safe for a preference from ever firing on a hard route; what they share since that ticket
is `routing/claims.py`, which holds the arithmetic of a bounded claim — the shortest of a claim's bounds
with its name, a deadline that can be ended before it runs out, and one price for rebuilding a prefix.

* `previous_response_id` routes to the server that produced the response (`routing/sticky.py`, state
  kept `response_state_ttl_s` = `3600`). While that server can take the turn it resolves to one
  candidate, so nothing below can reorder it. Deleting the chain (`DELETE /v1/responses/{id}`) drops
  the mapping here too, once the engine has confirmed the delete — a chain gone upstream must not keep
  routing to the machine that lost it. **#355's ruling (comment 13434) says this route may yield, but
  only when the conversation can be reconstructed**, and rules that reconstructability must be read
  from the request in hand rather than from a history the router keeps. The reading was built first
  (`chain_shadow_enabled`, §10); **the acting half is now built for the case the ruling approved without
  a price** (`chain_rehome_enabled`, `true` by default): when the holder **cannot serve the turn at
  all** — offline, switched off, its owner's account parked (#292), or #99's availability mode now
  blocking the chain's model there — and the request's own body carries the conversation
  (`chain_reconstructable` is a history shape), the id stops being a route. The turn goes to the
  ordinary eligibility-and-scoring path and the ledger names the machine it left and which of those
  three failures let it go (`chain_rehome_server_id`, `chain_rehome_reason`). `previous_response_id`
  is not forwarded to the new engine, which never produced it, and the turn is re-recorded there, so
  the chain stays on its new holder instead of bouncing back to a box that cannot answer.

  Two things are deliberately **not** re-homed, both of them the ruling rather than caution. A body
  that carries only its new turn plus the id — the bare string `input` a Responses client that trusts
  the id sends — has nothing for a stranger machine to replay, so it keeps the hard route and the
  `503 sticky_target_unavailable` that says what happened; moving it would put the conversation on a
  machine that has to invent it. And a holder that is up but **busy** is not unavailable: queueing
  behind it stays the cheaper choice until #414's measured hand-over price says otherwise, which is
  the priced half #355 still does not have.

  **#633 widened what is *recorded* here, and left this route alone.** Since that ticket the same four
  `chain_*` columns ride a conversation the router identifies from its own prefix hash — the traffic this
  fleet actually carries — with the holder inferred rather than declared (§10). No rule above reads that
  wider population: a turn whose caller declared no parent has no hard route to yield, and the acting half
  stays exactly as #355 ruled it, on a chain its caller vouched for.

  **#476's ruling also settled a smaller question: a supplied parent counts as *evidence* for
  conversation identity (#514).** The route half above is unchanged by it. What changed is that a named
  parent is read once, before either routing branch runs, and its recorded conversation is allowed to
  speak to which conversation this request continues — confirming what the message fingerprint already
  inferred, or supplying an identity where the body carries `input` rather than `messages` and the
  fingerprint therefore had nothing to read. Where a parent disagrees with a chain the router itself
  recognised, the inferred identity stands and the disagreement is what gets recorded
  (`conv_parent_verdict`, §10) — evidence, not proof. Evidence only, in the rest of it too: it moves no
  pin, no lease, no residency hold and no candidate, the residency planner is still shown the
  fingerprint's own id, and a parent belonging to another key supplies nothing at all — an id is not a
  credential (#141).
* A connection pin (`routing/pins.py`, `pin_ttl_s` = `600`) is a **preference**, and jumps to the
  front only when it is eligible, ready, and **worth jumping** (#122): a pinned server with no
  headroom for this model, a queue already full, or **any** waiter already parked on it loses the pin
  to the ranking — the test is `sched.queued > 0`, not "waiters ranked ahead of this request", because
  a fresh non-blocking grab would overtake whoever is there. Nothing is asked of the pinned machine's
  engine in this test: a pin that is worth jumping is a fact about capacity, not about warmth.
  **What ends a pin** is narrower than "the server died": pins are invalidated when a **tunnel**
  server's agent disconnects (`tunnel/endpoint.py`), and by the admin's clear-pins control (#394). A
  **direct** server that goes degraded or offline keeps its pins until they age out at
  `pin_ttl_s` (`600`), and pins are persisted (#396), so they survive a restart — which is what made a
  routing A/B on one client key unreadable for ten minutes (#394), until #868 gave each conversation its
  own record.
* **A pin is keyed on the conversation, not the credential** (`(conversation_id, model)`, #868, ruling
  *"we do actually want per conversation pinning"*). The id is the resolved identity this request's own
  ledger row carries (the identity paragraph above), so the affinity a turn benefits from is the one its
  own conversation wrote, and one key carrying two live conversations no longer has a single record for
  them to fight over — the ticket was filed from a live fleet where that one record made a client bounce
  between two machines every turn. `None` — a keyless caller (#208), the realtime door, which has no
  conversation identity — reads nothing and records nothing, with **no fallback** to the credential on
  either side (ruling *"Q2, trust the inference"*: the existing identity rule is trusted as it stands, so
  a `diverged` or `unseen` parent verdict changes nothing here). Two consequences are recorded with it.
  The useful one: #394's contamination mechanism is gone, because two arms of an A/B under one key are two
  conversations and two pins, and `GET /admin/api/v1/pins` stays the read that checks it. The caveat the
  re-key sharpens: replaying the **same** messages through both arms is one conversation, and one
  conversation is one pin, so the rule in `scripts/loadtest/README.md` survives the change. And the
  cutover: the migration **replaced the table** rather than converting it (ruling *"Q3, start fresh"*) — a
  `(key_id, model)` row says nothing about which of that key's conversations it was about, so every
  deployment starts with an empty pin table after the upgrade and re-pins within a TTL.
* **A pin is not moved while its pair is cooling** (#643). While `pin_flip_cooldown_s` (`90`) is
  running for a `(key, model)` — armed by #352's shadow on a `displaced` verdict, and **still counted per
  credential after #868**, because that is where the shadow counts flips — a response that
  completed on a **different** machine does not re-pin the pair to it: `routing/pins.py::set` asks
  `displacement.cooldown_remaining_s` and holds. Until this the window stopped the shadow from
  *reporting* a second flip while the completion path went on *making* one, so the knob bounded the
  verdict and not the churn #352's rule named ("within some reasonable limit so the flip flopping
  doesn't occur every few seconds"). The accepted cost is a pin that points at a machine the client is
  not being served on during the window — stale by design, bounded by `pin_ttl_s` because the hold does
  **not** refresh it, and read the way the pin rule above reads any stale pin: #122's capacity gate decides
  whether it is worth honouring. A response that came back on the pinned machine is still a TTL
  refresh (that is the pin working, not a flip), and a pair with no live pin is still pinned where the
  client actually reached: with nothing to keep, recording the answer restores affinity rather than
  moving it. Only a `displaced` verdict re-arms the window, so a pair moves at most once per window
  either way (#352 item 3). `GET /admin/api/v1/pins` counts the refusals as `writes_held`, because a
  held write produces no ledger row at all — the request was served, and the only event is a pin that
  did not move (#66). The window's key being the credential's has one cost worth naming: inside a
  window, a flip observed on one conversation holds that credential's *other* conversations on that
  model from moving their pins, which `tests/test_pin_flip_hold.py` pins as a decision rather than an
  accident. Re-keying the clock too would let a caller mint fresh windows by opening conversations —
  #208's mistake in a new place.

After ranking, `proxy/router.py::_prefer_startable` re-groups the walk by **could this machine start
the request this instant** (#314, #122's pin rule generalised to every candidate): a slot it may take,
no waiter ahead of it, no warm-up probe in flight, stored load state `ready`, no remembered route gap
(#233). Startable candidates go first, each group keeping its ranked order, and a busy candidate stays
the fallback — reordering, never dropping, so a flaky resident peer cannot cost the request the queue
it would have been served from. A machine whose model the router has not proven resident is never
startable: the alternative to queueing behind a warm server is paying a load, and a load dwarfs
generation speed (#312's premise).

**Inside that startable group, a conversation's residency claim ranks its own machine first**
(`proxy/router.py::_aim_resident_claim`, #535, ruled 2026-12-20, comment 27380). Where this conversation is
the one the pair on a candidate is warm for, and that candidate can begin the request this instant, it moves
to the front: ahead of the score, and beside a live pin rather than in front of one (§6.4). Nothing else
about the walk moves and nothing is dropped. The ruling's own words bound it twice — *"it's not a sign of
priority, nor is it a sign that it can't go anywhere else, it's just one steering signal"* — and both bounds
are how the code is written rather than rules it remembers: while anything can start now, the only candidates
it may promote are the ones the read above just called startable, so a machine at its slot limit, one with a
waiter parked on it (#122's no-overtake rule), a cold one, and one #233's route-gap memory proved absent stay
where the score put them. **The pin keeps precedence** because the pin
is the fresher fact about where this conversation's bytes are — it is written when a turn completes there —
and #864's flip window exists to stop one client being displaced twice. The aim asks
`conv_residency_enabled`, the switch that says residency decides admission, and never #446's shadow pair
table, which two measurement-only switches also fill: an order built off a measurement would make #66 untrue.
Nor does `conv_residency_floor_chars` gate it — the floor prices what a hold costs an engine in re-prefill,
and this promotion costs an engine nothing, so a conversation too small to hold is still aimed.
What it is for is prefix locality on engines that keep their KV cache outside the GPU or persist it to disk,
where a turn on a stranger machine costs a reload and the score has no way of knowing it — *"Some systems
persist Prefixes to disk, so still benefits from going to the same machine."*

**When nothing can begin now, the aim ranks home inside the queue-only group** (#922, ruled option B,
comment 29350: *"when a request can start now, it'll go to a free box, but when it has to wait anyway, it'll
try and wait for the 'home' box"*). #535's ¶4 always said the claim *"persists as a ranking input when the box
has waiters — it ranks, and the request queues normally behind them"*, and #314's `queued > 0` clause made it
silent in exactly that case: a warm machine with a waiter is not startable, so the aim returned the order
unchanged and the go-home signal disappeared when the caller most needed it. ¶1's word *"now"* keeps its
meaning where it has one — anything startable still wins, so SPEC-Q2's *"never parked where another candidate
could start it"* and #475's unpriced trade are untouched — and the aim gains the second range where the caller
waits whatever the order says. Then the choice in front of them is **where to wait**, and home is first among
the machines that could serve the turn but not yet. Home qualifies only on the part of #314's read that is
not capacity: resident, no remembered route gap (#233), scheduler open and no probe in flight for this model
(#103) — a cold box or a refused route is still walked past, because a wait there buys a load, not the
prefix. The caller joins the **back** of home's own line behind its waiters: the walk parks rather than
starts, so #122's no-overtake stays true, and a pinned machine standing at the front of a fleet where nothing
can start is ranked beside, not jumped (¶5's precedence again).

**What that order gives up is now measured, and still not weighed** (`warm_wait_shadow_enabled`,
**`true` by default**, #475). The re-grouping answers *can this machine begin the request now* and never
asks *what does beginning here cost*, so a machine holding the model resident while it finishes someone
else's turn always loses to an idle one. That is right when the alternative is a load, and unexamined
when the alternative is one turn. The shadow puts both sides of that choice on the row that made it — the
machine passed over, how long it was projected to free up, and what rebuilding this request's prompt on
the machine chosen was expected to cost (§10) — and dispatches nothing, because the two figures are
estimates whose errors run in opposite directions until #438 makes the rebuild rate a measurement and
#397's projection publishes. Until they do, the columns are evidence of a direction, not a price.
This shadow still dispatches nothing of its own: #381's ruling gave the same comparison a deciding role
at **one** other decision — the rotation-cooldown pass-over in §7 item 3 — behind its own switch
(`warm_wait_enforce_enabled`, **off by default**), where it can keep a request on the warm machine's
queue instead of deferring it, and never here.

**What the ranking costs per request.** `proxy/route_matrix.py::load_matrices` is one batched read of
the verdict rows per request (#332's move from one JSON document per server to a row per route),
`inactive_owner_ids` is one query (#292), and the capability view is computed per candidate from two
small blobs. All of it is bounded by the candidate list — at most one entry per authorized server
offering the model.

## 6. Admission and queueing

**One queue for the fleet, awarded fleet-wide.** #393's first commit removed the two heaps each
`ServerScheduler` used to hold; waiters park in a single `WaitQueue` owned by `scheduler_registry` and
injected into every scheduler it builds. #497 built the half that was missing, #386's ruling 1 — *"one
global queue that just feeds machines as slots free up"*: a freed slot searches **the whole queue** for
the best-placed waiter whose allowed-machine rule covers this machine. The predicate is
`ServerScheduler._may_award` — parked here, or this machine is in the entry's `allowed` set (§4
eligibility's candidate list, recorded on the waiter by `acquire_slot`, #315) — and it replaced
`_is_here` in all three pops, in `_peek_head` and in #352's `outranking_waiters`, because a peek and a
"who is ahead of me" count that described a machine-local line would disagree with the award that
actually happened. Three things follow the award instead of the admission: `QueueEntry.granted_by` names
the machine that handed the slot out, `Slot(granted=…)` returns it there and `Slot.server_id` names the
machine whose capacity is held (the proxy re-homes the request to it and rebuilds `resolved` and the
forward body for that machine, §5), and `_unpark` decrements the **parking** machine's `queued`, which is
what #362's `Retry-After` reads. An empty `allowed` means no rule was recorded, and #66
makes that a bound rather than a wildcard: `realtime.py` and every hand-built waiter pass none, so those
waiters stay on the machine they parked on. What stays per-machine is the **capability** half of the
selection — #98's model gate, #103's probe window, #400's quiet period, and since #499 #333's
ping-pong hold, all enforced in the predicate's
`where` half ahead of any order — and each machine's own depth: `wait_facts` and `oldest_wait_s` still
price the waiters parked here, because "what may be served here" and "what is waiting here" are
different questions. The hold follows the machine **freeing the slot**, which is the only reading that
keeps it a per-pair rule: a waiter parked on B and allowed on A asks A's guard, not B's, and is held off
A alone (#499's ruling, and `tests/test_swap_guard_award.py` pins both halves). Depth as a **refusal** is no longer one of those per-machine facts: SPEC-R1
ruled the machine's own cap away (below, and §11), so `queue_global_depth` (`256`) is the fleet-wide
refusal cap checked at admission and `queue_per_key_depth` (`8`) is the per-credential one (#342).

Each server has `max_concurrent` slots (a column on the server row, default 1, #145). **0 means no
router-side ceiling (#697)**: the count never turns a grab away, nothing enqueues against that row,
and the engine's own limit — most providers have one, deepseek's 2500 is the example the rule came
from — is left to the engine rather than emulated here. A request first
tries a **non-blocking** slot grab; failing that it is enqueued and awaits a slot. A freed slot is
awarded by **comparing an award key across the queue** — the heaps' pop-into-a-stash-and-repush-everything
shape is gone, so the order a decision compares on is written down once, and a non-matching waiter stays
in the queue in the same position. There is **no preemption** — an active request is never terminated for
a higher-priority arrival.

Queue bounds and drain order:

* ~~Per server~~ — **retired** (SPEC-R1, ruled 2026-11-27, #393 comment 14939). A server once refused
  once its own queue reached `queue_per_server_factor` (`10`) × `max_concurrent`. #497 made a waiter any
  machine's to award, so that depth stopped being a fact about the request and became an artifact of
  which box the caller happened to walk up to: one saturated one-slot machine turned callers away at 10
  waiting while the fleet's line still had 246 places free. The knob is gone (`setting_retired` at boot,
  §13), and `queued` stays what it always was — a per-machine fact about the **drain**, read by #362's
  `Retry-After`, #344's eviction price and #314's startability — just no longer a gate on admission.
  What was ruled to replace it is the bound below: exposure belongs to the credential, not to the box.
* **Fleet-wide**: `scheduler_registry.global_queued()` at `queue_global_depth` (`256`) answers the
  same `503 queue_full` — and since #513, **rank answers before the refusal does**: at that bound an
  arrival that strictly outranks the weakest waiter on its line takes that waiter's place instead of
  being turned away (SPEC-F4, the bullet below).
* **Displacement at the bound** (#513, SPEC-F4, `queue_displacement_enabled` (`true`), ruled
  2026-11-29): a full queue no longer refuses whoever arrives next. `ServerScheduler._displace_for`
  finds the **lowest-ranked** waiter in this machine's line — the fleet queue filtered by `_may_award`,
  because that is the set of waiters this machine's dispatcher could really have put a slot into — and
  if the arrival's ladder key is strictly better, that waiter is removed and put back at the **tail**
  with `enqueue_time` and `seq` reset. Everything else about it survives: its future, its `allowed`
  rule, its key, its model, the shadow verdict already booked on it, and above all its **patience
  deadline**, which is fixed the instant it parks — so being pushed back cannot extend a wait, and a
  caller that keeps being pushed ends in the same `504 queue_timeout` it would have ended in anyway.
  Three exclusions, each one a different ruling rather than caution: a waiter paying a residency hold
  **on this machine** (SPEC-F2, #473 item 1 — a stand is a place the machine already owes), a waiter on
  the **same rung** even if it asked first (`_ladder_order` puts arrival inside a rung and calls it fair
  competition, which is what stops the mechanism acting as jump-the-queue for the newest arrival), and
  the per-key bound above, which bounds one credential's share of the line and is never displaced across
  another caller's place. Nothing already running is interrupted: the no-preemption rule above stays
  absolute (SPEC-Q4).
  The consequence a reader has to hold: a displacement releases **no** depth credit, so
  `global_queued()` can sit **above** `queue_global_depth` by exactly the number of waiters currently
  displaced. That is deliberate — `queued` is what #362's `Retry-After`, #344's eviction price and #314's
  startability read, and all three want the waiters that are really there. What the cap now bounds is how
  many waiters an arrival may **join** without outranking one of them; #342's per-key depth and the wait
  limit are the two bounds that keep the displaced population finite, and both apply to a pushed waiter
  exactly as to any other. Every displacement is counted, in both directions, into `queue_displacements`
  / `queue_times_displaced` / `queue_pushed_by_rank` (§12), and `scripts/queue_guard.py`'s SPEC-F4 check
  reads those columns to show whether the pushes ran down the ladder and whether any displaced waiter was
  refused out of the queue — the two things the ruling forbids. Switching `queue_displacement_enabled`
  off is the exact pre-rule behaviour: the flat `503 queue_full` for whoever arrives next, and no counts
  written at all.
* **Per key** (#342): `scheduler_registry.key_waiting(key_id)` counts one credential's live waiters
  across **the whole fleet queue**, and at `queue_per_key_depth` (`8`) the next arrival from that key is
  refused at the door with the same `503 queue_full` — and, since **#642**, with **no `Retry-After`**.
  A caller refused by its own share of the line is not behind a drain: the fleet's work empties whether
  or not this arrival waits, so the estimate #362 publishes on the fleet bound is a number about the
  wrong clock here, and #338's discipline — a client should sleep the hint it was given — must not be
  pointed at one. The absence is the honest answer, and the remedy is that key's `waiting_bound`, not a
  wait. The fleet bound keeps its hint, because there the wait ahead really does drain — and since
  **#548** the hint is taken over the candidates the router has actually measured: at the all-candidates
  refusal a full machine with no served-time sample is left out of the `min` rather than voting with its
  1-second floor, so the wait a caller is told is drawn from a machine that has served something. The
  floor survives as the answer only when **no** candidate on the walk was measured, which is #66's case
  unchanged (an unmeasured value is not guessed), and it stays a valid answer for one machine alone. Which of the two
  bounds spoke is on the refusal row as `queue_bound` (§10): #393 comment 13464 ruled both to the one
  class a caller already knows, so the class cannot say what was full, and "lift one key" and "add
  capacity" are not the same instruction to an operator. It bounds the *waiting*
  line only — a request that takes a free slot never consults it, so a key inside the bound is never
  refused for being fast, and general rate limiting (#324) stays out of scope. The bound is checked
  **before** the fleet bound above, because a caller whose line is full is refused without spending a
  place of the fleet's queue on it — and it is never displaced, since pushing another credential's
  waiter out to keep your own eleventh waiter in would make the fleet's depth serve one caller. `0` turns it off for everybody; the exception a single credential carries in
  `ClientKey.waiting_bound` (`NULL` inherits the router-wide number, `0` un-bounds that key, a number
  tightens it) is admin-only to set — minting it as a non-admin is refused 403, and the field's one
  write route is `PATCH /admin/api/v1/keys/{id}`. A keyless caller (#208) is not counted: bounding it
  would mean bounding by address, which guesses about a shared NAT.
* **Per model** — **not built, and deferred on purpose (#648, ruled 2026-12-13, comment 23118, Option D)**.
  #393 left this one open by name when it retired the per-machine cap: exposure became the credential's
  bound, and a model's own waiting depth was left to its own ticket and its own name. #641 built the
  instrument, not the rule — `scripts/queue_guard.py`'s SPEC-R1 read reports what share of a window's depth
  refusals the largest asked-for model took, how many models were refused at all, and the deepest crowd
  #446 ever priced for one (machine, model) pair. The maintainer declined to choose a bound **or a unit**
  until that read has run against this fleet's live numbers, and the reason is the ruling's own: the read is
  newer than the deployed build, and picking a unit before measuring is how the per-box cap became the wrong
  instrument in the first place. What the deferral leaves standing is worth stating, because it is a rule
  either way: the two bounds above are the whole of admission's depth gates, `config.py`'s sentence about
  the per-model bound stays as it is until the answer lands, and when the answer comes it arrives bound by
  three rulings whichever way it goes — #324 (a bound bounds the line, never the rate), #342's terms, and
  #513's displacement rule. The unit is the hard half, and the two candidates are not interchangeable: the
  caller's side counts the **asked-for name**, which folds a virtual model into one line and is therefore
  the thing a caller can flood and the thing a bound would have to reach; the machine's side counts the
  **engine model on one box**, which is what a residency pair is and what #473's monopoly read measures —
  and which #497 already retired as a cap, because after a waiter became any machine's to award a depth
  counted per box measured the walk, not the request.
* **Award order, one key** (`ServerScheduler._ladder_order`, SPEC-P1, #494):
  `(band, owner, rank, arrival, seq)`. `band` is `routing/priority.ladder_band` — the upper two tiers
  (ranks 1–6) are band 0 and the low tier (ranks 7–9) is band 1 — and the owner flag follows it, so
  owning a machine lifts a request **one rung and no further**: Owner High > Owner Medium > Other High >
  Other Medium > Owner Low > Other Low (#386 comment 14113, ruling 2). That order replaces both keys this
  file used to describe: §6.2's absolute owner pass, where `(owner pass, rank, …)` let an owner's rank-9
  wait beat a stranger's rank-1, and #393's rank-first `(rank, owner pass, …)`, where a stranger's
  rank-2 beat the owner's rank-5. `fleet_wide_queue_enabled`, the switch that chose between them, is
  retired with them (§13). A keyless waiter's `user_id` is null and its rank is `ANONYMOUS_RANK` in the
  bottom band, so it has no rung to be lifted onto (#208). The key carries no capability: what the
  selection **predicate** enforces, ahead of any order, is #98's model gate (`_model_gate_closed`),
  #103's probe window (`model in self.probing`) and #400's quiet period (`_quiet_left`), so no priority
  and no ownership reaches a machine that cannot start the model (#393's invariant, and why the ladder
  cannot raise router-caused swaps). **#333's swap guard is not in that predicate either** — the rule
  lives in `routing/warmth.swap_guard_holds` and #397's projection keeps its `held` state — but since
  #499 the dispatch path *does* ask it, by the maintainer's ruling of 2026-12-14: the dispatcher reads
  the live holds once per dispatch (`ServerScheduler.guard_holds`, the same one-read the quiet period
  uses) and folds them into the exclusion set it hands the drain point and the busy branch, and
  `_may_take` and `try_acquire` consult them per pair. A waiter parked on a machine whose guard is
  holding a model off therefore **waits the hold** rather than being granted the swap the candidate walk
  would have declined, and #333's starvation floor is applied to the same read so the guard cannot
  starve a waiter that has already waited the hold out (#165). It stays out of the *predicate* for a
  reason: `_may_award` also answers `outranking_waiters` (#352) and picks #513's displacement victim, and
  a hold is a **when**, not a **who** — the waiter ahead of you on a held pair is still ahead of you.
  The rate-cap axis of #333 has no per-pair claim in the projection, so it remains a walk rule. That
  placement is the maintainer's ruling of 2026-12-20 (#499 comment 27414), which settles it against moving
  the read into `_may_award`: the held waiters #352 counts and #513 may cut stay exactly as they are.
* **Single-model gate** (#98): while a `single_model_mode` server is busy, a freed slot goes only to
  waiters for an **in-flight model**. Other-model waiters stay queued until that model has fully
  drained.
* **Family affinity** (#154): a drained single-model server prefers waiters of the family it just
  served (chat vs embeddings), because those engines reload per alternation. The bound is
  `family_affinity_max_wait_s` (`30`): once the best-ranked cross-family waiter has waited that long,
  plain global order wins again, so a family can be preferred and never monopolised.
* **A machine that stops serving releases the callers parked on it (#406).** Two events reach the same
  line, and they are the only two: the health cycle finding an engine that will not answer, and a person
  taking a machine out of rotation. `ServerScheduler.not_serving` is the predicate both are read through —
  `closed` (the machine is gone: a tunnel socket closed, a revoke) or `out_of_service` (a machine is live
  and must not be used: the operator switch, an administrator's disable, #277's private-address guard,
  #289's address guard). A machine behind it dispatches nothing at all, **including the slot its own
  in-flight request frees when it finishes** — which is the reversal that matters, because #124 had ruled
  the opposite and a disabled engine kept handing its freed capacity to its own queue. What the switch
  protects is one request deep: the caller already on the machine keeps its slot, its stream is not
  cancelled, and it is not refused on the way out.
  `SchedulerRegistry._release_parked` then decides the waiters, with the same #497 distinction as always:
  a waiter whose `allowed` set still names a live machine stays in the fleet's line and is awarded there
  (a machine that is out of service does **not** count as somebody's elsewhere), and a waiter whose last
  allowed machine this is stops waiting at the instant of the event with `503 server_offline` rather than
  paying `queue_wait_timeout_s` for an answer the router already gave. `out_of_service` is reversible and
  `closed` is not: an enable clears the flag and re-admits nothing, because each released waiter was
  answered when the switch moved. `fail_server`, the tunnel-close path, keeps failing **every** waiter it
  held — gone is a harder event than switched off, and re-routing a mid-wait caller is still §12's open
  half.
  That path now runs to completion even when the link's own task is cancelled mid-teardown (#999): each
  awaitable step of `tunnel_ws`'s cleanup runs inside a shielded scope with its own bounded guard, so a
  cancellation that lands inside it cannot leave the row reading `online` for a socket that is gone, the
  registry holding the dead connection, or these waiters never failed. Before it, a cancellation
  delivered at the first of those two awaits skipped everything after it — which is the failure the queue
  would otherwise have to notice on its own, and the reason #948's harness could not leave a websocket
  session whose handler was still cleaning up.
* **A model mid-warm-up grants nothing** (#103): even a free slot is refused while a probe is running
  for that model, because a real request landing in the swap window is refused by the engine.
* **A stateless request pays no residency hold (#690, extended #984).** The speech and image routes
  (image generation, variation and edit, text-to-speech, transcription and translation), the
  **embedding** routes and the **structured-decision** doors (`/v1/systemone`, `/v1/decisions`) answer
  one request and forget it: there is no next turn whose prefix a hold would defend, so a hold on them
  occupies a machine and buys nothing. They are exempt at the source rather than at each question: no
  conversation identity is computed for such a request, and every residency ask, the shadow, the
  dispatch note and the eviction-side resident record are asked *of* a conversation, so none of them is
  asked at all and the request lands wherever the walk sends it. What this closed is a JSON body on one
  of these routes that carries `messages`: the identity instrument read that field on every route (§10),
  so such a body became a resident conversation holding a machine for a chat that would not continue.
  The ledger's identity columns stay NULL on these routes, which is "no conversation", not "a short one"
  (#66). The embeddings warm gate (#154) and the decision doors' warm-gate exclusion (#913) are separate
  rules and unchanged. Like #690, the #984 extension is provisional — "for now" — and reopens on
  evidence that residency buys something on these routes.
* **A caller paying a residency hold stands in the queue while it pays it (#473 item 1, SPEC-F2).**
  #439 put the residency wait *in front of* `acquire_slot` so a held caller never occupies an engine, and
  that placement had a cost nobody measured until #472: during the hold the caller was in no queue at all,
  so the place its rank earned was decided by the clock of the moment the hold ended. It re-entered behind
  the medium traffic it outranks — served **fifth of seven** on the fairness rig, against second with
  residency off. Now `acquire_slot` is given a `ResidencyStand` and the caller's own hold-await: the waiter
  is parked first, at its **arrival** time, and pays the hold while parked. The place is worth having because
  `ServerScheduler._stand_head` will not hand a freed slot to lower-ranked traffic while the best-ranked
  candidate for it is mid-hold on that machine — bounded three ways, so a reservation cannot become a stall:
  the machine's own capability gates are asked first (a held waiter it could not start even when ready is not
  the slot's candidate), a free waiter that outranks the held one on the ladder takes the turn, and the hold
  is worth at most one served turn on that machine, priced from the same EWMA #362's `Retry-After` drains a
  queue against. The stand binds the machine the residency decision was made against, so a freed slot on
  another allowed machine can still award this waiter (#497) — and the award is what owes that machine its own
  residency question, immediately below (#531). The stand is only the queue's half of the wait, and the queue
  is not where the wait is decided: the acting gate is asked **before** any slot is counted. Since #896 the
  gate is told what the queue knows: it asks whether this machine has a slot for **this** arrival besides
  the one the resident's prefix is parked in, and such a slot is taken rather than waited beside — the
  arrival is served, the resident keeps its prefix, and the row records `spare-slot` (§12). The resident's
  own slot is inside that count whether or not it is generating, which is what leaves a one-slot box
  answering exactly as it did before the ruling; the effect on a box with more than one is that its
  concurrency for **new** conversations is its slot count and not 1. #897 measured the behaviour the ruling
  replaced: a held arrival waited beside a free slot on a two-slot box, and the box served new conversations
  one at a time whatever it advertised. Nothing else in §6 changes: a standing caller is
  counted in `queued` like any other waiter, its hold is still paid outside a slot, and the hold is still
  recorded in `residency_wait_ms` rather than `queue_wait_ms`, which is measured from the instant the stand
  opened.
* **A fleet award asks residency of the machine it granted (#531, SPEC-H4).** The acting gate above is asked of
  the candidate this walk stepped up to, and under SPEC-Q1 that is not necessarily the machine that hands out
  the slot. Before #531 the re-home (`fleet_award_rehome`) rebuilt the request for the granting machine and
  kept the residency answer it had been given about *another* machine, which on a residency box meant no
  answer at all: the ledger's rows for those dispatches carried `residency_wait_ms` NULL — never asked, not
  `0` ("asked and owed nothing") — while the box spent a warm prefix it had the model resident for. Now,
  downstream of the re-home, the gate is asked again of the machine that granted (`_residency_hold_for` takes
  the machine as an argument for exactly this). When that ask owes a hold the slot is **given back before the
  wait** — a hold exists to keep a generating conversation's pair off other traffic, so holding the capacity
  through it would spend the engine on a caller that is not dispatching — and the caller re-enters *that*
  machine's queue standing on #473's place, at its original arrival time, so being moved costs it nothing in
  the line. Three parts of this are the ruling rather than tuning: the correction is bounded to **one
  re-admission per request** (#532), so the path cannot recurse and whatever the second admission grants is
  served from whatever machine it comes from; #439's `conv_residency_hold_cap_s` stays **one ceiling per
  request**, with the second ask fitting inside what the first left rather than starting a fresh 300 s; and a
  `queue_full` on the re-entry is a hop to the next candidate (#314), not a refusal and not an unprotected
  serve. Since #532 each ask's wait is recorded in its own column — `residency_wait_ms` is what the box this
  walk queued against imposed, `residency_reask_wait_ms` what the box that granted imposed — and what the
  caller really waited is their sum; `queue_wait_ms` stays one window measured from the instant the stand
  opened. The bound and decline columns describe the machine that answered last. The row also names **both
  machines the asks were about** (`residency_asked_server_id` for the box the walk queued against,
  `residency_reask_server_id` for the box that granted), so each wait column has an author: a caller parked
  at box A pays whatever A's own residency rule demanded of it before the award moves it to B, and the row
  says which box those seconds were spent on rather than reporting a wait with no author. Splitting them is
  what makes the unavoidable half of this shape measurable on its own — the seconds spent defending a box
  the request never entered — and it reverses the summed reading #531 wrote, so a report that wants the old
  total adds the two columns. **Since #572 the award also
  ends the wait it moved.** A stand binds A, so B has always been free to grant this waiter mid-hold under
  SPEC-Q1 — but the caller could not take the grant: it was inside `hold_wait()`, so it paid the rest of A's hold
  before serving on B while B's slot sat occupied and idle. Now the granting machine stamps the stand with the
  instant the caller may leave and wakes its hold-await (`ResidencyStand.granted_elsewhere_at` / `.wake`, set in
  `_dispatch_next`); the hold ends with `residency_declined_by: award-elsewhere` and the seconds actually spent,
  `queue_wait_ms` is measured from the grant rather than from whenever the poll woke, and the router logs
  `residency_hold_released_for_award`. That is not a weaker hold: A's claim still binds A, and A's rank
  reservation goes away only because the waiter has left the line. What it removes is the cost of defending a pair
  that will not serve the request — measured at 4,562 s of one day's 8,909 hold seconds, on 76 of 163 held rows,
  37 of them never re-asked because the box that served them runs no residency. The residual is named
  rather than silent: when the one
  bound is spent, the next hop serves unasked and logs `fleet_award_residency_unasked`, so a reader counting
  NULLs can tell "no second ask was left" from "no ask ever happened".
* **A queue entry knows whose conversation it is (#446).** `QueueEntry.conv_id` is the residency identity
  (`note_dispatch` keeps the same one), and its only consumer is `ServerScheduler.pair_waiters` — the count of
  live waiters standing for one machine and model, with the pair's owner and the caller asking excluded. It
  was that count SPEC-H1's contention rule decided against; #664 made it descriptive, and it is still the only
  way a reader tells a wait behind a contested pair from a wait with nobody behind it. Nothing in the award
  order, the ladder, or the depth bounds reads it, so a waiter whose caller has no conversation identity
  (`None`) counts as somebody else's contention rather than nobody's: it is a live request for this model on
  this machine, and hiding it would conceal the queue from the wait the count exists to describe. The count is
  taken per machine, matching `waiting_models`, and re-taken on every re-ask of a hold — the line behind a pair
  is not the same line it was 250 ms ago.

* **One ceiling bounds a request's whole life, and the refusal names which clock stopped it (#616,
  SPEC-Q5).** A request carries a single absolute deadline — `request_timeout_s` (`3600`, runtime, read once
  at the door by `RequestPatience.started_now`) — over its queue wait, its residency hold, #104's pause
  between attempts and every engine attempt's wait for a response head. Before it the two halves were
  unbounded relative to each other: `queue_wait_timeout_s` is `600` and `tunnel_head_timeout_s` is `300`
  **per attempt**, so wait-pause-wait was legal arithmetic and one request could be held about twenty
  minutes. Three rules make the ceiling behave as the ruling requires. The queue's window is
  `min(queue_wait_timeout_s, what is left)`, so a patience looser than the queue's limit changes nothing and
  the queue still answers for its own expiry with #805's drain estimate; whichever clock expires **first**
  names itself in the answer (`queue_timeout` versus `request_timeout`), because one caller is owed a
  projection of the line and the other is not. An arrival whose patience is already spent is refused
  **before** it joins the line — ahead of #513's displacement, so a caller about to leave cannot take a
  standing waiter's place to nothing, and behind #342's per-key bound, because that refusal has a remedy
  somebody can apply. And the ceiling bounds *waiting* only: `_head_within_patience` clamps the wait for a
  response head and nothing after it, so an answer an engine has begun is never truncated, which is
  #432's structural half and explicitly out of this ruling. #473's residency hold counts toward the
  ceiling — the caller is waiting — while the queue's own window still starts when the hold ends. **Both
  doors take it, one per request and one per turn (#877, ruled 2026-12-17 option A).** The realtime
  (`/v1/realtime`) door takes the same ceiling at each `response.create` rather than once per socket, because
  a turn is the thing that writes a request-log row, queues, and dispatches — the same unit the HTTP door
  bounds — and a surface that walks the same queue and the same head wait cannot be exempt from the sum
  #616 existed to close. What that scope buys, stated because it is a cost and not an accident: a turn can
  be refused at a deadline unrelated to how long the human on that socket has been connected, and a session
  with many queued turns spends its wall clock across several ceilings. What it deliberately does **not**
  build is a session clock: how long a conversation may run is not a question #616's ruling asked, the
  surface is designed to outlive an hour, and `realtime_max_*` (#270) bounds how many sockets exist, never
  how long one lives. So the ceiling is per turn, the refusal is an `error` event rather than an HTTP status,
  and the session stays open for the next turn.

Refusals distinguish admission from reachability, and that distinction is a measurement surface (the
shapes and codes a client codes against are in `docs/api.md` §7):

**Who decides how long a wait lasts is the caller, not the router (#409, ruling on #382).** Self-hosted
models can take minutes, so deep queuing is the intended behaviour and `queue_wait_timeout_s` (`600`) is
only the backstop that ends a wait which will never end — it is deliberately an order of magnitude below
the "absurd 50–60 minute" ceiling the maintainer named, so the router still refuses something eventually
rather than holding a connection forever. The consequence for anyone reading the ledger: a caller whose own
SDK times out first leaves a row with `status 0`, and **abandonment (status 0 and `499`), not the refusal
count, is the measure of a fleet under this policy**. What protects the router from holding thousands of
connections is queue depth, not this timeout. The same ruling one level up is #616's `request_timeout_s`
(`3600`): this window bounds only the queue half, and a request pays it, then #104's pause, then a head
wait per attempt, so the sum needed its own backstop — and got one sized the same way, as the ceiling that
catches a wait which will never end rather than a patience anyone is meant to reach (§11, SPEC-Q5).

| What happened | What the caller gets | What it means downstream |
| --- | --- | --- |
| Queue at the cap, **and another candidate exists** | nothing — the walk moves to the next server | #314: a full queue is a hop, not an answer. Nothing was spent (no slot, no wait), so the caller never hears it unless *every* candidate was full. Since #609 the served row names the machine it hopped past (`queue_full_skipped_ids`), so the hop is countable from the ledger instead of only from the router's log. |
| The candidate's slot was taken **after the order was built**, and a candidate still ahead can begin now | nothing — the park point declines the line and the walk moves on | #876: the same startability read the order was built from, taken again where the line would be joined, because between those two instants another arrival can fill the machine. A hop with no refusal behind it: nothing was grabbed and nobody was queued, so the row the caller eventually gets has `queue_wait_ms` 0 and names the machine that actually served it, with the stepped-past box in `queue_full_skipped_ids`. The one reason built to join the line anyway is this conversation's own residency claim there; a machine warm for somebody else is #475 and is not. |
| Queue at the cap on **every** candidate | `503 queue_full` + `Retry-After` **when the fleet bound spoke**, none when only the per-key bound did | One null-server refusal row (#133) with `queue_wait_ms` 0 and `queue_bound` naming which rule answered (#642). The hint is #362's drain estimate — waiters ahead × that server's recent mean served time, clamped to `[1, queue_wait_timeout_s]`. A server that has served nothing yet answers the floor of `1`, which is not guessed (#66), and since **#548** it is also left **out of the `min`** the all-candidates refusal takes: an unsampled machine no longer sets the wait against a measured machine's drain, and the floor is published only when no candidate on the walk was measured (`routing/scheduler.py::fleet_drain_retry_after`). Since #642 a walk that met only #342's per-credential bound publishes **no hint at all**: the caller is not behind a drain, and #338's clients obey hints, so a number here trained them to wait on a clock that was never blocking them. |
| Waited `queue_wait_timeout_s` (`600`) and lost | `504 queue_timeout`, **terminal** | The row carries the wait that ended. `queue_timeout` is not retried on another server: the caller has already paid that wait, and queueing elsewhere would double a wait the client may no longer have. Terminality is the shape of the **fleet** line rather than a leftover from the per-machine queues it preceded — #393 is the ticket that moved the queue, and SPEC-Q3 rules on the moved queue: in one line the waiter already contested every machine it may run on, so the 504 is a fleet verdict and there is no second line to join. Since **#805** the refusal also carries #362's drain estimate as `Retry-After` — `queue_full_hint` on the **fleet** line read after this caller's `cancel_waiter`, so the depth named is the line a retry would rejoin behind, not the one this wait stood in — because the caller that has just paid the longest wait this door gives out is the caller most entitled to know what is still in front of it; #730 measured six retries that each paid 300.0 s and got nothing back but a code. Nothing is published when the estimate is the 1-second floor (no served sample, or this caller was the whole line), which is #642's rule for a hint that is not the clock blocking you: `Retry-After: 1` at the end of `queue_wait_timeout_s` is what a client obeys, and #338 counted what following it writes to the ledger. The caller is **not** put back in the line: a retry is a new arrival at the back, per SPEC-Q1 (that was option B in #805, rejected). |
| The request's **own ceiling** (`request_timeout_s`, `3600`) ran out | `504 request_timeout`, **terminal** | #616: one ceiling over the sum of a request's queue wait and every engine attempt it was given, where the two windows used to be free relative to each other (`queue_wait_timeout_s` 600 s + `tunnel_head_timeout_s` 300 s per attempt + #104's pause ≈ twenty minutes held on one caller's behalf). **The router ended the wait**, so the code is not `upstream_timeout` and no machine is blamed; and it carries **no `Retry-After`**, because a retry rejoins the line at the back and pays it fresh (#642's rule for a hint that is not the clock holding you). Which row it writes follows the decision, not the clock: a null-server refusal (#133) where the walk had a candidate left and no time to start it, and an attempt row naming the machine (`status` 0, `count_error=False`) where an engine really was asked and spent the time. It never cuts an answer that has begun — the clamp is on the wait for a response **head** (`_head_within_patience`), never on a body read. Since **#877** the same is true of a realtime turn, which takes the ceiling per `response.create` and is refused with an `error` event whose code is `request_timeout` (`/v1/realtime`, §12): the row rule carries over unchanged, because the two doors share the helper and the decision, and only the transport differs. SPEC-Q5. |
| The server was **switched off** while waiting | `503 server_offline`, terminal, for the waiters with no other live machine; the others stay in the line and are awarded elsewhere | #406's cut: a disable releases the callers parked on that machine at the instant of the switch, by the same rule and with the same refusal as a machine that stopped answering — see the bullet in §6 and §12 |
| The server died while waiting | `503 server_offline`, terminal | Only the tunnel path noticed a machine dying until #406: the health loop's `degraded` flip now ends the waits of the parked callers with no other live machine in their `allowed` set, while a waiter that has a live alternative keeps waiting for #497's award. |
| The client hung up **while queued** | `499 client_cancelled` | #169: the waiter is cancelled out of the queue immediately, so queue capacity and warm-up effort go to callers still present. No engine attempt, no pin or last-used side effect. |

Who is waiting, for which model, and for how long is readable live at
`GET /admin/api/v1/analytics/queue` (#314). `scheduler_registry.backlog_by_model()` groups waiters by
**the model they target**, across every server, most-urgent first — the shape a capacity decision
needs, not a queue depth per machine. It is read by the queue view, by #333's starvation floor, and by
#334's pre-warm; it is deliberately not on the request path. #400's quiet-period floor is **not** one of
those readers: a quiet wait is by construction on one machine, so it is read cheaply from that machine's
own queue (`ServerScheduler.oldest_wait_s`), not from the fleet scan.

**#315's shadow measures the alternative queue and dispatches nothing** (`backlog_shadow_enabled`,
`true`). At each freed slot `SchedulerRegistry.shared_backlog_pick` reads the fleet's one queue for
the best-ranked live waiter whose allowed-server rule permits this machine and whose model this machine
may take now, in plain `(rank, enqueue_time, seq)` order with no owner rung — #315's one shared backlog,
computed from the waiters the router already holds rather than from a parallel copy that would measure
its own bookkeeping. The allowed-server rule is recorded on the waiter at enqueue (`QueueEntry.allowed`,
the candidate list §4 built for it); a hard route is already inside it, a `<server>/` prefix or a
`previous_response_id` turn each yielding one machine, while a pin is deliberately not subtracted,
because §6.4's pin is a preference. A waiter with no recorded rule is not a candidate at all: an unknown
rule is neither an exclusion nor a guess (#66).

`routing/shared_backlog` then compares that pick with the waiter this machine's selection chose, and
books the difference on the waiter's log row (§10). Each verdict names the rule whose removal made the
two picks differ, so the evidence separates the design's four policy questions instead of counting them
as one disagreement:

The reason a verdict is **not** inferred from the two queue positions afterwards: `SchedulerRegistry`
asks the scheduler which branch handed the slot to its winner (`_pick_reason`) and maps that branch to a
verdict (`shared_backlog.decide`), in the dispatcher's real order of decision — batch, family, then the
ladder. It decides from the **winner's attributes** (its account, its model, its family), not from what
changed between the two picks. #405 records the three places that difference matters: the `owner_pass`
branch asks only "is the winner the owner's waiter", so it credits the rung whether or not the rung was
what won — since #494 the ladder's owner field sits *inside* a band, so an owner whose rank alone puts it
first still reports `owner_pass`; `cross_server` is what is left after the other three match, so a
same-machine disagreement with an unlisted cause is booked as a cross-machine one; and the family test is
re-run after the pop on a fresh clock. Read the columns as "which branch won", not as "which rule was
worth removing", until #405 lands.

| Verdict | What it says |
| --- | --- |
| `same` | One global queue would have handed the slot to this very request — the baseline, and the only row that makes "the shadow ran and found nothing" distinguishable from "the shadow never ran". |
| `owner_pass` | The winner holds this machine's account and a global queue would have ranked or timed another waiter first — since #494 that is SPEC-P1's **owner rung** visible in the ledger, the one rung a request is lifted on its own machine, not the absolute pass §6.2 gave. `backlog_alt_rank` says whether the other waiter beat it on rank or only on arrival. |
| `batch` | #98 handed the freed slot to the model this engine is batching, ahead of a better-ranked waiter for another model already in flight on it. Removing the batch is what lets two models interleave on an engine that churns when they do. |
| `affinity` | #154's same-family preference deferred the global queue's pick: the churn-versus-starvation trade, priced by nothing here and readable as a rank difference. |
| `cross_server` | The global queue preferred a waiter sitting in **another machine's** queue, purely on rank or arrival. That is the locality cost #315 existed to measure, and **#497 removed the shape it described**: the award is fleet-wide now, so the pop searches the same population the counterfactual does and names the same waiter. Until #606 it meant something else — a rival won a turn this machine was holding for a caller parked on a residency hold, and the winner's row blamed queue shape for a wait the residency rule chose. A window showing it is a window reaching back past #497 or past #606 (#605 is why a row cannot say which). |
| `idle_fill` | This machine freed a slot its own queue could not fill while the global backlog held a waiter entitled to it. Booked on the **passed-over** waiter's row, because there is no winner row to carry it; on a pre-#497 `queue_timeout` row it was §6's terminal-wait rule failing in the concrete. Since #497 the only way a pop returns nothing is a capability rule the counterfactual applies as well, so nothing should be booked — and what wrote it instead, until #606 screened a residency hold owed to this machine out of the counterfactual, was precisely that hold: `router.example` booked 343 of 990 evaluated awards as this verdict in 24 h, 342 of them naming a model resident on the very machine asked, which is the pair the caller is waiting for and not capacity that went unused. A refusal carries no verdict at all today. |

**A waiter carries one verdict.** The first disagreement it was given sticks: a later freed slot cannot
re-mark it (`_note_backlog_shadow`'s `if target.shadow is not None: return`), on the reasoning that
re-marking on every later slot would report the *last* miss rather than the first. So the row is
evidence about the **first** slot that disagreed about this request, not about the slot its
`queue_wait_ms` ended on.

What the shadow keeps is what today's dispatcher knows about the **machine** — #98's model gate and
#103's probe window, so which models are admissible at all never shows up as a difference, and since #606
a residency hold owed to this machine (`_stand_owed`), so a caller the machine is deliberately parking for
one is not counted as a waiter it was kept from — and what it
drops is queue shape: which machine the waiter was admitted against, the ladder's owner rung, the batch
order, and the family preference. What it
**could not** say, until #397, was whether this machine's engine could have *begun* the preferred
waiter's model: #305's third axis lived in `routing/warmth` and the scheduler must not reach into it, so
every verdict above was a reachability claim and an `idle_fill` row could not tell an under-used machine
from one that was idle for a reason.

**#397 adds the fact, and the shadow only reports it** (`routing/startability.py`). `warmth` pushes its
per-(machine, model) state into `SchedulerRegistry.load_states` at the points its own state moves — a
warm proof, an engine `LOADED`/`LOADING`/`not-loaded`, a #333 ping-pong hold, a #312 load failure — and
each push carries **the deadline warmth holds alongside the claim**, so the copy cannot outlive the
claim it mirrors: when the original's expiry ends, so does the mirror's, and `warmth.reset()` and
`invalidate_server` move both. `SchedulerRegistry.startability(server_id, model)` is then the one door
to the answer — synchronous, no engine call, no database read, and readable for a machine that has no
scheduler yet, which is #366's point that residency is learnable from the health cycle alone.

Seven states, because a dispatcher acts on them differently:

| State | What it means | Where it came from |
| --- | --- | --- |
| `resident` | Would start this instant, no load paid | A served dispatch or answered probe (`warm_valid_s`), the engine's own `LOADED`, or the model being in flight on this machine right now — the third residency source #333's guard decides with |
| `loading` | Being brought up; grants nothing, not even a free slot | The engine's `loading`, or #103's warm probe in flight (rule 16) |
| `loadable` | Positively known not resident, and nothing refuses the load; `est_load_ms` prices it | The engine's `not-loaded`, or a single-model swap the router observed push it out (#226) |
| `held` | Not resident, and #333's ping-pong guard currently refuses to reload it; `retry_after_s` is the rest of the hold | `model_swap_cooldown_s` |
| `quiet` | Not resident, and this machine's resident model still has a claim on the machine — its idle grace has not run out, or its lease has (`model_lease_idle_release_s` / `model_lease_s`, #400 bounded by #478); `retry_after_s` is the rest of the wait, and unlike the two rows around it this wait is a **queue wait**, never a refusal | `model_lease_idle_release_s`, capped by `model_lease_s` |
| `refused` | This machine failed to bring it up inside #312's window; asking again now repeats the failure | `warm_cooldown_s` |
| `unknown` | No fact at all. On the families #375 left unknown (vLLM, llama.cpp, hosted OpenAI-compatible) this is the **permanent** state until a probe or a served dispatch; on oMLX and LM Studio a served dispatch leaves an inferred resident, so `unknown` there means only "nothing has been served here yet" | Nothing |

`unknown` is never folded into `loadable`. #375 is answered (maintainer, 2026-11-18, comment 13394): on
**oMLX and LM Studio** the model this machine last answered with *is* a residency fact — resident until
evidence says otherwise — because those are the families that cannot be asked what they hold, and #366
measured what a machine that stops reporting costs (`7600`: a 5th swap booked inside a window capped at
4). On vLLM and hosted endpoints the same claim stays a guess, which is what #66 refuses. Either way a
wrong guess costs one bounce to the next candidate, never a wait. Nor does
`loadable` count as ready: rule 9's wording is that *a load dwarfs generation speed*, so a dispatcher
that treats "one load away" as "startable now" is the dispatcher #9/#103 were written against. Nor does
an engine saying the model is **absent** lift a `held` or a `quiet`: both are router decisions ("not
worth paying that swap back yet", "not worth paying it yet, and I will ask again when this machine goes
quiet"), absence is an engine fact ("it is not in there"), and the second is what the first two were
written about — so only the guard's own release, the hold's or the quiet period's expiry, or
`invalidate_server` takes a machine off them. `quiet` is also the one state whose deadline **moves**:
#400 measures it from the last thing this machine served, so every serve re-stamps every quiet claim on
that machine, and a copy that kept the original deadline would release a wait the rule has not finished.
Two things are deliberately **not** in the projection, because both would
be a decision rather than a fact:
#333's per-machine swap **rate** cap (a budget across models, not a fact about this pair — it stays where
it is decided, in `warmth.swap_guard_holds`), and capacity (`headroom`, `queue_full`, which answer a
different question and stay the scheduler's own arithmetic).

The shadow records the state (`backlog_alt_startable`, §10) and **never filters on it**: the pick a
verdict describes is the pick #315 defined, so rows written before #397 and rows written after it read in
the same histogram, and a shadow that dropped the un-startable cases would be a routing change wearing a
measurement's clothes. #345's volunteer act and #393's award order are the callers that would *decide*
with it, and both are sequenced behind #397 for exactly that reason. **Neither decides with it today, and
#393's half is now a hold rather than a backlog item** (#393 comment 27443, maintainer, 2026-12-20): an
award that consulted startability changes who wins a freed slot, so it waits for evidence, and the ruling
names what would fire it — #345's multi-model machine arriving with real swap pressure, or a live window
showing `cross_server` disagreement where the alternate is *not* already resident — with the act
itself one focused commit judged against the evidence that fired it. On the measured fleet there is nothing
to decide yet: a day of rows reads 967 `resident` and 1 `unknown` against zero loading, loadable, held,
quiet and refused.

Three of these verdicts are gated on the fleet's **shape**, not on its load, so a zero against them is a
statement about the deployment before it is one about the queue. Measured on the #370 `sim_engine` rig
while gathering #393's evidence, where the first two passes booked *nothing* but `same` at high load and
the rows only appeared once the rig changed:

* `cross_server` and `idle_fill` both need a waiter parked in one machine's queue that is **allowed** on
  another. A `<server>/model` id is a hard route, so §4 yields one candidate, so the allowed-server rule
  recorded at enqueue (`QueueEntry.allowed`) is a singleton — and at any load level neither row can appear.
  Only a bare model id that §4 resolves to two or more machines can produce them. (`idle_fill` really is
  gated that way. `cross_server` describes that cause and needs it, but the branch that writes it does not
  check it — #405.) Since #497 they need a second thing: a build older than #497, or one older than #606.
  The award searches the population the counterfactual searches, so the locality difference they were named
  for cannot occur, and the residency hold that went on writing them until #606 is screened out of the
  counterfactual exactly as the pops screen it.
* `batch` and `affinity` both need `single_model_mode` on: #98's busy branch requires a model already in
  flight on the machine, and `_prefers_family` asks the flag directly. A fleet that is entirely
  multi-model cannot show these two, just as a fleet that is entirely single-model cannot show the two
  above it. No one fleet shape shows all four.
* `owner_pass` needs more than one account owning machines. `_pick_reason`'s first branch is
  `entry.user_id == self.owner_id`, so on a fleet where one account owns every machine every pick is an
  owner pick, every disagreement is booked `owner_pass`, and the `cross_server` branch below it is
  unreachable whatever actually caused the difference.

Realtime turns stay out of the counterfactual (#270): they record no allowed-server rule, so a shared
backlog is not claimed to dispatch them.

Realtime sockets and the turn backlog hold slots without being requests (#270:
`realtime_max_sessions_per_key` `8`, `realtime_max_sessions_per_ip` `0` = off,
`realtime_max_queued_events` `32`). A realtime turn takes a slot the same way and releases it on every
arm; the queue's refusals are terminal for the turn exactly as they are for HTTP.

## 7. Warm handoff on a single-model engine

`routing/warmth.py`. `warm_guard_enabled` (`true`) holds traffic out of the model-swap window, where a
single-model engine rejects everything in milliseconds — the 2026-10-20 soak measured 951 × 500 at ~11 ms
on a single-model LM Studio host. Turning it off means "route exactly as before #103": the gate's own
reads, its cooldowns, its swap memories, its counters and its log lines all stop — nothing keeps a
bookkeeping trail behind a guard that is not reading it.

Two things **do** survive that switch, and both are the sort of thing that surprises an operator who
flips it to stop a refusal:

* **#312's load-failure memory keeps acting.** The candidate walk consults `warmth.load_failed` with no
  test of the flag (`proxy/router.py:2046`), so a pair remembered while the guard was on is still passed
  over — and can still produce `503 model_load_failed`, a refusal class this switch is documented not to
  introduce — for up to `warm_cooldown_s` (`30`) after it is flipped. The memory ends on evidence
  (proved resident, served, probed, `invalidate_server`), not on the switch.
* **Tier 3's residency bookkeeping keeps running.** `warmth.confirm` on a served dispatch and
  `warmth.demote` on an instant 5xx are called with no test of the flag, which is what keeps the warm
  flags, the stored verdicts and #397's projection current on a fleet whose gate is off. That asymmetry
  is deliberate — the switch turns off a *decision*, not the router's knowledge — but it means "route
  exactly as before #103" is true of the admission path and not of the ledger.

**Where it runs.** Only on a `single_model_mode` server, only for a request with a body and a resolved
model, and only on the generation paths in `_WARM_GATE_PATHS`: chat, completions, embeddings,
messages, and `count_tokens`. **Realtime turns never run it** — a socket turn has no single probe
payload to warm on, and its row's `warm_gate_ms` is null.

**Tier 1 — read the engine.** Where the engine publishes load state (LM Studio's per-model `state`,
Ollama's `/api/ps`), the router reads it, cached for `warm_state_cache_s` (`2`) and serialised so a
queue of arrivals cannot turn admission into a GET storm. `loaded` → admit. `loading` → **wait it
out** for `warm_wait_timeout_s` (`120`, #312 raised it from 60 because a real load is longer than the
queue wait was then — with the ceiling at 600 s since #409 that premise is inverted, and **#410** ruled
(2026-12-13, option B) that these bounds do not rise to meet it: 120 s and 180 s stand, the inverted
ladder is an accepted tuning state, and the live ledger answers whether three minutes is the right
number by counting `loading_timeout` firings rather than by raising the bounds, which would let a
wedged engine hold a caller for fifteen minutes), polling until resident; an expired wait records a load
failure (§below) rather than guessing. **Two records come out of that read, on purpose (#366).** The
cache above is the gate's
promise — fresh enough to admit traffic without asking again — so only a read taken for an admission may
write it. The other record is the plain residency fact, and the discovery cycle's read writes that one
too: it already happens every `health_check_interval_s` (`60`) at no extra cost on the wire, and what the
engine said about what it holds is a better answer than no answer. Without that second record a machine
nobody had routed to for a while looked empty to #333's guard, which is how a swap got past the cap
(§7 item 3). A read that left the engine before a correction the router made itself — a swap, an instant
refusal — is dropped rather than recorded (#226), and the next cycle's read wins.

**Tier 2 — probe.** An opaque engine gets an internal 1-token request on the target path, on the same
wire as the client's request (#163); on a JIT engine that probe *is* the load (`warm_probe_timeout_s`
`180`). The one path that does not probe on its own route is `count_tokens`: a count does no inference
and must not be what loads a JIT model, so the gate warms through `/v1/messages` and the count follows
once the model is actually resident (`proxy/router.py:2266`). One swap window per engine: probes are
single-flight, and an arrival for another model waits behind the running probe for
`warm_probe_wait_s` (`45`) then re-evaluates — waiting the bound out is
`probe_busy`, which spends no engine round trip. A model proven warm is trusted for `warm_valid_s`
(`120`), which ends immediately when a different model is served.

`ensure_warm` answers with one of these, and the caller's behaviour follows the answer:

| Verdict | Admit? | What the walk does |
| --- | --- | --- |
| `guard_off` | yes | switch off — route as before #103 |
| `warm` / `native_loaded` / `native_warmed` | yes | resident, or resident by the time the wait ended |
| `probed` | yes | the probe answered below 400 |
| `probe_4xx_warm` | yes | the engine spent more than `warm_instant_failure_ms` (`150`) on the warmup payload: it loaded, it only rejected the synthetic body |
| `probe_refused` | yes | a **fast** 4xx means the engine answers HTTP but not this probe shape — not a warmth verdict, so the real request goes through and the engine answers the client directly |
| `cooldown` | no | probe cooldown, `warm_cooldown_s` (`30`) |
| `loading_timeout` | no | the engine said `loading` and `warm_wait_timeout_s` ran out; this records a load failure |
| `probe_busy` | no | another model's probe owns the engine and `warm_probe_wait_s` ran out |
| `probe_failed` | no | 5xx or transport failure. The mid-swap signature is a **fast 5xx** — status ≥ 500 *and* back inside `warm_instant_failure_ms` (`150`) — and that one is not a broken engine: it cools for `warm_busy_cooldown_s` (`3`) and is never remembered as a load failure (#181). A fast transport failure or connection refused has no status to read, so it counts as a real failure: the long `warm_cooldown_s` and #312's memory |
| `key_unreadable` | no | **not a warmth verdict** (#247): the stored engine credential cannot be decrypted, so the probe never reached the engine. Answered as a named configuration fault, never as "warming" |

**Things that decline a candidate before its slot is even taken.** Four of them, each costing no queue
time, no probe, no engine round trip and no attempt row:

1. **Route-gap memory** (#233): this process has already been told "no such route" by that engine on
   that path. Nothing ages it out — the engine's verdict is re-derived by a family or version change
   or by *Refresh models*, so a steady server keeps the answer and keeps not asking.
2. **Load-failure memory** (#312): a probe that spent real time and failed, or an expired load-wait,
   marks that server-and-model pair for `warm_cooldown_s`. Dispatch passes the machine over, so a
   queue of waiters pays **one** doomed load instead of one each. The memory ends on evidence, not
   only on its clock: the model proved resident, a served request, a probe that answered, or
   `invalidate_server` (rediscovery after an outage, an agent reconnecting). An instant swap-signature
   refusal is never remembered.
3. **The swap cooldown** (#333): serving this request would mean evicting a model the machine holds,
   and either the ping-pong hold (`model_swap_cooldown_s`, `60`) or the swap-rate cap
   (`model_swap_cooldown_max_swaps` `12` per `model_swap_cooldown_window_s` `300`) says not yet. Two
   guards decide nothing when there is nothing to evict — a load that pushes out no model is not a
   swap — and a load that evicts nothing is booked as a first load, not as a swap. **Each guard gives
   way on its own test, and they are not the same test:**
   * the ping-pong hold releases to a waiter on that machine for that model that has already waited at
     least as long as the hold has left to run — #333's starvation floor, read through #314's backlog
     (`warmth.py:661`; compared against the **remaining** hold, because a waiter cannot outlive
     `queue_wait_timeout_s` and a floor measured against the whole cooldown would be a guard that never
     fires on the default fleet);
   * the rate cap releases when **this machine has served nothing for a whole window**
     (`warmth.py:836`): what the cap protects is a cache nobody is using, so it stops protecting one.
     No waiter is consulted there, and when the cap does refuse, the hint it gives is the moment the
     oldest swap leaves the window rather than the floor of 1 that #362 measured the cost of.
   A swap that both #333 axes allow is then put to #400's quiet period, which has the last word (§below).
   **What counts as resident** is the union of three facts, and all three have to be current for the cap
   to mean anything (#366): this process's warm flags, the engine's own load-state answer, and the models
   in flight on the scheduler. A guard that reads only expired memory decides there is no swap to bound
   on a machine that is holding a model — measured on `7600` on 2026-11-06, where a 170 s quiet gap let
   #334's idle pre-warm book a **5th swap inside a window capped at 4**. Serving a model also corrects
   the cached native read for every model this swap pushed out, including the ones the engine had claimed
   but this process had never proved warm: the rival set has to be the engine's current one in both
   directions, or the guard refuses a load over a model that is already gone.

   **What a hold costs the caller can now be priced, where a deployment asks it to be** (#381, ruling
   comment 27428). Until here, a hold decided on clocks alone: the machine is passed over and the
   caller either pays a start elsewhere or is refused. `warm_wait_enforce_enabled` (off by default)
   puts #475's start-vs-wait comparison in front of the pass-over — read for **this** machine and this
   request, through the same `routing/warm_wait.py::observe` the shadow writes its columns with, so no
   second arithmetic of the same comparison exists. The two figures are this decision's own. The wait is
   the **rest of the hold** — the same number the refusal branch publishes as `Retry-After`, so the two
   branches quote one clock — and the cost is #165's rate over the chain the conversation instrument
   measured. It is *not* that machine's drain projection, which is what the shadow's wait side is: the
   shadow's spared machine is resident and running, while this pair is refused for a deadline, and pricing
   an idle held box by its drain would read every hold in the fleet as "waiting is cheap". Where that says
   waiting here is cheaper, the machine is **kept** and the request
   is admitted to its queue, exactly as #400's quiet period admits a request below: the caller pays
   `queue_wait_ms`, `acquire_slot` parks it while the hold runs, and the dispatcher hands it the slot
   when the hold lapses. Nothing in the dispatcher changes, so the ping-pong `held` claim still declines
   the award for the rest of the hold — the wait the price test calls cheap *is* the wait the hold
   imposes — and no caller overtakes anyone who was already waiting (#122). Where it says starting
   elsewhere is cheaper, or where the rebuild cannot be priced (no instrumented chain to measure), the
   pass-over below is exactly what it has always been: every remaining candidate is still tried, so the
   defer is a fall-through to another machine, not a bin (#876). This adds an
   input to the hold and can only defer a swap *less* often than the cooldown did; it never shortens a
   window, never lengthens the grace, and leaves the terminal `503 model_swap_cooldown` with #362's
   honest `Retry-After` as the answer once no other candidate could take the request this instant.
4. **A proven-absent route** (#327/#330) — excluded at eligibility (§4), so it never reaches the walk.

**These windows report their own value (#718).** `GET /admin/api/v1/analytics/cooldowns` reads a period
and prints, for each of them, what it held back and what that was followed by. The swap window's
**ask-back** — the gap from a refusal until that same machine served that same model again — is the
interval a `model_swap_cooldown_s` has to beat; a gap *shorter* than the window says the hold released on
its own test or the model was resident after all. The rate axis is read from shape rather than from the
period total, because the cap only ever counts inside its own window: `peak_exclusions_in_window` is the
most one machine was held back within a single `model_swap_cooldown_window_s` anywhere in the period,
which is the figure comparable with `model_swap_cooldown_max_swaps`, and a peak nowhere near the cap says
that axis was inert however busy the fleet looked. The load-failure window reports the outcome of the
first attempt after each refusal it caused, and the pin-flip window re-prints the displacement shadow's
`no_alt` split — callers starved with nowhere to move against callers merely late — and, where its
population exists, `suppressed_rate` (#864: on a fleet where each model lives on one server that rate is
`None` for as long as the fleet lasts, which means the window was never *asked*, not that it never
limited anything).

Which machine a refusal belongs to is read out of `admission_note` (#341), not out of the row's
`server_id`: a cooldown refusal is an out-of-queue refusal (#133), so its row has no machine at all —
nothing waited and nothing was tried — and the note's `server_id:reason` pairs are the router's only
record of which hosts this window kept out. One refusal can hold out a whole candidate list, so the
report counts **exclusions** per machine beside the refusal total, and says how many refusals named no
machine and how many notes the 240-char bound cut short, rather than letting a partial list stand for a
complete one. The two windows that leave no ledger row at all are read from the process that does the
holding instead: `warm_busy_cooldown_s` from `routing/warmth`'s mid-swap instrument — verdicts seen,
attempts passed over, extra probes paid while the engine stayed wedged, and the gap until that machine
served the model again — and `notify_spike_cooldown_s` from the spike detector's tally of alerts fired
and surges suppressed. Both are reported as `scope: process` beside the instant counting started, and
named again in `process_scope`, because a restart erases them: a period that spans one sees that
restart's share, and a detector that never ran is reported as never having run rather than as
suppressing nothing (#66). The report measures; it decides nothing, and every value stays the
operator's to set.

**The fifth rule about a swap defers it instead of declining it (#400), and now also bounds it
(#478).** A model this machine has served is not pushed out for another model until it has served
nothing for `model_lease_idle_release_s` (`60`), so the resident model gets the window in which the next
request it could have served warm would have arrived, rather than losing its cache to whichever caller
happened to arrive first. Placement is measured, not inferred: three days of #344's eviction shadow on
this fleet weighed about a thousand candidate swaps and found **629 that should not have happened** — 338
of them because the resident model was serving at that very moment, 178 already held by #333, 99 whose
price was too high, 14 wanted by a waiter still on that machine — against **335 worth paying**, and the
remainder with no measurement to price them on. The largest single reason not to evict was that the
resident was *busy now*, which is the fact this rule turns into a wait instead of a veto.

Unlike the four above, a quiet period passes no machine over and produces no refusal. The request is
admitted to that machine's **queue** like any other busy-server wait — `queue_wait_ms` on its row, and
`504 queue_timeout` only if it waits past `queue_wait_timeout_s` — and the dispatcher hands it the slot
when the deadline runs out. It has to bind at the dispatch as well as in the walk, because the eviction
happens there: a waiter that reached this machine's queue before the rule had anything to say about it
would otherwise be granted the freed slot and walk straight into the eviction. So the wait is mirrored as
`quiet` (§6), and a machine left idle by it re-runs its own dispatcher at the deadline — nothing else
would, since an idle machine has no release coming and no arrival may be assumed. #344's eviction shadow
keeps its meaning through this: a swap the quiet period defers is **priced**, never written as #333's
`cooldown` veto, because the eviction is what the row goes on to pay.

Two numbers keep the guard from becoming the thing it protects against. The idle grace **restarts** on
every serve, so a resident model with steady traffic is not evicted the moment the *first* window expires;
and the hold releases early when a waiter on that machine has already waited as long as this claim's floor
asks it to wait — #333's starvation floor, read from this machine's own queue. Which number that floor is
depends on what is holding the machine (#478): while the resident is **still being asked for** — a turn in
flight on it, or a waiter parked for it — the floor is the whole `model_lease_s`, because a grace deadline
moves with every served turn and a floor measured on it would release the rival at the grace on every hand,
which is the rotating churn with a longer name. When the resident is quiet, the floor is the grace's own
remaining time, exactly as #400 wrote it. On the scaled rig that difference is the whole result: the same
one-slot box, two continuously-wanted models, changed resident model every 0.66 s against a 1.80 s lease
under the grace-sized floor and **1.97 s** under the lease-sized one.

The lease is the half that does not restart (#478): every claim this machine mirrors is capped at
`lease_taken_at + model_lease_s`, so a model that has been loaded for its lease is pushed out **while its
own traffic is still arriving** and the machine goes to the next model with demand on it. That cap is the
ceiling #386 ruling 4 asked for and #400 did not build — before it, the renewal meant a resident with
uninterrupted demand held a machine for exactly as long as its traffic arrived, and `SPEC-M1`'s "a model
runs for a bounded slice" had only its draining half. The lease clock starts when a model's claim starts (a
served dispatch that finds the model already resident does not renew it) and stops when a swap pushes the
model out, so a re-load starts a fresh claim instead of inheriting an expired one.

**A claim is now written, not only renewed (#478).** Serving a model on a `single_model_mode` machine walks
that machine's own waiters and opens a `quiet` claim for every model they want that is neither proven
resident here nor already mid-probe — the waiters a lease is about, named at the one instant that knows who
is standing there. Before this, a claim existed only where a candidate walk happened to ask about that pair,
so a waiter that parked **first** had no claim at all: the machine's residency moved under it, nothing had
been written about it, and the dispatcher handed it the freed slot and the engine paid the eviction the rule
exists to defer. That was #400's own original finding — on a one-slot machine with a queue the guard bounded
nothing that mattered — and it is why the lease tests stayed red after the bound shipped. Waiters parked on
*other* machines are not in that read: under #497's fleet award one of them can win a slot here and commit
this machine to a swap, and whether the lease reaches that far is #499's open question rather than something
this read decides. The guard is consulted **last**, only after both #333 axes
would allow the swap, so a pair already refused on its cooldown or its rate cap keeps the reason, the hint
and the `503` shape it had before this rule existed. `model_lease_idle_release_s: 0` turns the hold off, and
so does `warm_guard_enabled`; `model_lease_s: 0` leaves the grace as the only bound. The swap-rate cap's own
default moved from `4` to `12` in the same change (#400): the quiet period was what protected a resident
model's cache, so the cap became the backstop for pathological churn only (the 2026-11-05 run that made 99
swaps in 1 200 s is ~25 per window; the run this fleet calls healthy is ~1.3). A 12-per-300 s cap permits a
swap every 25 s, which is looser than a 180 s lease, so the lease is what `SPEC-M4`'s prevention now rests
on and the cap stays where it is as the backstop.

**The rotation-lease shadow (#381 Phase 1) measures that grace, and changes nothing.** `routing/lease.py`,
`lease_shadow_enabled` (`true`) — the one shadow in this fleet that defaults on, because the deployment
producing these intervals is a container nobody can shell into and a measurement that waits for someone
to open a Settings page is a measurement that does not happen. At the same instant the guard above decides,
the shadow records what a **lease** rule would have said: of the models this machine's traffic moves
between, which one it holds now and would be kept on or released from (`shadow_lease_owner`), how much of
its claim was still running when this caller asked for the other one — the shorter of the idle grace and the
lease (#478) (`shadow_lease_hold_ms`), the waiting on this machine that answer
would spend (`shadow_lease_wait_ms`, `shadow_lease_waiters`), and how long the machine has been on its
current owner (`shadow_lease_age_ms`).

One of those six is the reason the phase exists. When the machine is asked straight back to the model its
**own most recent swap** let go, `shadow_lease_age_ms` is not "how long has it been on one model" but the
interval between the two swaps — the ping-pong, measured, with no authored threshold needed to recognise it
because "was this model dropped by the last swap" is a fact about the machine. The verdict is `rotation`,
and it **outranks #333's own reason**: on the shipped defaults a swap back inside `model_swap_cooldown_s`
is refused by the ping-pong hold, so filing those rows under `cooldown` would hide every interval a ceiling
has to be chosen from inside a verdict about a different mechanism.

**The ceiling this shadow was written to choose has now been chosen, and it is acting (#478).** #414's
clause — no acting default until a hand-over is priced, because a hand-over costs **swap time plus the
prefill cache it discards** — is reversed by the maintainer's ruling of 2026-11-26, quoted in
`docs/routing-principles.md` (`SPEC-M1`): *"When a model is loaded, it is loaded for X minutes. IF no
requests come in for that model in Y seconds, it can be yielded early. A starting value could be 3
minutes, and 60 seconds grace period."* `model_lease_s` (`180`) and `model_lease_idle_release_s` (`60`)
are those two numbers, and `shadow_lease_hold_ms` is the same `min(...)` the guard defers to, so the
shadow and the acting rule answer from one clock rather than from two. #413's on-demand benchmark is what
prices the lease against a real prefill, #411's calibration is what tunes it, and `scripts/queue_guard.py`
reports the hand-overs a lease produces on the live fleet — the measurement #414 wanted before a number was
authoritative is now the measurement of the number that is.

Routing is identical with the shadow on and off: nothing is held, delayed, reordered or dispatched
differently, and off leaves all six columns NULL rather than showing a rule that declined. The verdict
vocabulary distinguishes which side of the trade a row is on — `burst` (the claim is still running, so the
machine is kept), `rotation` (kept, and asked straight back), `released` (the claim would have kept it and
#400's starvation floor let it go anyway), `granted` (the claim ran out, and the guard agrees — since #478
this is what a row reads when the **lease** expired while the owner's traffic was still arriving),
`cooldown` (#333 refused for its own reason, which is not evidence about the claim), `unknown` (this process
has never seen this machine serve its own resident — a restarted router, or residency from an engine read).

The gate itself runs **after** the slot is granted, and its window is `warm_gate_ms` on the row
(#211): `queue_wait_ms + warm_gate_ms + latency_ms` is the client's wall time. A candidate the gate
held out spent that slot time anyway, and its failure row is where a warming engine's cost becomes
visible per attempt — except that only `probe_failed` writes one, because it is the only hold-out that
touched the engine; the others cost the wait and nothing else (§below, #404). A hold-out also spends one
of the two attempts (`attempts += 1`), though nothing reached an engine, so a **second** hold-out ends
the walk with the budget spent on machines that never saw a byte. The attempt clock is reset after the
gate, so a load never inflates latency, EWMA metrics, or the instant-failure signature.

**A caller that hangs up during that window is its own class (#361, #404).** #322's attempt watch wraps the
two awaits of the dispatched engine call, so the gate's wait has no watcher: on a 2-slot single-model host a
request whose client gave up at 120 s ran the gate to 180 s and left a `502 warm_probe_failed` charged
to a machine that had only been warming (`warm_gate_ms` 180 052, sixty seconds after nobody was
listening). When the wait ends, the router reads the client's disconnect once and records
`499 client_cancelled` for that attempt instead — keeping `server_id` and the real `warm_gate_ms`, the
admission capacity the departed caller cost, and keeping it out of `_faults`. **That read follows the
wait, not the verdict (#404)**: #361 shipped it inside the `probe_failed` branch, which is the verdict its
repro produced, so the gate's other two long waits — `loading_timeout`, which polls out a load the engine
said it was doing for up to `warm_wait_timeout_s` (120 s), and `probe_busy`, queued behind another model's
probe for up to `warm_probe_wait_s` (45 s) — reached the same `slot.release(); attempts += 1; continue`
without looking at the client and left a `503 model_warming` refusal with no machine named. `cooldown` is
deliberately outside the set: it answers instantly from a remembered deadline, so it held nothing for
nobody and there is no wait a caller could have abandoned. What the widening does **not** touch is the
memory `loading_timeout` books on the way out — `warmth.record_load_failure` still runs inside `ensure_warm`
whether or not the caller was there when the wait ended, and whether an abandoned wait should book that
memory at all is #602. **The wait itself is untouched**: it still runs to its own bound. Whether the gate
should hand the slot back is not an open question — #360 asked it and was closed as superseded on
2026-11-18 (comment 13440), because under §5's pool design the warm-up is something the router does **to a
machine** while the caller waits in §6's shared line, so there is no request-owned slot to hand back. This
change holds whichever way #602's answer goes.

**When nothing serves, the caller gets one honest refusal**, chosen in this order — each is a different
promise, and the order is which promise is the truest:
`model_load_failed` (a load was attempted and failed; `Retry-After` is the window left, which is why it
is not `model_warming`) → `model_swap_cooldown` (the router has decided *not* to start a load;
`Retry-After` is the rest of the hold, and whether it was the ping-pong hold or the rate cap is the
operator's fact, not the caller's, #206) → `model_warming` (a load is happening; wait) → `queue_full`
on every candidate → `endpoint_not_supported` → `server_misconfigured` (#247) → the `502` fallback.
**The first two rungs are conditional on nothing having been held out by the warm gate**
(`... and not warm_skipped`, `proxy/router.py:2582` and `:2621`): if *any* candidate in the walk was
declined by the gate, the answer becomes `model_warming` even where every other machine was ruled out by
a remembered load failure or a live swap hold. That precedence is deliberate rather than a rung being
hidden: a gate hold-out says some machine is *inside the warmth window for this request right now* —
loading, cooling from a failed load, or mid-probe for another model — which is a truer answer than "every
load has failed" while one machine has a load in flight. A quiet period (#400) is absent from this list by design: it is the
one swap rule that queues instead of answering, so the wait it causes shows up as `queue_wait_ms`, or as
`queue_timeout` if the caller waits past the router's own patience.
Which machines were declined rides the log line, never the refusal: a shared server's load state is not
a stranger's fact (#206). Each refusal is one null-server row (#133), with its own `admission_note`.

**The idle-time pre-warm (#334) is the one place the router spends engine time for a request that has
not arrived.** `routing/prewarm.py`, off by default (`prewarm_enabled`, `false`) and inert without
`warm_guard_enabled`. Every 30 s (`prewarm_interval_s`) it ranks the models the fleet actually *served*
most inside `prewarm_window_s` (`3600`) — served attempts only, so a refusal never ranks a model and
the loop never ranks its own work — takes the top five, and for each one looks for a `single_model_mode`
machine doing nothing at all: nothing in flight, nothing queued, no probe running, no load cooling.
It never queues (the slot grab is non-blocking), asks nothing of a multi-model engine, and skips any
model with a waiter anywhere — a model with waiters is #312's reactive path, read through #314's
backlog.

The load is **priced before it is paid for**: that exact server-and-model pair's median
`warm_gate_ms` from real served loads. No history is *unpriced*, and unpriced is skipped rather than
tried — an unknown cost is not a cheap one (#66). Above `prewarm_max_warm_ms` (`30000`) the machine is
left alone. A resident is never evicted when a live pin holds it (#344's same rule), when a waiter
wants it, or when it appears in this pass's own demand ranking; a swap that survives those checks is
still judged by #333, and since #400 by the quiet period too — a background job has no business evicting
a model the router would make a real caller wait ten seconds to evict, so a pre-warm inside the window
simply declines and waits for the next pass. One engine ask per model per pass, one ask per machine, at most three machines
put into a cold load per pass. A fast engine refusal or an unreadable key is memoised for
`warm_cooldown_s` so the cadence stops re-asking a question that engine will never answer. Each **ask**
writes one ledger row (§10); declines write none, because nothing reached an engine.

**On-demand benchmarking (#413) is the one place a *person* spends engine time for a number.**
`routing/benchmark.py`, reached from a server card's model table or
`POST /admin/api/v1/servers/{id}/benchmark`, for one (server, model) pair per press. It exists because
everything above prices itself from **observed** traffic: on a `single_model_mode` fleet a model nobody
asked a machine for has no load, prefill or decode figure anywhere, an observed figure is conditional on
whatever the queue depth and residency were when it was taken, and the term a hand-over really costs —
**the prefill cache a swap discards** — cannot be observed at all, because traffic by definition never
re-sends the same prompt across a state change. That term is currently `conv_prefill_ms_per_kchar`
(`250`): a constant standing in for a fact about the hardware.

The measurement is therefore deliberate, and it is a **fixed job** rather than a sample — the same
prompt of `benchmark_prompt_chars` (`4000`) characters and the same `benchmark_output_tokens` (`64`) on
every machine, because two numbers from two machines are only comparable if both were asked the same
question. Three identical non-streaming round trips of that one prompt are timed: the first with
`max_tokens: 1` (it pays any load and a cold prefix), the same request again immediately (it pays
neither), and the prompt again at the fixed output size. Their differences are the figures —
**first − second** is the load plus the discarded prefix cache, **third − second** over the tokens the
engine reports is a decode rate — which is why no new first-token primitive was added: measuring prefill
as a difference of whole round trips cancels the transport's own overhead and avoids a second answer to
"when did the first token arrive" (§10's single-answer rule).

A press is a load, so it is guarded as one. It is refused while the machine has anything in flight or
**queued** — read live from the scheduler, not from the minute-stale `ServerMetrics` snapshot — it holds
the pair on the warm gate's own probe lock (#180) so same-model arrivals wait behind the measurement
instead of being refused, it aborts and marks the run unusable if real traffic arrives mid-measurement,
and `benchmark_max_runs_per_day` (`4`, `0` off) bounds presses per machine per rolling 24 hours for the
reason #338 is a cautionary tale. It writes **no ledger row at all**: the figures go in `modelbenchmark`,
one immutable row per press, because a benchmark probe never enters the proxy and traffic aggregates must
not learn to subtract router-owned rows they were never meant to contain.

**Measured and observed are never averaged, anywhere they are read.** A benchmark runs with nobody
waiting, while every figure the routing rules above spend is a figure *about* contention. The server card
puts the two in adjacent columns and `GET /digest` prints them as separate blocks; the row itself carries
`observed_load_ms` — this pair's median load from traffic at the moment of the run — beside the measured
figures so the disagreement is legible on the row. #411 wants these as calibration input and #381 wants
the discarded-prefix figure for a lease ceiling; whether a measured number may *set* that ceiling is
open, and #414 asks it.


## 8. Upstream call, failover, and the caller leaving

**Two attempts is the budget** (`_MAX_ATTEMPTS`). An upstream `404`/`405`/`406`/`501`, and a `200`
whose top-level body is an `error` object (#231), retried on the next server is what teaches
`proxy/route_gaps.py` that a route is missing (#233) — the fact used to be logged and forgotten, so two
such engines could spend the whole budget before a working one was reached. Marking the gap writes one
`route_gap_noted` info line, and the request whose answer ends a remembered gap writes one
`route_gap_answered` line — nothing is said on the ordinary answered request, where there was no gap to
end. The memory reads back per server at `GET /admin/api/v1/servers/{id}/route-gaps` (#924). All three
exist because the *skip* is silent by design — no row, no queue time, no line — so without the mark this
memory is invisible exactly when an operator needs it: a healthy machine that receives nothing looks like
an idle one. **A 404-shaped `unsupported_endpoint` gap is permanent** (#233), while **a 200+error
`unsupported_error_body` gap expires after 15 minutes** (#925): the mid-swap lie #340 remembers must not
blackhole a healthy host forever, so the expired pair is re-probed and its attempt row reads
`gap_reason: expired`. A served `2xx` still clears either kind for good. What ends a gap is an answer that is not a gap: a served `2xx` (including the moment its
headers arrive), an upstream `4xx` rejection, or a cold-model `503` — and on both doors, the HTTP walk and
the realtime turn, since both send the same chat route (#163). The realtime door clears served and rejected by
sharing the HTTP door's helpers, which is exactly why the rule was invisible there: its cold `503` returns
before any of them, and cleared nothing until #927. A `5xx` or a transport failure clears nothing: neither
says whether the route exists. A 5xx or a connection
failure pauses `failover_backoff_s` (`0.25`) before the next server, so failover never hammers an
engine that is mid-swap.

Upstream patience is `upstream_connect_timeout` (`5`) and `upstream_read_timeout` (`300`). A tunneled
request gets a third patience for its **first bytes** — `tunnel_head_timeout_s` (`300`, #432) — because an
engine that answers a non-streaming request in one piece sends nothing at all, not even headers, until
the whole completion exists; on such an engine that window, not the read timeout, is what bounds how long
an answer may take. It defaults to the read timeout so a tunneled server is never held to a stricter
ceiling than a direct one dialling the same engine. It was `30` and unmovable before #432, which capped a
non-streamed answer near 2,000 output tokens on a 66 tok/s engine and recorded every request past the line
as `transport_error` against a warm server with the model already resident. What it times out now writes
its own class, `upstream_timeout` (#432): the attempt row stays — status 0, on the machine it was asked of,
so the errors-by-class table and the Requests page can still show that a wait happened — but the row enters
neither that server's rolling outcome window nor its fault columns, because an engine that had not finished
composing is not a machine that is unwell, and the same reasoning already keeps #234's route
gaps and #322's abandonments out. **The same fact on a direct dial is the same verdict (#613).** #432's
ruling was about the engine's silence, not the transport, and it always applied to `upstream_read_timeout`
closing on a directly dialled server before its response began — from here that wait writes
`upstream_timeout` with `count_error=False` too, so one llama.cpp box is no longer blamed or excused
depending on how the router reached it. The proof is per attempt, to #432's standard: the walk knows whether
the response had begun when the read window closed, because it marks the moment the head arrives. The
line where it decides is first byte — silence before it is the wait, charged to nobody; a read timeout
after the answer has begun is an answer that stopped, and stays the machine's (`transport_error` on the
walk, `stream_error` on a stream, as before). A wedge is not hidden by any of this: the health probe,
`warm_probe_failed` and the tunnel keepalive still catch a machine that answers nothing at all. The
caller's answer is `504 upstream_timeout`, and its hint names the knob that applies to the request it
refuses — a longer `upstream_read_timeout` is not "raise the tunnel head timeout". The tunnel's refusal
names the window **that request** was held to, because that window rides on the failure rather than being
read off the runtime-editable setting; a direct read timeout carries no window, so its refusal names the
knob and no number — an unnamed window is honest where a wrong one would not be (#432's rule). Within each
mode the wording splits again: a non-streamed request's answer never fit the window and its remedy is
`stream: true` or a longer wait, a streamed request's silence means the engine took the request and sent
nothing. A machine nobody could reach at all keeps its own answer, the 502 `upstream_error`: the two
have different remedies, and a client that cannot tell them apart retries the wrong thing.
A machine that is unreachable does not wait the window out — a dead tunnel link is reported
by the registry's own keepalive — and a caller who walks away is noticed at `client_disconnect_poll_s`.
**This window is per attempt, and it is not the ceiling on a request.** Three of them — wait 300 s,
pause `failover_backoff_s`, wait 300 s again — plus a 600 s queue wait before them sum to about twenty
minutes, and nothing in the build bounded that sum until #616. `request_timeout_s` (`3600`, §6, SPEC-Q5)
now sits over the whole of it, so what a head wait ends at is the **earlier** of the two: the machine's own
window, which writes `upstream_timeout` and blames no one, or the request's patience, which writes
`request_timeout` and says the router stopped the wait (§6's row). `_head_within_patience` clamps the wait
for the head to what the caller has left; it never touches a body read, so an answer that begins inside the
ceiling is delivered whole and the two figures a stream is accounted by stay true of what the caller
received.
An answer the router must hold in memory is bounded by `max_response_body_bytes` (`67108864`, boot-only, #266) and
refused with `502 response_too_large` rather than buffered. Health probes run every
`health_check_interval_s` (`60`) via `GET /v1/models`; `health_failure_threshold` (`3`) consecutive
failures mark a server degraded and exclude it until it recovers (#121). Each real transition — in
either direction, from whichever mechanism wrote it — also records itself as one `server_health_changed`
log line naming its cause (#739; `docs/deployment.md` §7 carries the vocabulary).

**A non-streamed caller can be served from a streamed engine answer** (#434). A server's
`stream_to_upstream` lever — read in one place by `proxy/stream_upstream.py`, where NULL means the engine
family's statement decides and `True`/`False` are the owner's override either way — sends a
`stream: false` request upstream as `stream: true` on the two doors whose chunks map back onto a body
(`/v1/chat/completions`, `/v1/completions`), and `proxy/reassemble.py` puts those chunks back into the one
JSON body the caller asked for. What this changes is the **wait**, not the bytes: an engine that is still
thinking has already sent its headers once it streams, so the caller's wait stops depending on whether that
engine begins its non-streamed response before its answer exists — #432 measured the same 18 s of engine
work as either 0.9 ms or 18.2 s of silence, decided by that one flag. It adds no window of its own: the
reassembly span rides §8's existing patience, as #616's ruling requires, and on a tunneled server with the
lever on `tunnel_head_timeout_s` stops being the ceiling an answer has to fit inside.

Nothing of the exchange reaches the caller (#159's invisibility): the response is one
`application/json` body with the model re-rendered as on every other answer, the row says
`streamed=False` because the caller asked for one body and got one whatever the engine was asked to do, and
the row's token columns are the engine's own `usage` read out of the reassembled body. That last part is
the gate the mechanism is judged by — a body that quietly lost a clause prices an answer that never
happened — so a stream this router cannot put back together is **refused, not shortened**:
`502 stream_not_reassemblable`, terminal for the request on #266's reasoning (the generation is already
paid for, so walking on buys a second full answer for an outcome nobody can predict), attributed to the
machine that sent the stream, with the reason for the refusal in the operator's log and not on the
caller's error (#206). A stream that carried no `usage` at all is not a refusal: the body is served and the
cost columns stay NULL, logged once per answer as `stream_reassembled_without_usage` — that silence is
otherwise indistinguishable from an engine that served zero tokens (#66).

No engine family ships with the lever on. The per-family default is a statement on the adapter
(`EngineAdapter.stream_to_upstream_default` beside the `stream_to_upstream_evidence` that earned it, which
is #329's rule that a claim names machine, version and date), and every family is off today because no
family has been measured for reassembled usage: a server reaches the mechanism only when its owner turns
it on, and a family reaches it as a default only when a probe quotes the measurement. Two guard tests in
`tests/test_stream_to_upstream_flag.py` make a family shipping `on` without that evidence a red run.

**The caller leaving has three states** (#322, extending #169 past the queue — #321 measured 93 % of one
machine's engine time going to clients who had already gone):

* **Connected** — the attempt runs and the engine's answer is the answer.
* **Gone** — polled at `client_disconnect_poll_s` (`0.25`), the same cadence and the same definition of
  "gone" as the queue's watch. A confirmed disconnect closes in #264's capacity-first order (response,
  client, slot — a tunnel transport turns that into the agent's `cancel` frame), records
  `499 client_cancelled` **with its `server_id` and its real latency**, and ends the walk: no failover,
  no fault attempt, no health penalty. It is not written to the metrics registry, because a client
  hanging up says nothing about a machine. What the engine does with a closed connection is the
  engine's business; the obligation ends at closing it, through the tunnel agent as well as directly.
* **No client** — `disconnect_check is None`. A router-authored load (#334's pre-warm) is not a
  disconnect and must never read as one, which would cancel every pre-warm the instant it starts.

Two switches, read per request so a Settings edit applies on the next one:
`cancel_queued_on_disconnect` (`true`, #169) and `cancel_inflight_on_disconnect` (`true`, #322 — which
reversed #169's waiting-phase-only boundary). Streams already did this and are unchanged. A slot
granted a moment before a disconnect poll is outranks the poll: the dispatch is watched instead.
That second switch is scoped to the **engine call**, which is what #361 narrowed its wording to: a slot
granted and then spent inside the warm-handoff gate (§7) is not watched, so the wait runs to
`warm_probe_timeout_s` (`180`) even after its caller has gone. Only its ledger row is corrected —
`499 client_cancelled` carrying `warm_gate_ms`, no `502 warm_probe_failed` and no fault against the
machine. Whether that wait should end early is not an open question either: #360 asked it and was closed as
superseded on 2026-11-18 (comment 13440), because the warm-up belongs to the machine, not to the request.

**The socket door is different, and not by accident.** A realtime client vanishing mid-turn aborts the
upstream and logs the turn as a **completed stream** — there is no `499 client_cancelled` row on that
path, and #322's polling does not run there. That the turn is logged as completed is what makes the
capacity return, because the completed-stream hook is what releases the queue slot: an exit from the turn
that skips it spends one of the server's `max_concurrent` slots for the life of the process, which is how
a healthy idle machine ends up refusing turns it could serve (#901, held by
`tests/test_realtime.py::test_a_turn_abandoned_mid_stream_gives_its_queue_slot_back`). What that door does share with the HTTP one is every fact
about the engine in front of its first delta (#615): a turn is dispatched through the same candidate walk
and the same transport, so a `tunnel_head_timeout_s` expiry writes `upstream_timeout` with
`count_error=False` there too — and since #613 so does a direct server's read window closing before its
first byte — and the socket gets `error` with the streamed wording — the engine took the
turn and sent nothing. A realtime turn is always a streamed turn, so that is the only wording that door
can honestly use, and the generic refusal it used to relay is gone from that path too: it interpolated the
transport failure, which on a tunnel names a server id the client has no business seeing (#206), and no
door of this router quotes a transport failure to a caller any more (#613). Making that sentence true took
two more refusals (#650): the relayed stream's terminal `data:` frame and this door's own turn-closing
`error` event, which had both interpolated the exception and now read the single sentence
`proxy/errors.py::stream_failure_message`. Removing it from the caller without putting it somewhere would
have been the wrong half of the fix, so both write it to the operator's log instead —
`dispatch_transport_failure` when a candidate failed before answering, `engine_stream_died` when a stream
died after it began, each naming the machine and the exception, which is the surface #206 does not
constrain.

**That door takes the #616 ceiling too, once per turn (#877, ruled 2026-12-17 option A).** A
`response.create` takes its own `RequestPatience` from `request_timeout_s` when it enters
`proxy/realtime.py::_run_turn`, so one turn's queue wait and every attempt's wait for a response head spend
a single deadline, exactly as they do at the HTTP door, and the walk stops between candidates when the
deadline is spent rather than starting an engine it has no time for. The hold is not one of the terms: the
#473 residency gate is an act of the HTTP walk, so on this surface the sum the ceiling bounds is the queue
and the head waits, and nothing else.
Two answers of that door are therefore this caller's clock rather than a machine's: the queue's
`request_timeout` refusal instead of a `queue_timeout` it did not wait out, and the head wait's
`request_timeout` instead of `upstream_timeout` — with the same two-row rule #616 drew, because the doors
share the helper: the router's own null-server row (#133) where the walk still had a candidate and no time
for it, and an uncharged attempt row (`status` 0, `count_error=False`) where an engine really was asked. The
turn's answer is an `error` event with the same body an HTTP caller is given, and the socket stays open:
the next turn takes a fresh ceiling, which is what "per turn" rather than "per session" buys, and no session
clock exists to be confused with a limit on how long a conversation may run (§6, SPEC-Q5).

## 9. Prioritisation

`routing/priority.py`. The key's priority tier **bounds** the rank, and the request's `x-priority` header
(default `medium`) orders **within** that tier (#402): three tiers of three, nine ranks, lower dispatches
first.

| key tier | `x-priority: high` | `medium` | `low` |
| --- | --- | --- | --- |
| high | 1 | 2 | 3 |
| medium | 4 | 5 | 6 |
| low | 7 | 8 | 9 |
| *(no key)* | `ANONYMOUS_RANK` (`10`) — the header is ignored (#208) | | |

So the front of a tier is the most urgent a credential can be. A medium-tier key asking loudly reaches 4 and
cannot reach 1–3; a low-tier key shouting cannot pass a high-tier caller that asked politely for `low`, at
3. The header keeps its voice inside the tier — "this one can wait" and "this one is urgent" stay
distinguishable — but it mints no entitlement. Before #402 the table was the cross product of the two
axes, which is how `(low, high)` reached 5, ahead of `(high, low)` at 6. `x-priority` is our own extension,
not an OpenAI field: see `docs/api.md` §3.

A caller with no key has no tier to bound it: it lands on
`ANONYMOUS_RANK` (`10`), below all nine, with its header ignored (#208) — and it is the first traffic to
time out when a server is saturated. Nothing can mint the keyless tier: the REST key schema, the admin
form and the header parser all refuse `anonymous`, so a client cannot demote itself into it.

Priority does **not** select servers. It affects routing in exactly two places: the queue order above,
and #6.1's node affinity inside the score (§5). The server owner's rung (§6, SPEC-P1) is a separate
account privilege, not a rank: it lifts a request one rung inside its own band and never across a band,
so it changes the order within a tier without changing which tier a request competes in. The
ledger records `key_priority` on every row and `request_priority` — null for a keyless request, because
writing the neutral weight it routed on would put a priority in the row that no client asked for (#66).

## 10. What routing records

`models.RequestLog`, written through `routing/log_writer.py`. The columns a routing report must know:

**Most of what follows are shadows, and shadows are temporary.** A shadow records a counterfactual — what
a rule that does not exist yet would have decided — so that the rule can be chosen from this fleet's
traffic instead of from a guess. #633's ruling (2026-12-13) states the lifecycle for them as a class:
**each shadow earns its place by producing the measurement that retires it, and the strip is part of that
decision, not a cleanup owed later.** Two of them have already been read that way and acted: #478 chose
the rotation ceiling from #381's shadow, and #513's displacement triple is the acting half of what #352's
shadow measured. Where a shadow is still waiting to be read, this file says so, and the honest state of
one of them is worth saying before the table: **#355's chain shadow, widened by #633 in this build, has
not yet produced a readable population here, so the re-home decision (#355's next half) is currently being
made with no evidence on this deployment** — the columns before it were NULL on every one of 14,142 rows in
the last read window because the trigger they needed was a `previous_response_id`, which this fleet's
clients do not send.

| Column | What it says |
| --- | --- |
| `error_class` | Why the request ended, in one of the router's own names — see below. |
| `admission_note` | #341: which hosts were ruled out and under which rule (`route(origin-answer)`, `capability(tools,vision)`, `offline(disabled)`, `tripped`, `load_failed`, `swap_cooldown`, `queue_full`, `warming`, …), rendered in a fixed order so identical refusals collapse into one Analytics group. A rule may carry its evidence in parentheses, and the code before the `(` is what orders and groups it (#938: a machine the operator switched off reads `offline(disabled)` rather than the bare `offline` that #934 misread as a lost tunnel, so grouping is byte-for-byte what it was). Null means nothing was ruled out, which is a different fact from an empty string. |
| `queue_full_skipped_ids` | #609: #314's hop on the row the hop **produced** — the `server_id`s this request's walk was refused at with `queue_full` and then walked past, in the order #341's note renders them, space-separated and bounded with `(+N more)`. Since #876 it also names a machine the walk **stepped past at the park point**, which refused nothing: its slot was gone and a candidate still ahead could begin the request, so the row's `queue_wait_ms` is 0 and the machine in this column is the one that could not take it. Written on dispatch rows only: the out-of-queue refusals already name the same machines inside `admission_note`, so writing them here too would count one admission twice. Null means no hop happened, or a router older than this column (#66: the two are not separable from the row). What it cannot say is stated with it: `queue_wait_ms` on the same row is the wait at the machine that **took** the request, so the failed admission at the other has no price here, and whether a hop costs the caller anything is still unmeasured. Masked on another account's row like `flip_pinned_server_id` (#206): the machines named are not that row's server. |
| `queue_bound` | #642: **which depth bound refused this caller** — `fleet` for `queue_global_depth`, `per_key` for #342's `queue_per_key_depth`. Both bounds answer the one `503 queue_full` class #393 comment 13464 ruled them to, so the class cannot say what was full, and the two answers want different fixes from different people: the fleet's line is capacity, one credential's share is that key's `waiting_bound` exception. Written from the exception the scheduler raised (`proxy/errors.QueueDepthRefusal`), never inferred from the refusal's wording. Refusal rows only: #314's hop writes no refusal row, so a served row that walked past a full machine names nothing here — the queue that was deeper at a moment nobody sampled is not a fact this router asserts (#66). Null means the row is not a depth refusal, including the three refusals that *waited* (a queued caller was admitted past both bounds), or a router older than this column. Not masked: a rule is not an identity (#206). `routing_digest`'s `queue_bounds` and `scripts/queue_guard.py`'s SPEC-R1 check read it, and #642 is why the per-key refusal publishes no `Retry-After` at all. |
| `queue_wait_ms` | Time waiting for a slot: 0 on a non-blocking grab, >0 when queued. Since #531 it is the **sum** of the waits on a request the residency re-ask sent back through the queue after a fleet award — the caller really did wait twice, and reporting only the last wait would hide the latency it paid. |
| `warm_gate_ms` | The warm handoff's window on that attempt (#211). Null when no gate ran, 0 when the engine was already resident. |
| `router_flip`, `router_gate_estimate_ms` | #1102's router-derived instrument for machines without the warm gate (`single_model_mode` off). `router_flip` is the counter-read predicate from `routing/last_used.py`: true when this dispatch followed a different model than the machine's previous successful turn, false when the previous model matched (or none was known yet), and NULL when the question was not asked — a gated machine, an unresolved candidate, or a non-dispatch row. On a gate-less machine whose successful flip turn carries `ttft_ms`, `router_gate_estimate_ms` is `max(0, ttft_ms − median clean TTFT)` for that `(server, model)` pair's recent non-flip turns, maintained in memory (51 samples) and never read from the engine on the hot path. It lives in its own column and is never written into `warm_gate_ms`, whose meaning remains the gate's measured window (#211); an always-resident box has no flips (`router_flip` false, no estimate), while a nested-router/relay server (`engine_type` `llm_router`) is excluded from the instrument and the Responses-API state-relay routes write non-dispatch rows, so both columns are NULL there. NULL means no estimate was derivable (not a flip, no clean baseline yet, no TTFT, or a failed/refused attempt), distinct from a real 0 (#66). |
| `pin_state` | `hit` / `created` / `renewed` / `sticky` (§6.4). It describes the **dispatch**, not the pin write: since #643 a `renewed` row means the request had a pin and was served on another machine, and the pin may well have been left where it was because that pair's `pin_flip_cooldown_s` window was running. Analytics' "Re-pinned" stat is therefore a count of dispatches that left their pin, not of pins that moved — the writes the window refused are counted on `GET /admin/api/v1/pins` (`writes_held`), where a held write is all there is to count (#66: it produces no row of its own). |
| `model_status` | The stored verdict only, never a synthesized `ready` (#227). |
| `auth_source` | `key` or `anonymous` (#208) — a keyless row is *known* to have had no credential, unlike a row an older router wrote. |
| `key_priority`, `request_priority` | §9. |
| `cached_tokens` | #159 — the re-prefill economics everything else here is measured against. |
| `ttft_ms`, `streamed` | The first-token clock, and the shape of the answer it was timed on. `streamed` is the **caller's** (#159). A one-piece answer has no first chunk to stamp, so the ledger writes `ttft_ms` as `latency_ms` and that row is refused from every prefill rate (#620's ruling 23071) — it remains a real end-to-end time. And on a family that answers with its first token before prefill completes (**Strata**) the clock closes before the work does, so none of that machine's rows is a prefill sample either; `ttft_ms` is still a real first-token time there. |
| `conversation_id`, `conv_turn_no`, `conv_prefix_blocks`, `conv_chain_chars` | #165 Phase 1's instrument. Nothing routes on them. Since #514 they carry the **resolved** identity: what the message chain said, unless the caller named a `previous_response_id` whose recorded conversation says otherwise. NULL on the speech and image routes even when such a body carries `messages`: those endpoints are exempt from conversation identity (#690), so their rows say "no conversation" rather than naming a chat nobody continues. Since #629 a chain that reproduces an identity the registry's ceiling had taken carries **that** identity again — same id, turn continuing where it left off — so `conv_turn_no` on such a row is no longer the turn-1 reading that made #442's row contradict its own `conv_prefix_blocks`; it also stops that chain being treated as a stranger on the machine its own conversation is resident on, because residency compares this row's `conversation_id` against the resident's. A mutation and a sibling fork still open a new identity (#165 §2), and a caller-named parent that disagrees with a resumed identity reads `diverged` below rather than filling a gap that #629 closed. |
| `conv_parent_verdict` | #514 (#476's ruling that a supplied parent is evidence, not only a route): what the `previous_response_id` the caller supplied contributed to the identity above — `confirmed` (it matches what the chain inferred), `resolved` (the body carried `input`, not `messages`, so the identity came from the parent), `diverged` (the caller named a parent and a chain the router itself recognised said otherwise; the inferred identity stands and the row records the disagreement), `unseen` (a parent this caller has no usable record of — unknown, expired, or another key's, which #141 makes unusable). NULL means no parent was named, which is not "the parent agreed". Records only: no pin, lease, hold or candidate reads it, and `routing/sticky.py`'s hard route is decided without it. |
| `shadow_conv_*` | #165 Phase 2b's residency counterfactual, written only when `conv_shadow_enabled` (`false`) is on. `shadow_residency_server_id` (#532's Q2 ruling, migration `d2a6f4c8b3e1`) names the **machine** those figures were computed from: the shadow is evaluated inside the candidate walk, so on a dispatch the fleet award later moves the row carries a hold the shadow would have imposed on a box the request never entered. It travels with the figures rather than being read off `server_id`, and it is withheld from another account's row exactly as the two residency machine ids below are (#206). NULL means the shadow was never asked (#66). |
| `residency_wait_ms`, `residency_reask_wait_ms`, `residency_saved_ms`, `residency_declined_by`, `residency_wait_bound`, `residency_pair_waiters` | #439 Phase 3's acting half, written only where a hold could have been made — `conv_residency_enabled` (`false`) on **and** this request's server flagged `residency_enabled` (`false`). Since #531 the question is asked of the server that **serves**: a request the fleet award moved onto a residency box is asked again there, so a moved row is no longer NULL-by-never-asked. #532's Q1 ruling (2026-12-20) then split the wait one column per ask: `residency_wait_ms` is the hold the box this walk queued against imposed, `residency_reask_wait_ms` the one the box that granted the slot imposed, each read against the machine id beside it, and what the caller really waited is their **sum** — so every report that wants the old total adds the two columns, and the split reverses #531's summed reading. `residency_declined_by` / `residency_wait_bound` / `residency_pair_waiters` describe the machine that answered last, which is the machine that dispatched. The wait is what this caller actually waited **before** a slot was taken (0 when residency was consulted and the arrival went straight through) — spent, not the figure the planner first proposed, since #441 re-asks in slices and a pair that frees early releases the caller then. The saved figure is the re-prefill the hold was buying, and `residency_declined_by` names the rule that refused a hold that was considered — and since #465 each one says whose conversation it measured: `resident-below-floor` (the **resident's** chain is
shorter than `conv_residency_floor_chars`, so the prefix worth protecting is small. The floor is a
statement about the conversation holding the machine, never about this arrival, and #465 is what made
the name say so: the same verdict used to be written as `below-floor`, which read as a judgement on a
caller whose own chain was nowhere near the floor — 51 of 1,387 residency rows on the live fleet, and a
33,658-character conversation told it was too small by a stranger's 81-character resident),
`over-capacity`, `grace-elapsed` (the resident answered and did not come back within `conv_residency_grace_s`, or within `conv_residency_owner_grace_s` when the finished claim is the machine owner's and the arrival is another account, #714), `window-elapsed` (that conversation has owned the machine for the whole of `conv_residency_window_s` **and** spent `conv_residency_min_replies` — #664 rules the two together and the clock is the only bound a run ends at), `cap-spent` (its turn has been running past the hold cap without reporting a completion), `price` (the hold costs more than the cache it protects, weighed while its owner sits in its grace), or — since #466's ruling ¶4, which put the same price test on the class that never had one — `price-in-flight` (the same refusal while the resident's own turn is still running; the two names are one rule on two trades, and before #466 a `price` count of 0 could not distinguish "nothing was worth refusing" from "the expensive half was never asked"), or — since #473 item 2 — `hold-cap-reached` (**this caller's** hold ran the whole of `conv_residency_hold_cap_s` and it was admitted because it had paid it; kept apart from `cap-spent`, which reports the *resident's* stale in-flight claim, because the two answer about different requests), or — since #572 — `award-elsewhere` (**this caller** was held by a machine the fleet award then moved it off, so its wait stopped at the instant another box granted it a slot), or — since #632 — `borrower-cap-spent` (**this caller**, the owner of the machine it was queued at, had already been kept out of it for the whole of `conv_residency_borrower_cap_s` behind a **different account's** warm claim, and was admitted because it had paid that ruled total — #570's cap; kept apart from `hold-cap-reached` because that says the router could not price the wait and stopped counting at its ceiling, while this says the wait was priced, bounded, and the bound expired), or — since #624 — `claim-expired` (**this caller** is the conversation that had been holding the pair, and its **own run is over**: it has spent `conv_residency_window_s` **and** `conv_residency_min_replies`, exactly the two #664 rules a residency ends at, and another conversation is standing for the pair — so the continuation pass that lets a conversation walk back onto the machine it has been holding is not owed to it, its claim is deregistered, and it joins the queue like any other arrival. This is one of two values here written on a row that paid **no** hold (the other is #896's `spare-slot`, just below), so it reads beside a `0` in whichever wait column that ask owns (`residency_wait_ms`, or `residency_reask_wait_ms` on a row the fleet award moved) and a non-zero `queue_wait_ms`: the wait the ruling causes belongs to the queue, and #439's two windows stay two windows. It is also the only value that names the event rather than a refusal — the count of runs that ended and knew it, where `window-elapsed` counts strangers being told they need not wait — and it exists because #624 read one residency box as 99 replies over 847 s answering **98 times "nothing owed"** plus one boundary verdict: the boundary verdict landed on whichever stranger happened to ask, and the owner's own next turn was waved through by the continuation branch, so the moment the ruling describes had no row and no name. Kept apart from the retired `pair-contended`, which ended a run early *because* somebody knocked: nothing here shortens a run, and with nobody waiting (`residency_pair_waiters` 0) the continuation is waved through exactly as before), or — since #896 — `spare-slot` (**this machine had an execution slot free for this arrival**, so the defended pair was never in its way and no hold was owed: the maintainer's Option B ruling that a residency claim reserves the slot its conversation is warm on, not the machine's whole capacity, because a normal engine keeps one prefix per slot (§12)). Like `claim-expired` it reads beside `residency_wait_ms` 0; unlike every priced decline above it the planner never asks the floor, the capacity gate or the price question, because with a slot to spare there is no trade to weigh. SPEC-H2 is not offended — the fact is this machine's capacity for *this* arrival, not a verdict on another conversation's chain. On a residency box with N slots it is the reason N conversations are served at once rather than one, and a window on such a box that never shows it means the build being read predates the ruling). Two more names a reader can still meet in the column are **legacy vocabulary** — `turns-elapsed` (#480 ended a run at `conv_residency_slice_replies` replies with the clock unspent, a reply cap #664 retired because a fast conversation keeps its whole window) and `pair-contended` (#446 ended a run because another conversation was queued for the pair, reversed by the same ruling) — and this build writes neither, so a count beside either one says the window spans a router that predates #664, not that a rule is firing. It is the named subset of a larger population — rows where **neither** residency id equals `server_id`, which on `router.example`'s 24 h read of 2026-12-05 was 63 of 136 held rows and 3,209 s of 6,490 s of hold, 49 % — and naming it is what makes that figure actionable: a grant that lands *during* a hold is the half #572 can end, and the holds with no name beside them had already run their own length before the award went anywhere. It records the first answer; a release part-way through a wait shows as a shorter wait instead — except for the two endings a wait figure cannot speak for: `hold-cap-reached`, because an ending at the ceiling is the one outcome indistinguishable from a late release (22 holds in 24 h ran to it on the live fleet with nothing on the row), and `award-elsewhere`, because a wait cut short by a grant is otherwise indistinguishable from a hold that was simply cheap. Null means residency was never asked, which is what keeps "not evaluated" apart from "asked and admitted" — and after #531 the two served rows that can still read NULL on a residency box both name themselves: one whose single re-ask bound was already spent logs `fleet_award_residency_unasked`, and one where the residency planner itself faulted logs `residency_planner_failed` beside the stage, the machine, the model and the exception type (#783). The catch is deliberate — #165 rules that a residency decision must never break a request — but a fault used to read to every consumer as a walk that never asked, which is how #783 found 7,108 such rows on the fleet's only residency-enabled box with nothing in the log to tell the two apart. #446 adds the two columns that describe a wait rather than a decline: `residency_wait_bound` names **which bound produced the figure** the caller was living inside at the last evaluation that imposed a wait — `turn` (one turn of the conversation holding the pair, measured from that conversation's own completed turns), `window` or `grace` (the slice or the grace still had room, and the wait is the room), `borrower-cap` (what was left of `conv_residency_borrower_cap_s` — the ruled total a *different account's* warm claim may keep the machine's own owner out of it, #632 — and it was the shortest bound still in front of the caller), or `hold-cap` (nothing measured a bound, so the wait ran to this caller's ceiling) — and `residency_pair_waiters` is how many requests were parked on this machine excluding the pair's own owner and this caller. Those two counts are what make the wait legible rather than merely long: a cap-length wait with 0 waiters is the mechanism holding a machine against one patient caller, which is what it is for, and the same wait with 3 is a queue being starved by a warm prefix. Both are NULL where the caller never waited, because there was no wait to bound, and neither ever overwrites `residency_declined_by`: that column answers "why was this arrival not held", and a row that waited 5 s and then reads `grace-elapsed` says two different things about one request. |
| `residency_asked_server_id`, `residency_reask_server_id` | #532's record of **which machine each residency answer was about** (migration `c9d5e7b1a3f6`). The acting gate is asked per candidate, and SPEC-Q1's fleet award can grant the slot on a different machine, so `residency_wait_ms` on its own cannot say whether those seconds defended the box that served this request or one it walked away from. `residency_asked_server_id` names the box the candidate walk queued against and its wait was priced against **before** the queue; `residency_reask_server_id` names the box asked afterwards, after the award moved the request (#531's correction), and its being non-NULL is also this ledger's only record that a dispatch was moved by the fleet award at all — a fact this build otherwise only logs (`fleet_award_rehome`). Read against `server_id`: if either id **is** `server_id` the hold defended the machine that answered; when neither is, the caller paid for a box it never used, which is the shape #532 was opened to count and what a future "ask residency once, at dispatch" (#532's option 3) would have to remove. The *pair* is non-NULL exactly where that question was never asked, so the two ids are non-NULL together with the five residency columns above (#66) — but **which one** of the two is NULL is itself an answer, and the per-id NULL is not missing data: a first hop onto a machine with `residency_enabled` off is never asked at all, so such a row carries `residency_reask_server_id` alone and its whole wait is `residency_reask_wait_ms`, with `residency_wait_ms` NULL on it. Treating a NULL first id as "unreadable, exclude me" is how that same window read 13 holds / 13 % instead of 63 / 49 %. #532's Q1 ruling (2026-12-20) gave each ask its own wait column, so an id and its term are read together — `residency_wait_ms` against `residency_asked_server_id`, `residency_reask_wait_ms` against `residency_reask_server_id` — and a term whose id is not `server_id` is seconds spent defending a machine this request never entered. Bare ids with no foreign key, as `flip_pinned_server_id` and `chain_rehome_server_id` are, and withheld from another account's row for the same reason (#206) — a machine in someone's routing map — while the wait, its bound and the waiter count stay. |
| `residency_holder_same_account`, `residency_holder_owns_asked`, `residency_caller_owns_asked` | #569's record of **whose warm claim the wait above was defending** (migration `d3a8c6f2b9e4`), plus #765's record of whose **box** it was (migration `c4e7a1b9d5f2`). A residency hold is owner-blind by ruling — #570's maintainer decided the box's owner waits behind a stranger's conversation exactly like anybody else, and ordered instead a 20 s cap on a *different* account's claim against the machine's owner. That ruling was sized by reconstruction, because nothing on the row could say who held the pair: `conversation_id` is a hash folding in the key that made it, so no reader can trace a holder back, and `caller_is_owner` relates the row to the **serving** machine's owner — the wrong pair twice over for a hold, since it is about the caller rather than the holder and about the box that answered rather than the box the seconds were spent defending, and since #531 those can be different machines. These columns are the recorded fact. `residency_holder_same_account`: was the pair held by this caller's own account — one account interrupting itself between its turns, which is the ordinary case the mechanism exists for. `residency_holder_owns_asked`: was it held by the owner of the machine the question was asked of, the box named beside it in `residency_asked_server_id`. **Its False is only half of #570's capped population, and this row said otherwise until #765 said so**: the same False is also what a stranger waiting behind *another* stranger on that same box reads, a pair the ruling leaves unchanged, so the column over-counts and does it invisibly. `residency_caller_owns_asked` (#765) is the relation that was missing — was the **caller** that box's owner — and it is not `caller_is_owner`, which relates the row to the machine that *served* while these three describe the machine the seconds were spent defending (#531 lets those differ, and the line above counts how often). The capped population is therefore **all three read together**: caller owns the asked box, holder is not the caller's account, holder is not that box's owner. Seven days of live traffic that shipped both #632 and #569 contained 11,333 holds: **1,357** where the holder was not the box's owner, **103** of those also behind a *different account*, and **42** waits the cap actually ended — and **not one row that could be classified either way** for want of this third relation — which is the whole reason for it: without it a window can say how often the cap ended a wait and never how often it was in play, so the 20 s total cannot be re-sized from evidence. All three are **relations, not account ids**, inheriting #471's ruling rather than inventing one: #206 keeps a server's `owner_id` from every viewer who is not that owner and this ledger is read by grantees, so an account column here would make every residency read a disclosure for no extra reading power. All three are written wherever an answer was given, so they are NULL on exactly the rows residency never answered — and NULL elsewhere means the holder was **not known** (nothing resident, a resident first recorded by a router that did not note accounts, or a keyless request whose account does not exist), never "a stranger": collapsing the two is how a share computed from these columns stops being a measurement (#66). `residency_caller_owns_asked` is NULL only where one of its own two sides is missing — a keyless caller, or a machine whose owner cannot be read — so a pre-#569 row and a keyless request are still tellable apart. They describe the last answer that decided this row's wait, the same rule `residency_wait_bound` and `residency_pair_waiters` follow. `residency_caller_owns_asked` is computed from the caller and the box rather than from the holder, so a row residency declined for want of a resident can still name whose machine it was asked about — the one place the three columns deliberately disagree, and `test_the_caller_relation_survives_an_unattributable_holder` pins it. None of the three moves an admission decision; the cap that reads them together is #632 and lives in `routing/residency.py`'s `_borrower_left_ms`. |
| `flip_verdict`, `flip_pinned_server_id`, `flip_cost_ms`, `flip_outranking` | #352's pin-displacement shadow (`pin_flip_shadow_enabled`, `true`): the verdict on keeping this client on the machine its pin names. `displaced`, `cooldown` and `load` are the answers about priority and capacity; `no_alt` records that no machine could start the request and, on its own, **says nothing about outranking**, because the verdict is returned before that count is read (#672). #673 puts the count beside the verdict so the gap closes without renaming it: `flip_outranking` is how many waiters on the pinned machine held a strictly better rank than this request when the verdict was weighed, so `no_alt` with `0` is "late, not outranked, nowhere to move" and `no_alt` with `3` is the case the rule exists for. `load` can only ever read `0` (`decide` reaches it at `outranking <= 0`), and a `chain` row keeps the count `null` because that door answers before any rank question — as do every row the shadow did not evaluate, which is #66's rule and the reason the column has no default: `0` here is a finding, not an absence. A count and not an identity, so it rides another account's row unmasked on #471's line, the one `backlog_alt_count` drew. Records only. |
| `chain_reconstructable`, `chain_replay_cost_ms`, `chain_alt_startable`, `chain_alt_count` | #355's chain-reconstructability shadow (`chain_shadow_enabled`, **`true` by default**), on a turn that continues a conversation. What that request's **own body** carried (`turn-only` / `messages` / `messages+items` / `referenced`), what replaying it on a stranger machine would cost at `conv_prefill_ms_per_kchar`, and — only when the machine holding the conversation cannot take the turn this instant — the best `startability` among the other machines this key may use that offer the model, beside how many such machines there are. **Two triggers write these columns** (#355's and #633's, the latter ruled 2026-12-13 as option A). The narrow one is a turn whose caller named a `previous_response_id`; the body it reads is a Responses `input`. The widened one is **any conversation turn** — any request carrying a body that gets the §6 identity — which on this fleet means a Chat-Completions or `/v1/messages` body whose history arrives whole in `messages`, because armed on the declared trigger alone the shadow fired on none of the traffic the fleet actually serves: 14,142 rows in one read window, the switch `true`, all four columns NULL. Either classifier reads either envelope, `messages` before `input`, in the order the identity itself reads them, so one row never carries two readings of one body. Tell the populations apart by `conv_parent_verdict`: non-NULL is the declared trigger's row, NULL is the widened one. What the widening changes is what the figure *means*. On the declared trigger the holder is a machine the caller named; on the widened one it is **inferred** — the machine this turn would have been offered first, which is §6.4's pin for this conversation and model (#868), or the walk's first choice when the conversation has no pin — and the answer is "would a conversation this router *guessed* have been replayable", not "can the chain this caller declared be replayed". `referenced` cannot appear on the widened population, because a `messages` body is self-contained: its `tool_call_id`s name calls inside that same body, never server-side state. `chain_alt_count` 0 means asked and nobody else hosts the model; NULL means the holder could begin the turn, so nothing was being withheld (#66). The ruling's fourth fact, the wait on the machine holding the conversation, gets no column, and the two triggers read `queue_wait_ms` differently: a declared chain has exactly one candidate, so on its rows that figure **is** the wait on the holder, while a widened row has a whole candidate list, and its wait is simply the wait this caller spent. Records only — the columns move nothing, and the widened trigger in particular leaves #355's acting pair above exactly as #355 ruled it, because the acting half still reads a declared body only — and **no conversation content is stored**: the columns describe a body the router read and forgot, which is the privacy half of #355's ruling. **These are evidence columns, and they are owed a removal**: #633's ruling keeps them only until the final re-home path is decided, at which point the strip is part of that decision rather than a cleanup someone owes later. |
| `chain_rehome_server_id`, `chain_rehome_reason` | #355's **acting** pair (`chain_rehome_enabled`, **`true` by default**): which server a chained turn left, and which of the three ways that server could not serve the turn (`offline`, `owner_parked`, `availability` — `proxy/admission`'s own vocabulary) let it go. The first columns in this chain that record a rule carried out rather than a counterfactual considered, and the only way to tell a served chain that moved from one the pinned route held: a moved turn is *not* `pin_state` `sticky`, because it was chosen by the ordinary path, while `server_id` names the machine it landed on and `chain_replay_cost_ms` above prices the cold prefix it paid. NULL means the turn did not move — which on a served row reads "the holder took it", never "could not have". A bare id with no foreign key, as `flip_pinned_server_id` is: the row outlives the machine, and a chain that moved off a deleted server keeps naming it. The id is withheld from another account's row like the pin's is (#206); the reason word is the router's own decision and stays. |
| `queue_displacements`, `queue_times_displaced`, `queue_pushed_by_rank` | #513's **acting** triple (`queue_displacement_enabled`, **`true` by default**): the two directions of one queue-rank displacement, and the rank that did it. `queue_displacements` is how many places this request's admission took from other waiters when it entered past a full `queue_global_depth` (1 at most today, since one place is all an admission needs); `queue_times_displaced` is how many times this request was itself sent back to the tail by a better-ranked arrival — the livelock signal the ruling asks for, and the half only the sufferer's own row can carry; `queue_pushed_by_rank` is the rank of the arrival that last pushed it, without which a reader can count displacements but cannot say whether they ran **down** the priority ladder as ruled or within one rung, which `_ladder_order` forbids and a counter alone could never show. NULL means neither direction happened: a request that took a free slot, or queued below the bound, was never asked either question, and 0 for it would make "not asked" and "asked and nothing happened" one number (#66). A rank, not an identity, so it rides another account's row without masking (#206). |
| `shadow_evict_*` | #344's eviction shadow (`model_evict_shadow_enabled`, `true`): what evicting this machine's resident model would have cost and what waiting it would have removed, asked at the moment #333's guard decides. Records only. |
| `shadow_lease_verdict`, `shadow_lease_owner`, `shadow_lease_hold_ms`, `shadow_lease_wait_ms`, `shadow_lease_waiters`, `shadow_lease_age_ms` | #381 Phase 1's rotation-lease shadow (`lease_shadow_enabled`, **`true` by default**): at that same instant, which model owns this machine, how much grace was left for the caller wanting another, the waiting on that machine the answer would spend, and how long the machine has been on its owner. On a `rotation` row the last figure is the interval between the swap that dropped the wanted model and the swap asked for now. `shadow_lease_owner` is the model the rule **keeps or releases** — the machine's current holder — never a predicted next owner. Records only, and no ceiling ships with it (§7). |
| `backlog_verdict`, `backlog_alt_rank`, `backlog_alt_wait_ms`, `backlog_alt_model`, `backlog_alt_count`, `backlog_alt_startable` | #315's shared-backlog shadow (`backlog_shadow_enabled`, `true`): what one fleet-wide queue would have handed this machine's freed slot, and who it preferred over this request. `idle_fill` rides the passed-over waiter's row, including a refusal row whose wait ran out. `backlog_alt_startable` (#397) says what this machine could have done with that waiter's model. Records only. |
| `warm_wait_verdict`, `warm_wait_spared_server_id`, `warm_wait_ms`, `warm_wait_cost_ms`, `warm_wait_drain_measured` | #475's start-vs-wait shadow (`warm_wait_shadow_enabled`, **`true` by default**): where §5's startability order sent this request to a machine that could begin it now rather than to one that already holds the model but is finishing someone else's turn, the row carries both sides of that choice — the machine passed over, how long it was projected to free up, and what rebuilding this request's prompt on the machine actually chosen was expected to cost. The wait is #362's own `Retry-After` estimate read with that machine's own queue depth (whole seconds, and counting what is queued ahead rather than the turn already running, so it flatters waiting); the cost is #165's `conv_prefill_ms_per_kchar` over the chain this request carries (one rate across a fleet whose engines differ, per #438, so it flatters starting). `warm_wait_drain_measured` says which kind of figure the wait is — `true` when it was that box's queue depth times its measured mean served time, `false` when it is the one-second floor answered with when nothing was measured — so the ratio can be read over the measured population alone rather than over a comparison against the shortest wait the estimate may claim. The verdict — `start-cheaper` / `wait-cheaper` / `unpriced` — says which side won, or that one side could not be read at all, which is what keeps an unpriced population from reading as agreement. Null means no such trade was observed. Records only. |
| `server_id` | **Null on a refusal row** (#133): a refusal is the router's decision, not a server's failure. Since #670 that is true of the Responses-API state door's own refusals too, which is why a chain that loses its machine appears in the fleet's error census and in no machine's error rate. #752 ruled (2026-12-13) that the machine is still named — on its own column, below — and not by making the row an attempt. |
| `relay_server_id` | The machine a **route-level** refusal was about (#752, ruled 2026-12-13 option 3): the Responses-API state door (`GET`/`DELETE /v1/responses/{id}`, `POST …/cancel`, §6.8) has no candidate walk, so the chain it resolved is the only machine that route can be about, and the failure is that the router could not reach it. Set on those rows **while `server_id` stays null**, which is the whole ruling: #133's per-server rate keeps meaning "rows this machine answered", and a read that never reached the engine answered nothing. Read by `analytics.relay_failures_by_server` into the per-server view's **Failed chain reads** column, and by nothing that computes a rate. NULL on every other row — a served row, and every refusal the door made before it resolved a machine (a caller with no chain, a body refused unread) — so absence stays "this refusal was not about a machine" (#66). It exists because the two instruments disagree in a real window: an engine passes every probe and still fails this path on a reachable wrong port, a response store that is gone, or a tunnel agent whose upstream is dead. #650's `relay_transport_failure` line names the same fact in stdout, from the same reading of the same failure. |

`error_class` values a report must classify, grouped by what they mean:

* **The engine's fault**: `upstream_5xx`, `upstream_4xx`, `transport_error` (status 0), `stream_error`,
  `warm_probe_failed`, `decrypt_failed` (a config fault, #247), and `upstream_error` — the last of
  these is the exception that proves the `status 0` rule: it is written by the Responses-API state door
  (§6.8), which has no candidate walk to attribute an attempt to, so the fact reaches the ledger as a
  refusal carrying the caller's 502 rather than as an attempt row with no answer in it (#670).
* **The router's patience running out**: `upstream_timeout` (status 0, #432) — the engine was reached and
  had not begun its answer when its head wait expired: `tunnel_head_timeout_s` on a tunnel, and since
  #613 `upstream_read_timeout` on a direct dial whose first byte never arrived. A failed attempt a report
  must list, and not something the machine did, so it sits in neither of the groups above.
* **The router's own translation failing**: `stream_not_reassemblable` (#434) — the server's
  stream-to-upstream lever was on, the engine answered a stream, and its chunks did not add up to the one
  body the caller asked for (the stream stopped mid-choice, or a `data:` line was not JSON). The row keeps
  the machine's `server_id` and its real latency and is charged like any other failed attempt — an engine
  whose stream cannot be read as a body is not serving this caller, which is #266's call for an answer it
  cannot hold — but it is a different remedy from `upstream_5xx`, because the same machine answers this
  request fine when the caller asks to stream. Only the lever's owner can change it; the caller's own
  remedy is stated in the refusal.
* **The route's absence**: `unsupported_endpoint` and `unsupported_error_body` (#231/#234), each with
  a `gap_reason` saying why the router asked at all — `known`, `never_tried`, `route_answered`,
  `forgotten_version`, `forgotten_refresh`, `forgotten_reset`. A candidate whose gap is *remembered*
  is skipped before its slot and writes **no row**, so every gap row is an attempt that learned
  something.
* **Admission's answer**: `model_unavailable`, `owner_disabled`, `capability_not_supported`,
  `endpoint_not_supported`, `model_not_found`, `model_warming`, `model_load_failed`,
  `model_swap_cooldown`, `queue_full`, `queue_timeout`, `server_offline`, `sticky_target_unavailable`,
  `server_misconfigured`, `rate_limit_exceeded`, `response_too_large`, `request_too_large` (#751), and
  realtime's `realtime_session_limit_exceeded` / `realtime_queue_full`. Two conditions in this list are named
  differently by the two doors that meet them, and the difference is the door, not a contradiction: an
  unreadable engine key is `decrypt_failed` on the attempt row a candidate walk writes for the machine it
  could not configure, and `server_misconfigured` on the state door's refusal row, where there is no
  attempt to attribute (#247, #670); `sticky_target_unavailable` is written both by a chained turn the
  owning machine cannot take and by a read of the chain itself, which since #670 has a row of its own
  (`model_requested` says which: `/v1/responses` against `/v1/responses/{response_id}`).
* **The caller**: `client_cancelled` (#169 queued, #322 mid-attempt, #361 inside the warm gate's wait,
  #404 extended to every gate wait that spent wall time rather than only the failed probe).
* **The router answering in an engine's place**: `router_estimate` (#617) — §9's heuristic token count,
  written by `proxy/router.py::_record_estimate` when every candidate said it has no count route. It is
  a completed `200` the caller received, with no server behind it and every token column NULL, so it is
  neither a served request nor a fault: it carries the class for the same reason #334 gave a pre-warm
  `prewarm_load` and #231 gave a lied-`200` `unsupported_error_body`, because a row that is a thing of its
  own is how a report starts reading a served count wrong. It is **not** in `ROUTER_OWNED_CLASSES`: a
  client made this request, was answered, and waited, so the row stays in the traffic aggregates.
* **The router's own work**: `prewarm_load` (#334).

Only one caller-side 4xx in this vocabulary reaches the ledger: **`request_too_large`** (#751). The rule
for the family is silence — `model_not_found` and the state door's `response_not_found` write no row
(#133, #670), because a caller can produce those without limit and #338 measured what a storm of refusal
rows costs a live fleet (140,742 rows in one hour, still 24 % of that instance's ledger). `max_request_body_bytes`
is different in kind: it is the router's own memory protection firing, a fact about this box, and its
answer-side twin `response_too_large` has recorded its refusals since #266 shipped while the two caps are
presented as one pair. So an oversized body now writes one null-server row per refusal, on both of the
cap's paths — the announced `Content-Length` and the read-then-refused chunked upload — with
`model_requested` the route the caller addressed rather than a model, since the body was refused unread
(#66: never a guessed identity). The realtime socket's per-frame refusal is deliberately not in that
shape: it fires inside a session that is already logged, and a client can produce one per frame.

Analytics reads those groups as three exclusions, each for a different reason:

* `_faults` — "is this machine failing?" — excludes **gap rows** (#234), **caller-gone rows** (#322),
  **engine-patience rows** (`upstream_timeout`, #432), and **router-answer rows** (`router_estimate`,
  #617: no machine did anything on that row, so it cannot be charged to one).
* `_failed` — the error listing, refusal counts, the Requests page — keeps all three: they really happened.
  The estimate row is kept here too, which is #617's accepted cost: the listing is the one place a caller's
  answered request has to be visible, and the class is the wording that says what it is.
* `ROUTER_OWNED_CLASSES` (`prewarm_load`) — excluded from **every** traffic aggregate, including
  `_failed`, because a pre-warm is not a request anyone made: counting it would report traffic no
  client caused and blame an engine for a load it was asked to do. `recent_requests` and
  `GET /analytics/requests` are the only views that include them, and there the Requests page labels the
  row as the router's work rather than masking its null identity as a stranger's request (#206).
  `analytics.most_used_models` and `analytics.median_warm_gate_ms` — the pre-warm's demand reader and
  its price reader — exclude them too, so the loop cannot rank or price its own work.

A fourth word carries the same kind of rule, and it is the one every effectiveness figure divides by:
**served** means *an engine answered this request* — `status < 400` **and** no `error_class`
(`analytics._SERVED_ROWS`, with `_is_served` as the twin the in-memory readers use). It was spelled four
ways before #614, and two of the spellings were `status < 400` alone. A failed engine attempt is written
with `status = 0`, because 0 is this ledger's word for "nothing came back" rather than an HTTP code, so
`0 < 400` quietly counted it: a per-server row read `requests 4 · served 3 · errors 2` on a window where
two attempts never got an answer, and `avg_latency_ms` — taken over *served* rows, while a status-0 row
carries the whole attempt's wall time — put #432's 300-second wait in a machine's mean latency as though
it had been served. One exclusion is visible from the page: #231's `unsupported_error_body` is the gap row
written with a real `200`, and it is no longer served. That engine did answer, with an error body the
router read as "no such route"; the walk failed over and the caller never received that reply, so the row
was being counted as both served and a route gap. #617 is the second such row: §9's token-count estimate
is written with a `200` and no server, and once it carried `router_estimate` it left `totals.served` and
the `warm_ready_rate` and `pin_hit_rate` denominators with it, which is what makes the digest's fleet half
and its per-machine half stop disagreeing by exactly the estimate count — the fleet could count a
router-side answer as served and no machine's row ever could. A per-server row's three counts now
partition its attempts: answered, its own faults, route gaps. Served is not the same as **got a slot**: an
attempt that queued, entered, and then failed is slotted and not served, and the digest reports the slotted
population as its wait histogram's `count − refused` rather than under a second name. That `refused` is the
**null-server predicate**, which is a fact about arithmetic rather than a verdict about the caller, so it
also carries the estimate row: an estimate never had a slot and never could have, and taking it out would
inflate the slotted count #393's depth bounds are sized against. #831 (ruled 2026-12-14, option A) settled
the heading that sits beside it the other way: every figure that counts **callers turned away** — the
digest's `totals.refusals`, its `refusals` / `engine_errors` listing, its `queue_bounds`, its refused-wait
figure and its per-name refusal counts, `summary`'s `refusals` headline and its streamed split, and
Analytics' "refusals by model" table — reads `_ADMISSION_ROWS` instead, which is the null-server rows minus
`ROUTER_ANSWER_CLASSES`. The estimate row is therefore in the digest's request and wait counts and in none
of its refusal figures, and it is listed by `errors_by_class` and on the Requests page under
`router_estimate`, which is the only place it stays visible. Two predicates, one column: the histogram's
`refused` answers "was a machine involved", every refusal heading answers "was anyone turned away", and
the depth-bound sizing reads only the first.

That predicate is also what the thrash report throws away before it decides anything (#614's follow-up
commit). A row no engine answered still sits on the (server, model) pair between two turns of another
conversation, and that reader calls a turn *cold* by which conversation ran last — so counting one invented
an interruption and priced a re-prefill for it, and its chain also raised the ceiling the residency-floor
ladder is swept over to a size no served request on that machine reached. The report's overview prints
`identity_rows` beside `served_identity_rows` so a reader can see both counts rather than guess which one
a figure used.

The routing readers worth naming: `queue_backlog` (live, per model, with #333's swap counters per
machine), `errors_by_class`, `refusals_by_model` (grouped by class **and** `admission_note`, #341),
`_routing_metrics`' pin and model-status buckets and its mean queue-wait / TTFT / decode / prefill
rates (the prefill one from rows with a first token the router timed on an engine whose family stamps
that token at the end of prefill — #620 — with what it refused counted beside it), `flip_report` (#352's verdict counts and cost-vs-wait comparison), `evict_report` (#344's
verdict histogram, the priced swap against the waiting it removes, and how far past the 2× floor the
weighed swaps came), `speed_report`, and
`monitor/thrash.py`'s cold-versus-warm turn economics. Route verdicts are readable on the server card,
REST and MCP (`docs/admin-api.md` §4.4e).

`routing_digest` (#408) is the one reader that answers a **whole window** at once, and the only one an
operator can read from a container they cannot shell into: totals with the fault/refusal/gap/departure
classes kept apart, the queue-wait and warm-gate windows as quantiles plus buckets cut at the policy
lines, every shadow's `evaluated` count with its verdicts and #397's startability cross-tab, and the
same figures per machine and per name. It renders as one plain-text block — `/digest` in the UI,
`/digest.txt` for a script — because the reader is usually a chat window with an agent in it. Nothing
in it changes a routing decision: it is the measurement the queue work is sized from. Its exact
percentiles are the one part of it that does not read through the router's own connection pool (#603):
each percentile is an `OFFSET` read from a sorted column, and no millisecond column is indexed, so it
sorts the whole window — 8.9 s for a 30-day window over the live ledger. Those reads go to a read-only
SQLite connection in a worker thread, over the same statement the Analytics page's session runs, and
`tests/test_digest_offloop_agreement.py` keeps the two executors saying one number. The loop was never
the thing they held: `aiosqlite` runs each statement on its connection's own thread, which is why #603's
comment carries the measurement that says so. The one-request
detail page (`/requests/{log_id}`) is its counterpart for a single strange row, and it shows the shadow
verdicts a listing has never had room for.

## 11. Rules that are policy, not tuning

A rule below is a decision. Changing one is a **reversal**, which needs the maintainer (AGENTS.md's
triage rule, #295): it goes on #309 as a new log entry, and #309's `decision` label is where a
maintainer looks for what waits on them.

Each rule carries the `SPEC-*` id it shares with
[`routing-principles.md`](routing-principles.md) (the ruled wording) and
[`routing-spec.md`](routing-spec.md) (its status, proof and measurements), so a red corpus test, a live
guard verdict and a ticket all name the same rule (#474). Twelve rules below are decisions with no queue
behaviour to prove, so they get no id and are catalogued that way in the principles file — the eight
newest of them are #504's ruling of 2026-12-13 on whether the router judges a thinking level it is about
to forward, #573's ruling of the same day on whether the router ever asks whether a request fits the
machine it is about to send it to, #542's ruling of the same day on where the candidate-side reads get
widened first and how the caching that remains stays event-driven, #434's ruling of the same day on who may
turn a machine's stream-to-upstream lever on and what a family has to do to get it on by default, #690's of
the same day on which endpoints conversation residency reaches, #712's of the same day on what a virtual
model may not do to a private key, #630's of the same day on what may leave admission answering from a
cached read-set, and #980's of 2026-12-23 on why the router exposes no mid-stream reasoning control. The five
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

Nothing in this section is behaviour. It exists so a reader cannot infer a mechanism from an approval.

* **#315 — one shared backlog of waiters** (maintainer, 2026-11-02; #393's ruling of 2026-11-09, "ditch
  the per machine queue") **is built**: the queue (#393), the award order (SPEC-P1's ladder, #494) and the
  cross-machine dispatch (#497) all landed, so this ruling moved to §11 as SPEC-Q1. Two residues of it are
  not behaviour yet, and are what this bullet keeps. **A machine dying mid-wait is still terminal**:
  `WaitQueue.fail_parked` fails every waiter admitted against it (`server_offline`), even ones whose
  `allowed` set holds another machine that was idle at that moment. #386's ruling is about *slots freeing*,
  not about machines dying, and re-routing a waiter mid-wait is a separate act with its own ledger question
  (#133's null-server row, #341's admission note), which `test_refusal_log.py` and `test_admission_note.py`
  pin as it stands. #406 has since narrowed what that
   costs, in two halves: a server whose status flips to `degraded` or `offline` — where the health loop's
   rule (§11) and the other status writers meet — releases the parked callers whose `allowed` set holds
   **no other live machine** (and any that recorded no rule at all, which #66 says is not a promise that
   somewhere else can serve them) instead of letting each pay `queue_wait_timeout_s` for an answer the
   router already knows (`SchedulerRegistry.release_unreachable`), and since the maintainer's ruling of
   2026-12-13 the same release runs on a **disable**, which now also stops the machine dispatching its own
   freed slots and ends its conversation residency (§6's bullet, reversing #124's drain). A waiter with a
   live alternative keeps waiting for #497's award in both cases, so the mid-wait re-route of a waiter
   whose machine has *died*, and its ledger question, is still the open half.
   **And the grant's re-home does re-ask #333's swap guard, since #499.** What this
  bullet recorded when #497 landed — that a fleet award can hand a machine a waiter for a model it does not
  hold, committing a swap its own guard would have declined — is closed: the dispatcher reads #333's live
  ping-pong holds once per dispatch (`ServerScheduler.guard_holds`) into the same exclusion set as #400's
  quiet period, so a held pair is declined at the award and the waiter **waits the hold** rather than being
  refused (#165). Two halves stay walk-only, both for facts that do not exist to be read: the guard's
  **rate** axis has no per-pair claim in #397's projection, and #397's `startability` is the sanctioned
  door for the rest and still nothing a dispatcher decides with — that caller is #393's increment 2, ruled
  a hold on 2026-12-20. Where the guard is read is itself ruled (#499 comment 27414): the take/dispatch
  side, not `_may_award`, so held waiters keep their #352 place in the line and stay non-displaceable.
  `queue_global_depth` remains a fleet-wide refusal cap and §6's queue timeout stays terminal: in one queue
  the waiter has contested every machine it was allowed on, so the verdict means "nothing in the fleet
  could start this within the wait" — which machines *may* answer it was SPEC-R1's open question, and the
  bullet below is what settles it.
* **SPEC-R1 is built: the per-machine waiting cap is retired.** Ruled 2026-11-27 (#393 comment 14939).
  `queue_per_server_factor × max_concurrent` no longer answers admission: after #497 a waiter is any
  machine's to award, so a depth counted per box measured which box the caller happened to walk up to,
  not the request — a saturated one-slot machine refused at 10 waiting while the fleet's line had 246
  places free. Admission now refuses at two admitted bounds: `queue_global_depth` for the fleet, and
  #342's `queue_per_key_depth` for how much of that line one credential may hold. What stays per-machine
  is `queued` as a fact about the **drain** — #362's `Retry-After`, #344's eviction price and #314's
  startability all read it — just no longer a gate. A deployment that still has a stored row on
  `queue_per_server_factor` gets it read at boot, logged as `setting_retired` and dropped; writing the
  name is refused like any unknown key. The third bound its ruling left open — how deep **one model** may
  collect waiters — has been asked and deferred, not forgotten (#648 comment 23118, Option D, 2026-12-13):
  no bound and no unit until #641's exposure read has been read against live numbers, because choosing the
  unit before measuring it is what made the per-box cap the wrong instrument. Until then these two bounds
  are the whole of admission's depth gates, and that is a ruling rather than an omission.
* **SPEC-F4 is built the other way round from the complaint: a full queue now says *whose* place an
  arrival takes.** Ruled 2026-11-29 (#513), in answer to the maintainer's own question — "what happens
  if a high-priority request comes in but the queue is filled with low-priority requests? Shouldn't the
  new request be allowed to evict the lowest ranked low priority?" Today it cannot: the fleet bound had
  no rank in it at all, so a rank-1 arrival got `503 queue_full` while 255 waiters that could all be
  `Owner Low` kept their places, and the ladder decided only who was *awarded* next. Now
  `queue_displacement_enabled` (`true`) makes an arrival that strictly outranks the lowest-ranked waiter
  on its line take that place, and the waiter go to the **tail** and keep waiting. What the ruling
  bounds, and what a reviewer should refuse in a change here: **nothing in flight is interrupted**
  (SPEC-Q4's no-preemption is untouched — displacement is a queue operation and nothing else); the
  victim is the *lowest-ranked* waiter and the arrival must genuinely outrank it, which is SPEC-P1's one
  rung read exactly (#386 ruling 2 authorises a stranger's `Other High` over an `Owner Low`; it does not
  authorise widening an owner's claim); a waiter **paying a residency hold on this machine** is not a
  victim (SPEC-F2 — a stand is a place the machine already owes); a waiter on the **same rung** is not a
  victim even if it asked first, because arrival inside a rung is fair competition and this is the line
  that keeps the mechanism from being a new way to jump a queue; the **per-key bound is never displaced**
  (#342 bounds one credential's share of the line, so taking another's place to keep your eleventh waiter
  in would make the fleet's depth serve one caller); and the displaced waiter's patience clock is **not**
  restarted, so the worst a permanently-low-rank caller gets is the same terminal `504 queue_timeout`.
  The accepted consequence, said plainly because it looks like a bug: a displacement releases no depth
  credit, so `global_queued()` may sit **above** `queue_global_depth` by the number of waiters currently
  displaced — `queued` is #362's hint, #344's price and #314's startability input, and all three want the
  waiters that are really there. `queue_displacements` / `queue_times_displaced` /
  `queue_pushed_by_rank` count both directions and the rank that did it, and `scripts/queue_guard.py`'s
  SPEC-F4 check reads them for the two shapes this rule forbids: a push from a lower band than the waiter
  it pushed, and a displaced waiter that ends refused.
* **#393's ruled award order is superseded.** Its rank-first-with-owner-tiebreak key, and §6.2's
  absolute owner pass it was switchable against, were both replaced on 2026-11-26 by #386's ruling 2 —
  the one-rung ladder (§6, #494). Neither order exists in the code any more, and neither does the
  switch: the acceptance bar #393 set for its own reversal (router-caused swaps per window must not
  rise, and no rank's wait may regress on a machine with no owner traffic) is now a bar on the ladder,
  and `scripts/queue_guard.py`'s SPEC-P1 check is where those two numbers are read. A deployment that
  still has a stored row on `fleet_wide_queue_enabled` gets it read at boot, logged as `setting_retired`
  and dropped; writing the name is refused like any unknown key.
* **#312/#313's replication** — a second resident copy of a model on a second machine when the first is
  saturated. Approved as *react* (pay the load when a compatible server and a queued request exist, no
  predictor while traffic is present); the idle-time half is built as #334 (§7). Two resident copies
  still require #98/#255 evidence, and are not built.
* **An explicit load call** for engines that do not load on request. LM Studio answers a cold probe with
  a fast `400 "No models loaded"`, which #103 treats as inconclusive, so the client gets the engine's own
  refusal. The control endpoint has to be confirmed on a live instance, because a wrong call evicts the
  resident model. Not built.
* **#165's residency planner has an acting path, off by default (#439), and #441 bounded what it
  may do.** Phase 1 instruments conversations, Phase 2b records what a residency window would have
  protected and cost, and #439 added the half that acts: when `conv_residency_enabled` **and** the
  server's own `residency_enabled` are both on, a conversation at or above
  `conv_residency_floor_chars` keeps the (server, model) pair, and an arriving request from a
  *different* conversation waits — outside an engine slot, so a held request never occupies an engine.
  Since #473 item 1 it waits **while standing in that machine's queue** rather than before joining it, which
  is what keeps its rank worth something during the wait (§6, SPEC-F2). Nothing about the default changes:
  with either switch off, dispatch is byte-identical to the shadow build. Since #535 the same switch lets
  residency act in one more place, and the cheaper one: the claim also **aims** §5's order, so a
  conversation warm on a machine that can start now is put there — no wait, no floor, no engine
  commitment.

  **#441 rewrote the wait itself, against a live measurement.** The first rule granted the horizon
  of #165 §3 — window plus one turn cost per missing turn — and priced the resident's turn from
  its own latency, which on a long agent chain came out at a full re-prefill (a 584 KB chain at the
  shipped rate: 146 s per turn). Every hold therefore pinned to `conv_residency_hold_cap_s`; the
  clock ran from the resident's last *completion*, so a conversation that had gone quiet defended
  its cache as strongly as one still generating; and the figure was computed once and slept out,
  with no release part-way. One caller waited 299,750 ms behind a conversation that had finished
  minutes earlier and never came back. What acts now:

  * **In flight, protected.** While the resident's turn is running the arrival waits; a message in
    flight is never cut off, because there is no engine-level cancellation to cut it with. What the wait
    defends is a **(machine, model) pair** — but since #896 the pair is defended against the slots the
    machine does **not** have free, and an arrival with a slot of its own is served instead of held. See the
    paragraph below, which is that ruling in full; #897 is what measured the one-slot reading this replaced.
  * **A free slot is taken, not defended (#896, maintainer ruling 2026-12-17, Option B).** A residency claim
    reserves **the execution slot its conversation is warm on, not the machine's whole capacity**. A stand is a
    caller parked in the fleet queue paying a hold, so the capacity a stand reserves is the capacity that
    caller is waiting for, and that is one slot. The engine premise the ruling records — *"Most engines do
    support 1 prefix per slot, so that's a normal condition"* — is what makes the two compatible: a second
    conversation admitted into a different slot does not evict the resident's prefix, so there is nothing left
    to defend when the machine has somewhere to put the arrival. So a machine with a free slot for this arrival
    serves it, whatever another conversation's chain is worth, and the planner never asks the floor, the
    capacity gate or #466's price question for it: those three weigh a wait against a cache, and this caller has
    no wait. Such a row reads `residency_declined_by` = `spare-slot` with `residency_wait_ms` 0, and it is the
    answer you want to see — the resident kept its prefix and the stranger was served, which was the whole
    point of the window. A residency box with N slots therefore serves N conversations; the bounds below decide
    what happens when all N are busy, which is the case `conv_residency_hold_cap_s` was always meant for. **A
    box whose engine keeps a single prefix across all its slots is not defended against**: the ruling names that
    *"the engine's problem, we can't work miracles on weird stuff like this"* rather than a case to gate, so
    this rule is unconditional and there is no per-machine "keeps several prefixes" fact. On such a box the
    resident does lose its prefix to a co-resident, with #438's cold re-prefill as the cost and `spare-slot`
    rows as the evidence. **Which slots count is the machine's, and the resident's is one of them.** The fact
    handed to the planner is the queue's own headroom for the model less the slot the resident's prefix is
    parked in, generating or not, so a box whose only slot is free has nothing to put the arrival in but the
    one under defence: a one-slot residency machine — #98's single-model box busy on another model, and most
    of the reference fleet — answers exactly as it did before this rule, which is what keeps #441, #632, #714,
    #664 and #624 standing on such a box and is the shape the residency corpus is written against. A hold
    already in progress is released by the same fact, because the acting path re-asks on every slice and the
    slot that frees mid-wait is the instant the wait stops defending anything; that release names nothing on
    the row, as no release does except a ceiling (#446), and a row that paid seconds **and** reads
    `spare-slot` is #572's double ask — the seconds defended one box, the box that granted answered — which
    `scripts/queue_guard.py` counts apart rather than interpreting. What the rig shows on either side of the
    ruling: on a two-slot box two new conversations from two accounts used to finish in the time a one-slot
    box finishes them, while a request for a *different* pair and the resident's own next turn walked into the
    spare slot at once (`tests/test_design_residency_slots.py`, whose four tests are the before/after pair).
    The live fleet agreed — on a 12 h read of 2026-12-15 the two-slot `box-b` paid 27 holds of 183,
    and the three-slot
    `box-e` 19 of 29, with fewer requests in flight on the box than it has slots, against **0 of 7** on the
    one-slot `box-a`, which cannot (method and its error recorded on #896, where the figures were
    first written). Those are the figures the ruling was made from, and they are what stops being true: a
    residency box no longer serves new conversations one at a time for as long as a pair is defended, and
    `max_concurrent` is again the figure to size one from.
  * **Finished, then `conv_residency_grace_s` (10).** The resident keeps the pair while it thinks
    between calls — the gap from one answer arriving to the next request going out, which is the
    gap an agent session lives in. Past it the claim is spent and the arrival goes through, with
    `residency_declined_by` naming `grace-elapsed`. Defending a warm prefix, right now, against the
    arrival that is actually here, for a conversation that has not come back, is a trade that
    conversation already refused. The gap is `conv_residency_owner_grace_s` (30) instead when the
    finished claim belongs to **the machine's own owner** and the arrival is a **different account**
    (#714, ruled 2026-12-14; see the donor clause below), and that is the second residency bound that
    reads who is waiting.
  * **Ownership is bounded by a slice, and the slice yields.** A conversation's run of service on a pair
    ends when `conv_residency_window_s` (60) of unbroken ownership **and** `conv_residency_min_replies`
    (3) replies have both been spent — measured from when it *took* the pair, not a base its turn cost
    inflates. This is the guarantee that a busy agent eventually yields:
    its grace renews on every arrival, so without an absolute ceiling one conversation could hold a
    machine forever in instalments. Past the boundary the pair stops being defended *for* that
    conversation, including while its turn is still running: an arrival is refused the hold there and
    then, names itself `window-elapsed`, and queues behind the turn in flight,
    ahead of the owner's next turn, which is the yield. The turn already running is still never cut off.

    **#664 ruled the two units into an AND on 2026-12-11, and retired #480's reply cap.** #480 had bounded a
    run at "8 replies or 60 seconds, whichever comes first", on the reading that a **fast** conversation must
    not spend the whole window on turns. The maintainer reversed that reading: *"no, regardless of waiters, a
    residency should end when 60 seconds AND 3 replies have been met, or if grace period for follow up
    messages has been exceeded. You should not yield at 3 turns or 8 turns before the 60 second window if the
    agent keeps coming back within the grace period"* and *"if you can get 20 replies in 60 seconds, good for
    you. You still got the 60 seconds. The point is to limit prefilling, while not starving other agents."*
    The window is therefore the only upper bound on a run, and the floor the only reply figure: a run of short
    replies is the shape the window is sized for, not a defect to cut short. What the 24 h read that motivated
    #480 measured is still true and still reported — `scripts/queue_guard.py` (24 h to 2026-11-26 07:31 UTC)
    found **96** runs past a boundary and **291** that passed 60 s without reaching 3 replies, and one
    conversation held a 1-slot machine for **112 consecutive replies**, 1,230 s of engine time inside a
    1,412 s run, on a pair shared by 67 conversations (#472, `box-a`) — but #664's answer to that
    monopolist is the window itself: 1,230 s of engine time inside a 60 s window is what the guard reports as a
    gap, and it takes no reply count to name it.

    The floor is what the AND is *for*, and it is a minimum rather than a bound. On the slowest live pair a
    reply takes 144 s at p95, so one exchange there already *is* a fair run; a clock-only yield would cut each
    of those off after a single question. Where the clock has fired and the floor has not been reached, the run
    keeps the pair and the arrival is bounded by what is actually in front of it: one turn of the owner's, in
    flight, and only where the router has a completed turn of that conversation to measure it from — or its
    remaining grace, finished. A floor holds a claim open; it does not hand out more time. What #446 changed is
    the case where there is **nothing** in front of the caller to measure: the wait is then the caller's own
    ceiling and the row says `hold-cap`, rather than pricing the owner's turn as a re-prefill of its chain,
    which #441 found at the horizon and which on a 584 KB chain came out at 146 s — the ceiling all along,
    wearing a measurement's clothes. At floor `0` the yield is the clock alone. Replies are counted for every
    turn that reached the engine, served or not, which is the ledger's own unit and the residency clock's
    (#441): a run whose every call fails is defending nothing.

    **#446 is why this is stated as a yield rather than as a boundary.** The rule above shipped in #441
    answered "past the boundary, still in flight" with the *cap*, on the reasoning that the caller would
    re-ask in slices and catch the moment the turn ended. On a live fleet it could not: a release only
    exists between the owner's turns, and an agent loop dispatches its next turn at the instant its last
    one answers — 88 of 88 gaps under 2 s, median about zero — so a 250 ms re-ask never caught one. The
    effect was inverted: eight arrivals waited 60–80 s (they asked while the run still had room, and
    were released at its boundary), thirteen waited 84–294 s (they asked after it), three at the ceiling,
    while one conversation held the pair for 148 s of a 60 s setting. Answering a late waiter with the
    cap made the ceiling a penalty for arriving late instead of a limit on the owner.

    **#446 also ruled, on 2026-11-29, that contention itself ended the claim, and #664 reversed it.** While
    requests were parked on the same (machine, model) pair, a resident's run yielded as soon as it had
    `conv_residency_min_replies` however much clock was left, `slice_state` recorded `contention`, and
    the arrival that never waited read `pair-contended`. #664's ruling opens with the words *"no, regardless of
    waiters"*: the clock is now the same whether or not anybody is standing, and the queue is measured, not
    acted on. What survives the reversal is the reason #446 was written — `residency_pair_waiters` on every
    held row, the only way a reader tells a wait behind a busy pair from a wait with nobody behind it — and
    what changes is who pays: a waiter's cost is now bounded by one window plus the turn in flight, rather than
    by whoever happened to knock. A run that was already past its boundary still ends as `window-elapsed` with
    the queue as a count, which is the same outcome #446 ruled for that case and for the same reason: a run on
    its way out never competed with the traffic it is said to yield to. `conv_residency_hold_cap_s` is therefore
    a starvation floor rather than a service length: what the ceiling can say about a hold is which bound was
    reachable, and `residency_wait_bound` / `residency_pair_waiters` are what tell the two readings apart.

    **#624 rules the other side of that boundary: what happens when the run that reached it asks next**
    (Option A, ruled 2026-12-13). The yield is written from the arrival's side — a stranger is refused the hold,
    queues behind the turn in flight, and goes ahead of the owner's next turn. The owner's side did not exist.
    #624 read one residency box for 24 h and found the boundary verdict landing on whichever stranger happened
    to ask, while the resident's own next turn met the continuation branch, was answered "nothing owed", and
    re-armed the run that had just ended: 99 replies over 847 s recorded as 98 continuations plus one boundary
    verdict, and 52 over 1,544 s as 51 plus one. So the yield fired on a busy machine roughly once a day, and
    only because somebody else knocked. Now the owner's arrival is asked the same two conditions — past
    `conv_residency_window_s` **and** past `conv_residency_min_replies` — and when they are spent and another
    conversation is standing for the pair, its claim is deregistered: the row reads `claim-expired`, that
    arrival joins the queue instead of taking a free slot out of order, the freed pair goes to the conversation
    that has waited longest for it, and a third run on the pair is a **fresh** claim with its own window and
    reply count. Two halves of this are load-bearing and both are the ruling's words. *"The expiry only fires
    when someone is genuinely waiting"*: with the line empty the continuation is waved through exactly as
    before, because erasing a warm claim to hand the machine to nobody is the cost #441 was built to stop, and
    it is what would turn this rule into the `pair-contended` reversal #664 retired. And the boundary is not
    moved: a waiter never shortens a run, so this is the difference from #446's retired contention rule, not a
    return to it. What the pair keeps is its warm prefix on the engine — nothing here tells an engine to unload
    anything, which is `warmth`'s business — and what the ladder keeps is its rank order: SPEC-P1 and the
    capability gates that run ahead of it are named by the ruling as not up for review, and are untouched.
  * **The caller re-asks.** The wait is re-evaluated in slices, so a pair that frees early — grace
    expired, or the turn completed — releases the caller then. The row carries what was *spent*,
    not what was proposed, the same discipline as the queue's wait.

  A turn that never reports completion (client abort, engine error) leaves the resident looking
  permanently in flight, so an in-flight flag older than the cap has spent its claim and is refused
  as `cap-spent` — a name kept apart from `grace-elapsed`, because "the conversation finished and
  left" and "the turn never reported anything" are different facts about a machine. A machine must
  not become unclaimable because a request died.
  `conv_residency_deficit_turns` no longer feeds the acting path. It still shapes #165's shadow and
  #344's eviction window, which keep §3's arithmetic so their recorded history stays comparable — a
  row whose shadow says one thing and whose wait says another is not a contradiction, it is the
  measurement. **This changes §3's horizon definition on the path that delays a request**, on the
  maintainer's instruction of 2026-11-23 once #441 had been measured; the shadow's copy stands.

  **Two residency bounds ask who is waiting, and both were ruled as protection for a machine's owner
  rather than as a privilege — #632 (#570's first clause) and #714 (its second).** SPEC-P1 rules the
  ladder, *"ownership is not 'owner first' and it is not a privilege on the owner's own box"*, and neither
  bound moves a request in a queue or exempts anybody from one. What was ruled instead is that sharing a
  box is a donation: *"Owner should never get punished for sharing, they are only donating idle capacity"*
  (maintainer, #570, 2026-12-05, restated 2026-12-13). Two costs of sharing follow from that, one each.

  * **Waiting** — `conv_residency_borrower_cap_s` (20, #632): the most total time another account's warm
    claim may keep a machine's **own owner** out of it, counted over that caller's cumulative holds rather
    than per slice, because a bound on each slice would bound nothing. The owner waits like anybody else up
    to that total; what expires is the claim to wait, and the owner then queues behind the turn in flight and
    ahead of the borrower's next turn.
  * **Recomputation** — `conv_residency_owner_grace_s` (30, #714): a finished claim belonging to the
    machine's owner keeps the pair through a longer think-gap than a guest's, so an arrival from another
    account waits out the gap instead of re-prefilling the owner's prefix. Maintainer, 2026-12-14:
    *"owner gets a longer period for the grace period so they don't yield so quickly and lose their
    prefill."* The number was left to the build, so it is 3× the guest's 10 s and the same order as the
    borrower cap beside it — a stranger gets roughly as long to displace the owner's work as the owner is
    given to defend their own. The effective gap is the **longer** of the two settings, since the ruling is
    one-directional: writing 0 or anything under `conv_residency_grace_s` means the owner keeps exactly what
    a guest keeps, which is the behaviour before the rule.

  Both fire only across the account boundary, and #570's ¶3 is explicit about the direction — the longer
  grace is for *"yielding to another persons conversation, not to the same owners other conversations"* — so
  two conversations of one owner contend under `conv_residency_grace_s` exactly as they did, and nobody
  else's claim is lengthened by it. Neither reads an account id: they read #569's two holder relations and
  #765's caller relation, as `is True` / `is False`, so a pair the router cannot attribute — a resident first
  recorded before accounts were noted, a keyless request under #208 — keeps the pre-rule answer rather than
  being granted a new one (#66). And the waiting a longer gap adds for a stranger is still bounded by
  `conv_residency_hold_cap_s`: an owner's grace is not a licence to stand anybody out of a machine, and
  `residency_wait_bound` naming `hold-cap` is how a reader sees the ceiling is what a wait reached.

  The reason it is per-server and not global is measurement rather than taste. A controlled
  interleaving run on one box in the reference fleet (#438) measured the avoidable cost of
  interleaving at ~10 ms per 1,000 canonical characters — that engine retains no prefix in either
  schedule, so a hold there defends nothing and only adds waiting — against a 1.97× interruption
  penalty on another box that retains a prefix and loses it under contention. A single global switch
  would have been wrong on both machines.
  What enforcement **did** reads beside what the shadow predicted: `GET /admin/api/v1/analytics/thrash`
  and `python -m scripts.thrash_report` carry an `enforcement` block per server — dispatches the gate was
  asked about, holds taken, the wait callers really paid (median and max as well as total), the re-prefill
  those holds were buying, and the arrivals it let through counted by the rule that refused them. A machine
  nobody switched on reports 0 evaluated rather than a verdict, so an A/B is one box's measured line read
  against its own shadow line in the same report, not two reports to diff.
  What is **not** built is the pricing: `conv_prefill_ms_per_kchar` is still one global constant, and
  #438 measured it 4.7× too cheap for one box while #436 shows the only in-repo alternative is
  fabricated from TTFT. `conv_residency_enforce_ratio` defaults to **0** so eligibility alone decides
  — a hold that can never fire because one number is wrong for the hardware would hide that the
  switch is on. What a hold should be credited, and against which currency, was **#438**'s open
  decision until **#610** ruled it on 2026-12-08: engine work — the re-prefill a box does not pay, and
  the output it produces per unit of busy time — with the waiting callers pay as the bound on the
  mechanism, never its denominator (§11). Re-basing the acting gate, this module's guard check and the
  card's verdicts onto that currency is #610's open half; #438 stays open for the per-engine price
  itself, which the benchmark pass above is how to measure.
* **#352's flip and #344's eviction are measurement.** Both are record-only; routing is identical either
  way. Their defaults are on, so the columns fill without anyone turning anything, and the verdicts are
  evidence for a decision that has not been made yet.
* **#381's rotation lease is measurement; the ceiling it measured now acts, elsewhere.** Phase 1
  records what a lease rule says about a machine (§7) and acts on none of it: nothing is held past what
  #400's grace already holds, nothing is reordered, and `lease_shadow_enabled` on and off dispatch
  identically. The acting half is not in this module — `model_lease_s` bounds every claim the swap guard
  gives in `routing/warmth.py` (#478, 2026-11-26), and needs no switch. That reverses this entry's
  earlier wording, *"has no ceiling"*, and the ruling behind it, that no ceiling may ship until the
  hand-over is priced: the maintainer chose the authored numbers over waiting for the second term of the
  cost (#413 measures swap time *plus* the prefix cache a swap discards). What survives is the reason a
  number exists — `GET /digest` still prints the ping-pong intervals the bound has to sit above, and
  whether a measured figure may *move* the authored one rather than only check it is **#414**, open.
  Unlike the two shadows above this one defaults **on**, which is not a change of mind about defaults but
  about who has to act: a measurement nobody switches on is a measurement that never happens on a
  deployment with no shell access.
* **#331** — a guard on a tunnel agent's `ENGINE_URL` — parked by #289's answer.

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
