# Routing principles — the guiding lights

Thirty-one rules, one to three sentences each. This is the short form: what was ruled, in words that
settle an argument. It carries no status, no measurements and no code paths — those live in
[`routing-spec.md`](routing-spec.md), which uses the same ids. What the router does *today* is
[`routing.md`](routing.md); why a rule changed, and every reversal, is
[#309](https://github.com/boristsr/buncha.ai/issues/309). Where this file and `routing.md`
disagree about what happens, `routing.md` wins: this file is the intent.

Every entry ends with **Decides:** — the edge case the rule answers. Changing a rule here is a
**reversal**: it goes on #309 as a new log entry and needs the maintainer (AGENTS.md's triage rule,
#295).

## The five objectives

Ranked by *what is being minimised*, not as a priority order (maintainer, 2026-11-02). Every rule below
is a trade between these.

1. **Re-prefill from conversation pinning** — the cost of keeping a conversation on its machine.
2. **Prefill thrash between conversations** — the cost of not keeping it.
3. **Model-load thrash** — a load dwarfs a generation, so a machine that swaps constantly is not fast.
4. **Tokens per second while generating.**
5. **Time spent in queue.**

Churn is expected and bounded by cooldowns and metrics, never banned. "A large queue" has no fixed
definition: it is tuned by measurement, not declared.

## Facets

`Q` queue shape and admission · `P` priority and ownership · `M` model thrash · `C` conversation and
prefix thrash · `H` model residency holds · `F` fairness over one warm machine · `R` refusal posture and
the caller · `S` state across time · `E` what a machine may be believed to be

## The two thrashes, and the three claims about a warm machine

Two things are expensive to move. A **prompt the engine has already read** costs again when it is sent
somewhere else; a **model that was loaded and swapped out** costs again when it comes back. The `M`, `C`,
`H` and `F` facets are one system seen from those two costs, and they cannot be tuned independently: a
model swap discards the prefix cache, so model-thrash prevention tries not to pay that cost,
prefill-thrash prevention defends exactly that thing, and `SPEC-M1`'s slices manufacture it on purpose.

Three claims can be made about a warm machine. They name different objects, and what each is allowed to
*do* about what it names differs more — which is why they are three rules and not one:

| claim | keyed on | may it make another caller wait? |
|---|---|---|
| `SPEC-C1` — a client's declared chain | the response id the client named | only as a consequence |
| the **pin** | a conversation and a model | **never** |
| `SPEC-H` — a model residency hold | the conversation the router inferred | **yes — that is its entire cost** |

The word for the free rung is **pinning**; **re-prefill** is what it buys down, and **prefill thrash** is
what a fleet pays instead when conversations move between machines. A **model lease** (`SPEC-M1`,
`SPEC-M4`) is the same kind of claim one level up: not a conversation holding a machine, but a model
holding one.

What those four claims have in common is one primitive, and #476 ruled it is the only thing they have in
common: **bounded duration, who may end it, what it costs its holder**. It lives in `routing/claims.py` —
the earliest of a claim's bounds comes back *with the name of the bound* (`SPEC-H1`'s every-wait-names-its-bound,
#446, and #478's `bound_by` on a lease), a deadline either expires or is **ended** by the record that owns it,
and a prefix rebuild has one price rather than one per shadow that happens to want it (`SPEC-H3`). The
records themselves stay three tables with three TTLs and three invalidation rules, because that separation,
and not a proof over one table, is what keeps a displacement rule safe for a preference from ever firing on
a hard route. — #476, maintainer ruling 2026-11-28

---

## Queue shape and admission

### SPEC-Q1 — One queue feeds many machines
The fleet has one queue of waiters, each carrying the machines it may run on, and a slot freed anywhere
is awarded by the fleet-wide order — not to whoever parked on that machine.
**Decides:** a request waiting behind a busy box may be served by an idle one; a per-machine queue is an
assignment made too early, and if a machine goes offline or is switched off (#406) its waiters return
silently to the fleet queue — the ones with nowhere to return to are ended there and then.
— #386 ruling 1, #393, #406

### SPEC-Q2 — Never park a request that can start now
A request is queued only where no eligible candidate can begin it this instant; a full queue at one
candidate falls through to the next rather than becoming the answer.
**Decides:** fullness at the first-choice machine is not a refusal, and a busy candidate stays a fallback —
the walk reorders, it never drops. The same read is taken twice, at the ranking and again where the line
would be joined, because a slot another arrival took in between is the case it is for (#876). It answers
"may this be parked", not "should this start cold rather than wait for the warm one": that trade is #475, so
a machine warm for somebody else is no reason, and the only one built is this conversation's own warm pair.
— #314, #876

### SPEC-Q3 — A queue timeout is terminal
When the wait runs out the answer is "nothing in the fleet could start this in time". The waiter is not
retried onto another machine, because in one queue it has already contested every machine it was allowed
on — and the caller has already paid that wait.
**Decides:** a `504 queue_timeout` is a fleet verdict, not a hint to resend somewhere else. — #315

### SPEC-Q4 — A message in flight is never cut off
The router decides where a request goes and when it may begin. Once an engine is generating, nothing in
the router interrupts it: a machine is yielded at a boundary — before a slot is taken, or between turns.
**Decides:** a slice, a swap or a residency window may end a conversation's *run*, never its current
*turn*; a bound shorter than one turn means "one message, whatever it costs". — #441

### SPEC-Q5 — One ceiling bounds a request's whole wait
A request carries one absolute deadline over the sum of its waiting — the queue, a residency hold, the
pause between attempts, and each attempt's wait for an answer to begin — because the windows either side
of it bound their own halves only and were free relative to each other.
**Decides:** how long the router will keep working on a caller's behalf when that caller has no timeout of
its own. The ceiling ends a *wait* and never an answer, it shortens no failover that still fits inside it,
and the refusal says the router stopped the wait rather than naming a machine whose window ran out:
`504 request_timeout`, no `Retry-After`, since a retry pays the line fresh. — #616 ruling (option A)

## Priority and ownership

### SPEC-P1 — Ownership lifts a request one tier and no further
Owner High, Owner Medium, Other High, Other Medium, Owner Low, Other Low. Owning a server moves a
request exactly one rung up, and it loses only to a higher rung — never to a stranger on its own rung.
**Decides:** on a busy owned machine a stranger's High takes the freed slot ahead of the owner's Low,
while the owner's Medium still beats a stranger's Medium. Ownership is not "owner first" and it is not a
privilege on the owner's own box. — #386 ruling 2

### SPEC-P2 — The key's tier bounds the rank; the asked priority orders within it
A key's tier clamps the rank a request may be given. `x-priority` orders within that tier, never above
it.
**Decides:** a low-priority key cannot buy a high-priority slot with a header, and a key whose tier
disagrees with its header is the clamp working, not a bug. — #402, comment 13300 step 1

### SPEC-P3 — A keyless caller queues below every tier
An anonymous request has no priority of its own and waits behind every keyed caller.
**Decides:** keyless traffic is served, never favoured — and it holds no pin and is not counted as a
conversation, because a shared anonymous lineage would describe nobody's actual chat. — #208

## Model thrash

### SPEC-M1 — A model earns its load
*"When a model is loaded, it is loaded for X minutes. If no requests come in for that model in Y seconds,
it can be yielded early."* X = 3 minutes, Y = 60 seconds, both tunable. A model still being asked for holds
the machine for its lease; then the other model's queue gets a turn of the same length, and that rotation is
what replaces a rate cap.
**Decides:** paying a model load per message is a defect; a resident model is not pushed out the moment
another model is wanted; and silence, not demand, is what ends a run early. — #386 ruling 4, maintainer
ruling 2026-11-26 (which sets Y at 60 s where ruling 4 said 10 s)

### SPEC-M2 — A load is paid because a waiter is standing there
Loads are paid to serve a request that is queued now. Warming ahead of demand is allowed only on a
machine doing nothing else, targets the model the fleet actually used most, is priced from that pair's own
history, and stays off until an operator asks.
**Decides:** idle-time warming is legitimate; speculative loading under queue pressure is not. — #313,
#334

### SPEC-M3 — An unworthy swap is declined before the slot, and never starves a waiter
A swap the router can show is not worth it is refused before a slot is taken. Every swap guard — the
ping-pong cooldown, the quiet period, and `SPEC-M1`'s lease — releases to a waiter that has already waited
as long as the guard has left to run, and a model somebody is pinned to is not "unused".
**Decides:** starvation outranks cache-saving, and a refusal the caller could have been told about must
not be turned into a silent queue wait — that half is #403's decision. — #333, #344

### SPEC-M4 — A model's lease beats the ping-pong
A machine asked straight back to the model its own last swap dropped is refused while that model's lease
stands — `SPEC-M1`'s 3 minutes, cut short by 60 seconds of nobody asking. The record names it `rotation`
ahead of whatever else refused it, and carries the interval between the two swaps.
**Decides:** ping-pong prevention is a lease, not a cooldown or a rate cap; a model nobody wants may be
released before its lease ends; and the intervals stay in the ledger so the shipped number is checked
against traffic rather than argued from memory. — #381, #414, maintainer ruling 2026-11-26

## Conversation and prefix thrash

### SPEC-C1 — A prefix hint, not a route
`previous_response_id` keeps a conversation on the machine holding its prefix, and it may last longer
than minutes — resuming days later on a system with a long-running disk-backed cache. When that machine
is gone the chain is re-homed, never refused, and how long it can resume is bounded by what the engine's
cache can still answer.
**Decides:** a follow-up turn gets an answer on another machine instead of `503 sticky_target_unavailable`,
while a healthy holder still gets the chain back. It also answers #355: a chain may yield when its
pinned server starves. — #386 ruling 3

## Model residency holds

What is held here is a **(machine, model) pair**, claimed by the conversation that is warm on it. The lever
the router pulls is the model's residence on that machine — that is the thing it can decline to give up —
and the beneficiary is one conversation's prefix. The facet is named for the lever, to keep it apart from
a **model lease** (`SPEC-M1`, `SPEC-M4`), where the claimant is the model itself and no conversation is
defending anything. The settings keep their `conv_residency_*` names: renaming those is a migration, not a
rename (#477).

A machine holding a model should stay with it, serving the requests that want it, for a reasonable time,
until other factors make switching worth it — and a caller should never wait for a load on a machine when
another machine could take it now.

Those three rules are the repo's summary of that conversation. The residency ruling has **no verbatim
record**, unlike the fairness rulings below, which quote the maintainer directly from #472; a verbatim
record is needed before a residency change is scheduled against them.

### SPEC-H1 — A hold ends when the machine stops changing hands
A residency hold is short: it protects the warm prefix of a conversation coming back, and ends when
its window **and** its reply floor are spent, or at the think-gap. A queue for the pair ends a claim
neither early nor short (#664): waiters are counted, never acted on. Every wait names its bound, and
the ceiling is a starvation floor, never a service length. A claim reserves **one execution slot**,
not the machine: an arrival with a slot of its own is served beside the resident (#896).
**Decides:** a cap-length hold says which bound was reachable, not whether the mechanism failed; a
box of N slots still admits N conversations, and a one-slot box has none to spare.
— #165, #441, #446, #664, #896

### SPEC-H2 — The reason a hold was declined describes the arrival
Every declined hold records which rule declined it, in terms of the request that asked for it. A reason
about some other request is a wrong record, not a neutral one.
**Decides:** a column answering "why was this caller not held?" must be about this caller: `below-floor`
may only be written when the arrival was below the floor. — #465

### SPEC-H3 — A hold is priced in engine work; waiting bounds it, never decides it
A hold is worth the engine work it avoids: the re-prefill a box does not pay, and the output it produces per
unit of busy time. Charge only the wait a hold **adds beyond** what the caller would have queued for a free
slot anyway, and refuse when the work trade inverts. Caller patience bounds a hold and is reported as a cost
to cap; it is never the denominator of the verdict. Where the two readings disagree, work decides.
**Decides:** a residency verdict must name its unit — "2.8 s of someone's wait per 1 s of prefix saved" is a
patience reading, and a 1-slot box that produced half again the output with residency on is a work reading;
both were measured on one fleet, and only the work reading decides. — #165, #438, #466, #610

### SPEC-H4 — The machine that serves is the machine that is asked
A residency hold belongs to the machine that will dispatch, so when the fleet's queue hands a waiter a slot on
a different box, the hold is asked again of that box: the slot is given back before the wait and the caller
stands in the new machine's queue, at its own arrival, until the hold ends — one re-ask per request, inside
one hold ceiling.
**Recorded:** each ask's wait is in its own column beside the box that priced it (`residency_wait_ms`,
`residency_reask_wait_ms`), so a wait spent on a box the request never served is countable on its own.
**Decides:** a virtual pool and a direct `server/model` spelling are held the same way — which machine serves
decides the ask, not how the model was named. — #531, #532

### SPEC-H5 — A residency claim may steer the order, and holds nothing back
Where a conversation is warm on a machine that could begin this turn now, that machine ranks first among the
candidates that can — ahead of the score, beside a live pin rather than in front of it. It is neither
priority nor exclusivity: only startable candidates may move, so no waiter is overtaken, and while anything
can start now a claimed machine that cannot is walked past. When the whole fleet can only queue the caller
waits anyway, so home ranks first among the queue-only machines and joins the back of their line.
**Decides:** prefix locality without a second pin mechanism; a busy warm box never costs a caller a queue
turn while anything else can start; a fleet with nothing free spends the wait at home. — #535 27380, #922 B 29350

## Fairness over one warm machine

### SPEC-F1 — A warm machine is shared in slices
*"Conversation A gets a time slice, then conversation B, then conversation C, then it would go back to
conversation A."* A hold is a bounded slice, so a conversation that keeps asking does not define its own
turn.
**Decides:** rotation must not be a function of how many requests a client happens to have outstanding,
and a conversation deep into a run yields when its window and its floor are both spent — not to whoever
queued next, and not at a reply count (#664). — #472, #664

### SPEC-F2 — Priority outranks the machine's turn order
*"Priority decides"*: the A/B/C rotation assumed equal priority, and a conversation arriving at a higher
priority wins the turn. Rank orders the fleet; the rotation only orders equal-rank traffic, and a held
caller keeps its rank while it waits.
**Decides:** waiting for a warm machine must not cost a High caller its rank — being held is not being
queued afresh. — #472

### SPEC-F3 — A slice boundary is allowed to beat the pin
Ending a conversation's turn costs the next visit a cold prefix, and paying that occasionally is the
point of slicing: 1/10th or 1/100th of the time, not on every message.
**Decides:** a boundary may break affinity — nobody owns a warm machine until their slice ends — and the
slice is `conv_residency_window_s` of ownership **and** `conv_residency_min_replies` replies, both
spent: ruled an AND by #664, because *"if you can get 20 replies in 60 seconds, good for you. You still got
the 60 seconds. The point is to limit prefilling, while not starving other agents."* No reply count cuts a
fast run short, and both numbers are configurable. What a boundary *costs* is still #438's and #466's to
settle. — #472, maintainer rulings 2026-11-26 and 2026-12-11

### SPEC-F4 — A newcomer gets no carve-out
*"I would expect new conversations to either be refused or timed out. I would lean towards time out at the
moment. We can implement caps later."* A newcomer contends like any other: no admission reservation for a
conversation that has never been served, and the cap question stays a later decision.
Ruled again 2026-11-29 (#513): at that bound the refusal is not the first answer. An arrival that
outranks the weakest waiter on its line takes that place; the weakest goes to the **tail** — still
waiting, never refused, its wait limit untouched. In the queue only: nothing already running is stopped.
**Decides:** overload is answered at the fleet bound, not by protecting the incumbent — and evicting the
longest-waiting must not act as a jump-the-queue for whoever arrived last. — #472, #513

## Refusal posture and the caller

### SPEC-R1 — Refuse only at the fleet bound
Refusals are rare, and they happen at one global depth the admin can adjust. Connections may wait a long
time to begin being served: a model that cannot be served now may be served in two minutes, so queue it.
The depth ceiling is a backstop, not a statement of patience.
**Decides:** one saturated machine's own queue depth is not a fleet-wide refusal rule, and a per-machine
cap must be replaced — by bounding how much one key may have waiting — before the line is removed.
— #386 ruling 6, #409, #342

### SPEC-R2 — A cold load is waited out, and a doomed load is paid once
A load the engine reports as loading is waited out, then answered with a `Retry-After` rather than a
silent skip. A failed load is remembered for that server-and-model, so the queue pays it once.
**Decides:** an engine that cannot answer is not a machine to step over, and a line of waiters does not
each trigger the same doomed load. — #312

### SPEC-R3 — A caller who hangs up stops the router's work
A client that disconnects ends the router's work mid-attempt, not only while queued: no failover, no
health penalty, and a `499` row rather than a transport failure.
**Decides:** a departed caller costs queue capacity and engine time to nobody, and a flaky client cannot
damage a server's standing. — #169, reversed by #322

### SPEC-R4 — A refusal never exposes another tenant's machine
A refusal explains the caller's own options — wait, retry, try later — and never names a shared server's
load state or blames a machine. The machines ride the log line.
**Decides:** `queue_full` is explained without revealing which host is full; a note may name a machine
only when it is the one this caller should wait on. — #206

## State across time

### SPEC-S1 — What a machine is good at survives a restart
Scores the router paid for by measurement are its knowledge, and a restart must not discard them.
**Decides:** the first request after a boot is not decided blind — and a benchmark at registration and a
measured score are two answers to the same question, which is #413's decision. — #386 ruling 5

## What a machine may be believed to be

### SPEC-E1 — Warm beats score
A machine known to hold a model beats an eligible machine that would have to load it, whatever its
latency scores say.
**Decides:** a cold box measured faster does not take traffic from a warm one — but a capability the warm
box lacks outranks warmth, and an engine that proved it cannot serve a route outranks both.

### SPEC-E2 — Absence of evidence is not evidence of absence
A capability that answers `false` excludes a machine; a capability nobody answered keeps it. `unmeasured`
never reads as unsupported.
**Decides:** a silent engine is the last choice, never a disqualified one, and dropping a row nobody could
read must not end up refusing every model on an engine that reports nothing. — #64, #239

### SPEC-E3 — An answer's source decides its authority
An origin's own answer, or a shipped table measured at that version, may exclude a machine and skip a
load. An inference read from an engine may cancel a probe and order, never exclude. An operator's declared
word outranks a probe, and a live answer outranks a stored verdict.
**Decides:** proven-absent removes the machine from candidacy; a guess only reorders it. A route verdict
is one of three inputs — route, capability, load state. — #305, #317, #327, #330

### SPEC-E4 — Resident is what three current facts agree on
A model is resident where this process's warm flags, the engine's own load-state answer, or a request in
flight on the scheduler say so. Those facts reach the scheduler by one-way projection, and every mirrored
claim carries the deadline of the claim it mirrors. `unknown` is never folded into `loadable`, and an
engine calling a model absent does not lift a router's hold.
**Decides:** a copy cannot outlive the fact it copies, and a machine nobody routed to recently is not
"empty". — #366, #397

### SPEC-E5 — Inference about a one-model machine only ever turns the flag on
What the router infers about a single-model engine may set `single_model_mode` true and never false; a
value a person set wins forever.
**Decides:** an engine that stops reporting does not make a one-model box look multi-model, and a human's
override is permanent. — #255

---

## Also binding, catalogued in `routing.md` §11

Eleven decisions that shape what the router records, stores, and defends, rather than the queue order a
`SPEC-*` id proves. They get no `SPEC-*` id because an id carries a queue-behaviour proof, and these have
none: they are guarded by their own implementation tests.

- **A router-authored ledger row is never counted as traffic** — it is shown as the router's own work, not
  a request someone made. — #334
- **The engine-address guard is a standing check on the health cadence**, not a save-time-only one: a
  stored hostname that resolves somewhere the policy forbids disables the server under its own guard
  cause until a person re-enables it, and a lookup failure is an outage, not a violation. — #289, #331
- **A virtual model never widens a key's privacy envelope**: a private key resolves a pool's entries
  against its own servers only and is refused when none of them serves a listed model, so naming a pool
  is not a route to another account's hardware. — #712
- **A federated model is asked for by its full id**: a peer's models are candidates only for a request
  that named `<handle>/`, so a bare model id never reaches another organisation's machines and naming a
  virtual pool cannot federate implicitly. Full-id-only is a first step, not a ruling against bare-id
  federation — widening it is #1179's, once this router can schedule a remote queue honestly. — #1186,
  #1177
- **Conversation residency does not reach the stateless single-shot endpoints**: a speech, image,
  embedding or structured-decision request answers once and forgets, so it carries no conversation
  identity and no residency hold is ever asked of it, and the exemption is reopened only by evidence that
  such an engine keeps per-session state. — #690, #984
- **A model row is either the engine's claim or the router's, and says which**: an engine that publishes no
  model list may be catalogued only by a family this router detected, from an endpoint that engine does
  answer or the single model that family ships — never by a guess, and never over a refusal that smells of
  a credential. — #523
- **Admission answers from the current truth and never from a clock**: every write that changes what
  eligibility may answer invalidates the cached read-set before the next request is admitted, routing
  settings are ruled out of that read-set rather than assumed out, and another worker's copy is bounded by
  a shared generation that a watched write bumps inside its own transaction and that every admission reads
  before it uses a cached entry — a decision taken, not one invented in code. — #630, #839
- **A warm claim outranks the instrument's memory**: the conversation registry spares a conversation a
  residency claim is defending from both its idle window and its ceiling, and a chain whose identity a
  ceiling took resumes at its own turn rather than restarting at turn 1 — while a mutation, a fork, and an
  identity that expired are still new. — #629
- **The candidate-side reads get widened in SQLite by configuration first, and only what remains may be
  cached — then only event-driven, never by a clock**: and a ruled list of routing facts (rolling error
  rates and warm scores, residency claims and turn order, queue state, settings freshness) is never
  served from a cached view at all, because a stale answer about who holds a machine is a correctness
  bug, not a performance trade. — #542
- **The router never estimates whether a request fits a machine's window**: the candidate walk chooses from
  what it already reads — door, route surface, answered capability, residency, measured score — and an
  engine that refuses the turn for size is the answer, forwarded with its own wording and recorded against
  that machine so a person can count how often this stance costs anything. Checking the fit first, routing
  around a mismatch, and the pin rule that would stop a conversation re-anchoring on a too-small machine are
  parked, not rejected. — #573
- **A thinking level is the engine's to accept or refuse, never the router's to judge**: the router stores
  the level an operator pinned, injects it where the request left the field unset, and relays the engine's
  own `unknown reasoning effort` when the engine gives one — it checks that a machine has the `reasoning`
  channel, never how a level is spelled, because a level list is a snapshot of a chat template that gets
  rewritten afterwards, and the measured box's own error sentence omits the level its template defaults
  to. Validating a stored level on save and refusing one at dispatch are parked, not rejected. — #504
