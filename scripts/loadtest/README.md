# Router load-test tooling (`scripts/loadtest`)

A small, dependency-free load and probe client that drives the router's **OpenAI-compatible `/v1`
proxy** — the same surface a real inference client hits — and prints **semi-structured reports that
name the feature each run exercised**. It is built for two jobs from the dev-approved batch:

- **#92 — functional probe:** list every advertised model, then exercise each one (sequentially and
  in random mode), across both the chat and embeddings routes.
- **#93 — load generation:** a concurrency **stress** run (many in-flight requests to exercise
  queueing, load-balancing, failover, keep-alive), a multi-**hour soak** that reports a running
  connection-stability summary, and a **batchsoak** shaped for single-model-mode fleets (#98):
  warm-up, sticky model phases, gate-collision bursts, quiet drain, opt-in per-server attribution.
- **#96 — feature coverage:** a **features** matrix (short/long context, image, tool-calling,
  parallel queue) where every request tests exactly one feature, on both transports.
- **#97 — reasoning effort:** a **reasoning** comparison that asks the SAME question at each
  reasoning-effort level per model and reports whether the knob changes output depth/length.
- **#200 — resolution-surface and offered-load fairness:** `--bare-pct` sends the model's **bare**
  (unqualified) id as well as the advertised namespaced one and reports the two separately, and
  `--fair-server` gives each server an equal number of workers instead of letting the advertised id
  count decide who gets loaded.
- **#363 — offered-load *shape*:** `batchsoak --pool-phase` keeps **one** model resident per pool/lane
  for a whole phase (with `--phase-seconds`, a clock-driven one), which is the batch shape a
  `single_model_mode` engine can reach 10 req/min on; the default per-worker stickiness measures gate
  **churn** instead. Sampled runs also print `engine_model_changes` — the machine's own model
  transitions — so a report cannot read `model_switches=0` as "the engine never swapped".
- **#101 — realtime sessions:** a **realtime** mode that drives the router's WebSocket
  `/v1/realtime` turn protocol (#100) — open/close, concurrent sessions, sustained load with
  reconnects — and lines realtime sessions up against plain-HTTP and SSE request styles.
- **#195 — security probe:** a **secprobe** mode that GETs and HEADs the paths a scraper hunts
  (`.env`, `.git/config`, the SQLite file, config manifests) plus every public and admin surface, and
  writes a verdict for each one. It sends no inference and needs no client key, so it can run against
  any instance you administer — see "Security probe" below.

Only `httpx` is used (already a router dependency); the `realtime` mode additionally uses the
`websockets` client (already a workspace dependency — the same one the router's own realtime
tests drive). Run it as a module from the repo root:

```bash
uv run python -m scripts.loadtest <subcommand> [flags]
```

## Authentication

The tool talks to the **proxy** (`/v1/...`), so it authenticates with a **client key**
(`sk-lr-…`), *not* an admin token. The key can come from any of:

```bash
--api-key  sk-lr-...           # or
--key-file ./key.txt           # keeps the key out of shell history; or
BUNCHA_AI_API_KEY=...        # environment variable
```

The base URL defaults to `http://127.0.0.1:8000` and is overridable with `--base-url` or
`BUNCHA_AI_BASE_URL`.

**Driving the anonymous tier.** Any inference mode also runs with `--no-key` (#208), which sends no
credential at all, so the request lands on the router's anonymous tier — the only way to load-measure
`allow_anonymous_access`. It needs that switch on and at least one `share_scope == all` server, or every
request answers `401 missing_key`. What it measures is *not* the same subject as a credentialed run of
the same shape: keyless traffic queues at rank 10, below every credentialed combination, reaches only
servers shared with everyone, is capped per source address by `rate_limit_per_ip_unauth_per_min` and by
`anonymous_max_request_body_bytes`, and leaves `key_id`/`user_id` NULL in the ledger. The report header
names which tier ran, so a keyless report cannot be misread as a credentialed one. `--no-key` cannot ride
along with `--api-key` or `--key-file` — that combination measures nothing — but it does override an
`BUNCHA_AI_API_KEY` left in the shell, since the flag states the intent and the environment does not.

A key is shown once and stored only as SHA-256, so it cannot be re-read. To mint a throwaway demo
key (attached to an admin, which routes to every live server) and revoke it afterwards:

```bash
uv run python -m scripts.loadtest.mint_key create --user admin --name loadtest-demo
# -> {"key_id":7, ..., "raw_key":"sk-lr-…"}   (capture it now)
#   write the raw key to a file and pass --key-file, e.g.
#   printf '%s' '<raw_key>' > /tmp/lr_key.txt
uv run python -m scripts.loadtest soak --key-file /tmp/lr_key.txt ...
uv run python -m scripts.loadtest.mint_key revoke --id 7   # soft revoke: sets revoked_at
```

`revoke` sets `revoked_at` (exactly like the admin API) rather than deleting the row: a key that
already has `RequestLog` rows cannot be hard-deleted without a foreign-key violation. It also defaults
the new key's `priority` to `high` — deliberate for a load client, so its traffic is not queued behind
background keys.

`mint_key` opens the router's **own database** (`buncha_ai.db`, i.e. its `data_dir`), so it works only
where that DB lives — the machine running the router. Against a remote router, mint through the admin
API instead: `POST /admin/api/v1/keys` (`{"name": …, "priority": "high"}`, key shown once) and
`DELETE /admin/api/v1/keys/{id}` to revoke it (`admin/keys.py:50,141`).

## Subcommands

| Subcommand | What it does | Load shape |
|---|---|---|
| `list`   | Enumerate advertised models and the route each is probed on | none |
| `probe`  | One request to **every** model, sequentially, chat/embeddings chosen per model | 1 concurrent |
| `random` | N iterations, each picks a uniformly random advertised model | sequential |
| `stress` | N requests capped to `--concurrency` in-flight over one shared connection pool | burst |
| `soak`   | Continuous load for `--duration` seconds with periodic stability summaries | sustained |
| `batchsoak` | Sticky-model soak for single-model-mode servers: warm-up, batch-affinity phases (per worker, or shared across the pool/lane with `--pool-phase`, #363), periodic gate-collision bursts, quiet drain, opt-in attribution | sustained sticky + periodic bursts |
| `features` | Single-feature matrix: short / long / image / tools / queue, on both transports | 1-per-model or N-at-one-model |
| `reasoning` | Reasoning-effort comparison: same question × each effort, per model, both transports | 1 baseline + 1-per-effort-per-model |
| `realtime` | Realtime websocket sessions on `/v1/realtime`: style comparison, concurrent sessions, sustained sessions + reconnects | 1-per-model-per-style, N-at-one-model, held sessions |
| `secprobe` | Security probe (#195): the scraper's path battery, the local-file-inclusion shapes a scanner asks for (`/etc/passwd`, `/proc/self/environ`) (#445), every public and admin surface unauthenticated, control paths that must answer as themselves, and the browser-facing hardening headers #281 — each for its value, the CSP for its presence; verdicts written to the report, with a tally of which `server:`/`via:` values answered the run (#445). `--engine-addresses` adds the stored engine-host classification (#289). Reports `Strict-Transport-Security` as its own advisory verdict line (#444) | **none** — GET/HEAD only, no credential, no inference (`--engine-addresses` wants an admin token for two admin GETs, still no writes) |
| `streamprobe` | Evidence probe for the stream-to-upstream lever (#434): the same prompt to one model through three legs — lever off, lever on, caller streaming — then a verdict on whether that engine family has earned the lever by default. Moves `stream_to_upstream` on that one server and puts it back | **none** — `--reps` sequential requests per leg, needs a client key **and** the server owner's admin token |

`probe`, `stress` and `soak` use a **route-flip fallback**: the `/v1/models` *list*
carries no capability flags, so the tool guesses chat-vs-embedding from the model id (and the owning
server) and, if that route rejects the payload's **shape**, retries once on the other route before
marking the model failed (#113's bad-vector-shape case is the reason it exists). `random` makes the
same guess but sends each pick once, with no flip — a misclassified model fails there rather than
being retried on the other route.
An **availability refusal is terminal and never re-routed** (#214): `queue_full`, `queue_timeout`,
`model_warming`, `model_load_failed`, `model_swap_cooldown` (#333), `model_unavailable`,
`server_offline`, `sticky_target_unavailable`
and `client_cancelled`
are the router's capacity answer, not a route signal. Re-booking them doubled the offered load on the
server that had just refused, turned a queue refusal into a fabricated request-shape 400 on the flipped
route, and recorded the flip's transport instead of the one the run sent — run D measured 2.01 refusal
rows per client refusal against a router that had only ever said `queue_full`. The #64 capability denial
(`capability_not_supported`) is terminal for the same reason: every candidate had already answered
*false*, so the other route holds the same answer (`scripts/loadtest/client.py:170-186` is the
never-flip set). Transport failures are terminal too: the request never reached a route to misclassify.

> **What a `queue_full` refusal means changed on #314, so read older reports with care.** The client
> rule above is untouched, but the *router* now walks on past a machine whose queue is full and tries
> the next candidate, because a full queue cost it nothing — no slot, no wait. It answers `503
> queue_full` only when every candidate that could have taken the request was full. A run's
> `queue_events` therefore drops in **count** (a full machine is now a hop, not an answer) and in
> **meaning** (a remaining row says the whole fleet was full, not one server). `queue_timeout` is still
> terminal at the router — that caller already paid `queue_wait_timeout_s` in the router's one line, which every
> machine it may run on was contesting while it waited — so
> comparing a pre-#314 report with a later one is comparing different questions.

## Common flags

```text
--base-url URL          proxy base URL            (default http://127.0.0.1:8000)
--api-key / --key-file  client key (sk-lr-…)
--no-key                send no credential: drive the router's anonymous tier (#208) — see
                        "Authentication" above for what that tier is and what it can reach
--filter SUBSTR         restrict the model surface to ids/servers containing SUBSTR
                        (e.g. --filter apoc, --filter 0.8b) — see "Choosing load shape" below
--prompt TEXT           chat prompt (default "Reply with exactly one word.")
--stream                exercise the SSE streaming path instead of non-stream JSON
                        (stress/soak/batchsoak instead accept --stream-pct to mix the two per
                         request — see below; the two flags are mutually exclusive)
--timeout SECONDS       per-request timeout      (default 120)
--out PATH              append the whole run directly to PATH, flushed per write (#94):
                        no shell redirection needed, so a reclaimed console cannot eat the report
--insecure              skip TLS verification (for https servers)
```

`secprobe` is the one mode that needs **no client key** (#195): it asks for no inference, so a security
pass never depends on minting a credential against the instance under test. Its own flags are
`--probe-timeout SECONDS` (default 10 — it never waits on a completion), `--path PATH` (repeatable, adds
to the battery), `--no-head`, and `--json-out PATH`.

`--engine-addresses` (#289) is the one part of it that does want a credential: with
`--admin-token TOKEN` (or `BUNCHA_AI_ADMIN_TOKEN`) the run also reads
`GET /admin/api/v1/settings` and `/servers` — two GETs, nothing written — and classifies the stored
engine host of every **direct** server with the same `engine_address_verdict` the router's health cycle
asks, printing `allowed`, `blocked`, `private-forbidden`, `unresolved` or `router-marked` per row and
counting the first two as findings (exit 2). That is the reading available *before* a server is taken
out of rotation: a host whose DNS answer has moved into the metadata range shows up while the server is
still routing. The lookup is the machine running the pass, so a row prints what was seen here beside
what the router marked it with, and `unresolved` is not a finding — a resolver outage is availability,
not policy, the same rule the router applies. Without the token the pass prints that it was **skipped**
and says so in the `--json-out` record, because a check that did not run must not read as a clean pass
(#195 comment 5303).

```bash
uv run python -m scripts.loadtest secprobe --base-url https://router.example \
  --admin-token "$ADMIN_TOKEN" --engine-addresses
```

Stress:   `--requests N` (default 200)  `--concurrency N` (default 16)
          `--seed N` (#250): fix the random picks — see "Repeating a run" below
          `--stream-pct PCT` (#126): ~PCT% of chat requests ride SSE, the rest JSON
          `--bare-pct PCT` (#200): ~PCT% of requests address the model bare (unqualified)
Soak:     `--duration SECONDS` (default 3600 = 1h)  `--concurrency N` (default 8)
          `--seed N` (#250): fix the random picks — see "Repeating a run" below
          `--report-interval SECONDS` (default 30)  `--delay SECONDS` (per-request rate limiter)
          `--failfast-after N` (default 8)  `--failfast-timeout SECONDS` (default 70 — above the
          router's 60s queue timeout, #134)  `--stream-stall-timeout SECONDS` (default 30; 0 disables)
          `--cool-off SECONDS` (default 60, the *base* window)  `--cool-off-after N` (default 3)
          `--cool-off-max SECONDS` (default 900, escalation cap)  — see
          "Surviving an engine outage" below
          `--stream-pct PCT` (#126): ~PCT% of chat requests ride SSE, the rest JSON
          `--bare-pct PCT` (#200): ~PCT% of requests address the model bare (unqualified)
Batchsoak: `--duration SECONDS` (default 3600 = 1h)  `--concurrency N` (default 2 sticky workers)
          `--seed N` (#250): fix the random picks — see "Repeating a run" below
          `--delay SECONDS` (default 6, per-worker floor)  `--jitter SECONDS` (default 4 added at random)
          `--sticky-min/--sticky-max N` (default 15..28 requests per model phase)  `--max-tokens N` (default 24)
          `--pool-phase` (#363): ONE model per pool/lane at a time, all its workers moving together —
          the batch shape a single-model server can reach 10 req/min on; see "Batch-affinity soak" below
          `--phase-seconds SECONDS` (#363): end a phase on the clock instead of on the request budget
          (0 = default, the request-count form, so existing `--seed` runs stay comparable)
          `--no-warmup`  `--burst-every SECONDS` (default 300; 0 disables)  `--burst-k N` (default 4)
          `--quiet SECONDS` (default 30)  `--drain-grace SECONDS` (default 120)  `--no-weight`
          `--report-interval SECONDS` (default 30, same as Soak)
          `--cool-off`/`--cool-off-after`/`--cool-off-max`/`--failfast-after`/`--failfast-timeout`/
          `--stream-stall-timeout` as for Soak
          `--retry-after-max SECONDS` (default 30; 0 disables — #182, see "Batch-affinity soak")
          `--admin-token TOKEN` (opt-in read-only per-server attribution; or BUNCHA_AI_ADMIN_TOKEN)
          `--json-out PATH` (opened truncated at run start, then one line appended per checkpoint)
          `--stream-pct PCT` (#126): mix transports per request — see "Batch-affinity soak" below
          `--bare-pct PCT` (#200): mix model-id forms per request — see "Batch-affinity soak" below
          `--per-server-concurrency N` / `--fair-server` (#200): one fairness lane per server with N
          sticky workers each instead of the shared `--concurrency` pool — see "Per-server fairness
          lanes" below
          `--lane-pin qualified|bare` (#200): the id form inside those lanes — `qualified` (default)
          holds a lane to its server and ignores `--bare-pct`, `bare` mixes forms inside lanes
Random:   `--iterations N` (default 50)  `--report-every N` (default 10)
          `--seed N` (#250): fix the random picks — see "Repeating a run" below
Features: `--feature short|long|image|tools|queue` (repeatable; default: all five)
          `--context-tokens N` (default 2048)  `--parallel N` (default 8, queue mode)
Reasoning: `--question TEXT` (fixed multi-step word problem by default)
           `--efforts a,b,c` (default `low,medium,high`)  `--max-tokens N` (default 1024)
           `--knob NAME` (default `reasoning_effort` — override for engine-specific equivalents)
Realtime:  `--turns N` (default 2 — comparison turns per model, per style)
           `--concurrency N` (default 8 — simultaneous sessions per model)  `--sessions N` (default 4)
           `--duration SECONDS` (default 30 — window the sessions are held open)
           `--max-tokens N` (default 128 — output cap applied *identically* to all three styles;
           large enough that reasoning engines reach visible output, small enough to bound each turn)
           There is no `--seed` here and none is needed: this mode asks the same question in the same
           order at the same cap (#97's discipline), so it draws nothing to reproduce.

## Repeating a run (`--seed`, #250)

`random`, `stress`, `soak` and `batchsoak` pick models at random, and until #250 had no way to be given a
seed: two runs of the same command against the same router drew different sequences, so a report could not
be re-run and compared, and "run this and you get what I got" was not sayable.

`--seed N` fixes the sequence. It covers everything a run draws from one generator — model and lane picks,
the sticky phase lengths, the `--jitter` gaps, the `--stream-pct` and `--bare-pct` coin flips, the burst
targets — so the same command with the same seed over the same model surface issues the same requests.

```text
python -m scripts.loadtest batchsoak --duration 900 --concurrency 2 --seed 4242
=== Batch-affinity soak — 12 model(s) (11 chat, 1 embedding), 2 sticky worker(s), 900s ===
  - seed: 4242 — re-run the same command with --seed 4242 for the same pick sequence
```

Two things about that header line:

* It is printed **whether or not you passed a seed**. `seed: none` in a report means the sequence was not
  fixed, so that report is not comparable with another one — which is the state a report used to leave
  unreadable.
* The seed is not a guarantee of an identical report. Which *answers* arrive still depends on the router's
  queues and the engines' state; a seed fixes the offered load, and that is what makes two runs comparable
  at all. A run whose request count differs (a machine busy elsewhere, an engine that answered slower)
  consumed a different slice of the same sequence.

**The default stays unseeded on purpose.** A soak exists to sample the machine, not to measure one fixed
sequence, and quietly defaulting to a seed would make every soak report the same draw. Pass the flag when
you want reproducibility and quote the number the header printed.

`list`, `probe`, `features`, `reasoning`, `realtime` and `secprobe` have no `--seed`: they draw nothing, and
a flag they could not honour would read like a reproducibility knob that silently does nothing.

## Reading the reports

Every run prints a header naming the **features exercised** and **what it actually did**, then a
summary:

```text
requests=…  success=…  failed=…  success_rate=…%
status: 200=…, 400=…, 502=…                # raw status histogram
errors: upstream_error=…, engine_error=…    # error-class histogram
latency_ms: mean=… min=… p50=… p95=… p99=… max=…
reconnects(transport): N  max_consecutive_failures: N
attribution: 4xx_probe_or_request=N  5xx_upstream=N  transport=N
fault buckets: availability=N  engine=N  transport=N      # #134 — every failure, exactly one bucket
queue_events(503+504)=N                     # stress, soak, batchsoak final lines + features' queue report
transport mix: N/M requests rode the SSE path (P%)      # only when a run genuinely mixed transports
[json] requests=… ok=… rate=…%  status: …  errors: …  latency_ms p50=… p95=…
[stream] requests=… ok=… rate=…%  status: …  errors: …  latency_ms p50=… p95=…  ttfb_ms p50=… p95=…
id-form mix: N/M requests were sent bare (unqualified) (P%)   # only when --bare-pct mixed forms
[bare] requests=… ok=… rate=…%  status: …  errors: …  faults: …  latency_ms p50=… p95=…
[namespaced] requests=… ok=… rate=…%  status: …  errors: …  faults: …  latency_ms p50=… p95=…
```

The **`attribution`** line is the one to trust when something looks alarming:

- **4xx** (`400`/`409`) are **probe/request-shape** signals — the single chat-vs-embeddings guess is
  wrong for that model, or the engine rejects the body shape (e.g. LM Studio rejecting a large
  embedding batch). They are **not** router faults.
- **5xx** (`500`/`502`/`503`/`504`) are the **router/upstream** errors the soak and stress are meant
  to surface. `503`/`504` additionally count as **queue events** — the router refusing or timing out
  a slot.
- **transport** (`status 0`) counts connection-level failures (reconnects); `max_consecutive_failures`
  shows the worst sustained-failure streak.

The **`fault buckets`** line (#134, run B2 evidence) classifies every failure by *cause*, not status
family — because a healthy-but-full router and a broken router used to look identical in one 5xx blob:

- **availability** — the router's own admission/capacity refusals: `503 queue_full` / `model_warming`
  / `model_load_failed` / `model_swap_cooldown` (#333) / `server_offline` / `model_unavailable`,
  `504 queue_timeout`, sticky
  `sticky_target_unavailable`,
  plus their stream-path twins (`http_503`/`http_504`, which carry no JSON error envelope). These are
  *fleet pressure*, not faults — and they are the client-side mirror of the #133 null-server refusal
  rows, so this bucket is countable on both sides of the ledger (see "Reconciling" below).
- **engine** — `engine_error`/`upstream_error` classes and the 500/502 answers: the router *did*
  dispatch and the engine behind it failed.
- **transport** — client-side aborts: fail-fast stall-guard trips, `--stream-stall-timeout` cuts
  (`stream_stall_timeout(…)`), dropped connections (`transport_error`/`stream_error`), worker crashes.
- **request** (shown only when nonzero) — probe-shape 4xx; **other** — anything unclassified.

A soak over an oversubscribed small fleet should be availability-heavy with `engine=0` (run B4a:
99% availability refusals, zero engine faults); engine-heavy means the engines themselves are dying.

The **`transport mix`** block (#126) prints only when a run genuinely mixed transports (a
`--stream-pct` run, or a `--stream` run whose pool holds embeddings): per-transport success rate,
status/error histograms and latency — plus **TTFB** on the SSE side — so a stream-only fault cannot
hide inside a blended average. Embeddings always count as `json` (they have no SSE form, #113).

The **`id-form mix`** block (#200) prints only when a `--bare-pct` run genuinely mixed forms, and
splits the same numbers per form. Read it as a **resolution** split rather than an engine split: a
bare id is scored across every authorized server hosting it (and falls back to a uniquely-named
profile, or to reading the whole string as an engine id containing a slash), so a fault or a latency
outlier sitting in the `bare` bucket while `namespaced` stays clean is the multi-candidate path, not
a slower engine. Unlike transports, **embeddings are eligible** here — a bare embedding id is exactly
the case where two servers host the same id. Cool-off still keys the advertised model, so an outage
retires both forms of a dead engine together.

For a soak, a healthy run is **5xx_upstream=0, transport=0, queue_events=0, fault buckets all zero**
with a stable `max_consecutive_failures`. A drift of 502s late in a run (100% early, degrading later)
is the signature of **engine model churn**, not a router queue problem — see below.

## Single-feature modes (`features`, #96)

The spec rule: **each request tests exactly ONE feature**. `features` runs a matrix — every chosen
feature on every chat model, each on both transports (non-streaming JSON *and* SSE streaming), plus
a final comparison table that lines the sections up side by side (`--stream` forces stream-only).

| Feature | The one thing it exercises | Pass criterion |
|---|---|---|
| `short`  | baseline chat route, one-word prompt | 2xx |
| `long`   | a ~`--context-tokens`-word prompt filling the input context — nothing else mixed in | 2xx |
| `image`  | one tiny 8x8 PNG via the OpenAI `image_url` content part | 2xx |
| `tools`  | a `get_weather` tools schema + trigger prompt (short prompt only) | a `tool_calls` response — a plain answer is recorded as a **miss** |
| `queue`  | `--parallel` simultaneous identical requests at **one** model — admission/queueing only | 2xx/503/504 all measured; 503/504 are the *intended signal*, not faults |

Classification is deliberately three-way so results stay honest:

- **skip** — a 4xx: the engine rejects that feature shape (e.g. a vision-less model on `image`).
  Counted as `skipped_4xx(unsupported)`, never as a failure. (The router's client-facing model
  retrieve carries no capability flags, so this conservative probe *is* the detection.)
- **miss** — 2xx but the feature wasn't demonstrated (tool request answered without a tool call).
- **failure** — 5xx/transport. Any of these makes the matrix exit **2**; skips/misses do not.
  A 401 aborts the whole matrix immediately (exit 1).

Embedding-only models are excluded (all feature modes are chat-route). A run looks like:

```bash
uv run python -m scripts.loadtest features --key-file /tmp/lr_key.txt --filter apoc \
  --feature long --feature tools --feature queue --context-tokens 2048 --parallel 6 \
  --out /tmp/opencode/features.txt
```

## Reasoning-effort comparison (`reasoning`, #97)

The knob under test is the OpenAI-compatible **`reasoning_effort`** request field. The router rewrites
`model` on the chat routes and otherwise relays the client's body — so the knob reaches the engine
untouched and a rejection comes back as the engine's own 4xx, which the mode attributes as *knob
rejection*, separately from a model fault. `--knob` renames the field for engines that spell the
equivalent differently (thinking budgets etc.). Two router behaviours do touch that body, and neither
can rewrite the knob: it fills a **missing** field from the candidate's stored generation defaults
(#150, fill-missing only — a field the client sent is never overwritten, `proxy/router.py:1041`), and on
SSE streams it adds `stream_options.include_usage` for the live-verified families (`lmstudio`, `omlx`)
when the client did not set it, then strips the extra usage chunk from the relay (#159,
`proxy/router.py:229-232`). Read `IGNORED` with the first of those in mind: a model row carrying stored
defaults is a confounder, so compare against the knob-less baseline row the mode always sends first.

Per model, one **fixed question** is asked repeatedly — the *only* thing varied is the effort value:

1. a **baseline** request with **no knob at all** (reference length; also the attribution anchor —
   a 4xx here means the model is unusable, a 2xx here plus 4xx on knob runs means the knob itself
   was rejected);
2. one request per effort (`low`/`medium`/`high`, `--efforts`) per transport — non-streaming JSON
   *and* SSE streaming (`--stream` forces stream-only).

The per-model table reports, per row: status, **completion tokens**, **reported reasoning tokens**
(`usage.completion_tokens_details.reasoning_tokens` — where the engine exposes it), **answer/reasoning
character counts** (reasoning text read from `message.reasoning` / `reasoning_content`, or from the
SSE deltas under streaming), and **latency + TTFB**. The verdict per model:

- **VARIES** — output length or reasoning depth materially changes across efforts (the acceptance
  criterion for a reasoning-capable model);
- **IGNORED** — the engine accepts the knob but every effort produced identical output;
- **SKIPPED** — the engine rejects the knob (4xx) or the model rejects even the baseline: a clean
  skip, never a manufactured failure;
- **FAULTED** — every comparison run hit 5xx/transport.

Only 5xx/transport errors are faults (exit **2**); VARIES/IGNORED/SKIPPED all exit **0**. A 401
aborts immediately (exit 1). `--max-tokens` defaults to 1024 so the effort can express itself;
capped runs (`tok=1024` rows) show it explicitly rather than hiding it.

```bash
uv run python -m scripts.loadtest reasoning --key-file /tmp/lr_key.txt --filter apoc \
  --max-tokens 1024 --out /tmp/opencode/reasoning.txt
```

## Realtime websocket sessions (`realtime`, #101)

The router's realtime turn protocol (#100 — `GET /v1/realtime`, docs/api.md §8) is a WebSocket
session: the client connects with a client key, sends `response.create` turns, and receives
`response.output_text.delta` chunks ending in `response.completed`. This mode drives that surface
the way the other modes drive HTTP, and a realtime turn carries **only the fixed prompt** (no
tools, images, or reasoning knobs), so a failure points at the realtime path alone — the #96
single-feature rule.

Three sections, one report:

1. **Request-style comparison** — the *same* fixed prompt and the same `--max-tokens` cap run three
   ways per model, `--turns` times: plain `POST /v1/chat/completions`, SSE streaming, and a whole
   realtime session (open → turn → close). Only the request style varies. The final table lines the
   three styles up side by side — counts per bucket, p50/p95 turn latency, p50 TTFB — plus a
   `connect_ms` p50/p95 for the websocket handshake alone and the total delta-chunk count.
2. **Concurrent sessions** — `--concurrency` full open→turn→close sessions at **one** model at the
   same time, models loaded one at a time so the session count is per-model, not smeared. Turns
   queue behind each other on busy engines exactly like HTTP streaming requests (#100):
   `queue_full` / `queue_timeout` here are the *intended* signal.
3. **Sustained sessions + reconnects** — `--sessions` websocket sessions held open for
   `--duration` seconds, running turns back-to-back until the deadline; then closed cleanly and
   re-opened once each. A session that dies before the deadline is **dropped**; a failed reconnect
   is a **fault**.

Attribution mirrors the feature matrix, using the router's own error codes (§7 envelope, §8 error
events):

- **skip** — request-shape / capability signals: 4xx handshake denials (unknown/blocked model),
  engine 4xx relays (`upstream_rejection`), engines without a chat route (`endpoint_not_supported`).
  Never faults.
- **admission** — intended router load decisions, counted separately like queue mode's 503/504:
  `queue_full`, `queue_timeout`, `model_unavailable` (cold model), `server_offline`,
  `rate_limit_exceeded`.
- **fault** — what the mode exists to catch: `upstream_error`, `stream_error` (mid-stream engine
  death), transport socket drops, hung turns, failed reconnects. Any fault makes the run exit **2**;
  skips and admission signals do not.

A 401 — key rejected at connect, or revoked mid-session (the router closes with 1008) — aborts the
whole run immediately (exit 1). The summary adds `sessions_held/dropped`,
`reconnects_ok/failed`, and the skip/admission/fault code histograms. Every realtime turn lands in
`RequestLog` (`streamed=1`, `ttft_ms`, queue wait) exactly like an HTTP request, so the admin
analytics boards show realtime traffic beside HTTP traffic.

```bash
uv run python -m scripts.loadtest realtime --key-file /tmp/lr_key.txt --filter apoc \
  --turns 2 --concurrency 4 --sessions 2 --duration 20 \
  --out /tmp/opencode/realtime.txt
```

## Choosing load shape (engines are small)

The advertised model surface is usually **much larger** than the fleet can serve at once: each server
has a low `max_concurrent` (the schema default is **1**, #145, and real hosts are tuned to 1–2), and LM
Studio / oMLX **load and evict** models between requests. Two consequences matter for a meaningful run:

- A probe/soak over the **entire** advertised surface forces the engines to cold-load many models —
  you measure engine **model-load churn**, and the router holds requests in its admission queue
  (high latency, low throughput, `502 upstream_error` when an engine errors on load/evict).
- To measure **routing/queueing/keep-alive** cleanly, **pin the surface to a small resident set** with
  `--filter` so requests keep hitting already-loaded models:

```bash
# hammer one server's resident models (clean queue/keep-alive measurement)
uv run python -m scripts.loadtest stress --key-file /tmp/lr_key.txt --filter box-anon --requests 200 --concurrency 8

# gentle soak on a small family
uv run python -m scripts.loadtest soak --key-file /tmp/lr_key.txt --filter 0.8b --duration 300 --concurrency 4 --delay 0.1
```

The soak's `--delay` is a rate limiter — small delays keep a soak sustainable on capacity-limited
engines and isolate genuine connection instability from load-induced churn.

**Uniform selection + cool-off rotation on a single-model server is a thrash amplifier (#134, run
B4a).** A uniform-random soak spread 16 workers across all 9 LM Studio models of a server that
serves one model at a time: nearly every request wanted a *different* model than the one loaded, so
the queue pinned at its cap for 76% of the run, and each flat 60 s cool-off rotated models *between*
workers and servers — every rotation forcing another cold load. Result: 0.3% success at concurrency
16, with the failure ledger (correctly read) showing ~99% availability refusals and zero engine
faults. On such servers prefer `batchsoak` (sticky same-model phases — the shape these servers
want), or pin `soak --filter` to a resident family; if you soak uniformly *on purpose* (e.g. to
measure churn), expect the availability bucket to carry the run and set worker count to what the
fleet can actually serve concurrently.

**Medium churn is the maintainer's default real-engine soak shape (B5 direction, 2026-10-22).**
The two extremes have both been measured: switch every request (uniform soak — B4a's thrash) and
never switch (B5's single-model pin — clean queue/priority signal, but the engines never swap).
For realistic engine load go between them **on `batchsoak`, which owns the sticky flags**:
`--sticky-min 1 --sticky-max 100` — each worker stays on one model for a random 1–100 requests, then
switches to a *different* model (the re-pick excludes the current one, so every phase end is a real
swap). To measure **throughput** rather than churn on a `single_model_mode` machine, make the phase
**shared**: `--pool-phase` (add `--phase-seconds` and `--burst-every 0`, #363) — see "Churn or
throughput?" below. Start chat-only (`--filter <chat
family>`) before adding embeddings to the churn pool, and calibrate prompt/`--max-tokens` so the
engines actually generate — B5's hello prompt made oMLX answer in ~1.4 completion tokens, which
measures dispatch, not the engine.

## Recommended load profiles

| Goal | Recipe | What it measures |
|---|---|---|
| Fleet-health baseline | `soak --filter <family> --concurrency 4 --delay 0.5 --duration 3600` | steady-state stability: reconnects, `max_consecutive_failures`, late-run 5xx drift |
| Queue stress | `stress --concurrency 16 --requests 200` — concurrency **above** total fleet capacity (sum of `max_concurrent`) | the router's admission decisions: `503 queue_full` vs `504 queue_timeout`, `queue_events` |
| Routing & failover behaviour | `stress`, or `batchsoak --stream-pct 50`, over a warm `--filter` set | pre-first-byte rescues, per-attempt requestlog rows (#104), per-transport split (#126) |
| Bare-id resolution coverage | `stress --bare-pct 50` (or `batchsoak --bare-pct 50`) over a surface where one id exists on two servers | multi-candidate scoring, profile-by-bare-name, engine ids containing a slash — split per form (#200) |
| Balanced fleet load | `batchsoak --fair-server` (or `--per-server-concurrency N`) | every server offered the same load regardless of its id count, plus each lane's requests/latency/faults and `workers/max_concurrent` (#200). Keep the default `--lane-pin qualified`: a bare id cannot pin a server |
| Single-model **throughput** (the 10–60 req/min band) | `batchsoak --pool-phase --phase-seconds 120 --burst-every 0 --filter <server>` | one resident model per shared phase: the gate stays open and every slot has work (#363). This is the shape #333's cooldown and #312's replication rule have to be judged on — per-worker stickiness measures gate *churn* instead |
| Single-model **churn** (gate + swap behaviour) | `batchsoak --sticky-min 1 --sticky-max 100` (no `--pool-phase`), bursts on | the collision-heavy shape: N workers offer N models, so swaps, deferrals and refusals are the measurement (#333, #98) |
| Bare-id placement under equal offered load | `batchsoak --fair-server --bare-pct 50 --lane-pin bare` | where the router puts each lane's bare load — read `by_model` and the requestlog's `server_id` per lane; a two-candidate id landing almost entirely on one server is the multi-candidate scoring finding, not lane leakage (#200) |
| Feature breadth | `features` / `reasoning` / `realtime` | capability matrices and comparison tables — deliberately *not* load |

**A routing A/B needs a fresh client key per arm.** Every successful dispatch writes a pin keyed
`(conversation_id, requested)` — `pin_table.set` in `proxy/router.py`, called on the ordinary completion path
and not only for the reasoning/realtime clients #352 was written for; #868 moved that key off `key_id` onto
§6.4's resolved conversation identity — and `_order_choices` reads it
back and splices that server to the **front** of the candidate list for `pin_ttl_s` (default
**600 s**). So two arms that differ only in a *request property* and share one key are not two arms:
arm 1 pins the server it happened to land on, and arm 2 inherits it. The control arm silently repeats
the experiment arm and reports the agreement as a finding. Measured live on 2026-11-09 while taking
#64's ranking pass (#394): one profile, two members, pool order chosen so the arms had to disagree,
six sequential requests each, arms 32 s apart — both arms chose server 9 all six times, and the
requestlog rows (604422-604433) showed it was the pin, not the capability rule.
#868 does not retire this rule, and it is worth being exact about why. The pin now follows the
conversation, so two arms under one key that carry **different** conversations no longer share a record.
But a load tool that replays one fixed prompt sends one chain, `routing/conversation.py` resolves that to
one conversation, and one conversation is one pin — so the contamination above reproduces unchanged
whenever the arms' bodies match. A distinct conversation per arm is a fix; a shared prompt under one key
is not.
Fixes: **one key per arm** (`POST /admin/api/v1/keys`, key shown once), or **clear the pins between
arms** (`POST /admin/api/v1/pins/clear`, admin only — it drops routing's memory, the write queue and
the rows together, so nothing comes back at the next restart), or a router restart between arms, or
arms more than `pin_ttl_s` apart. Point at `by_model` and the requestlog's `server_id` per arm to see
whether the arms actually diverged, and at `GET /admin/api/v1/pins` **before** an arm to see whether
it is already pinned — a clean run is otherwise only provable after the fact, from the ledger, by
someone who already knew to look (#394 shipped both routes for exactly that reason).

`--lane-pin qualified|bare` (#200) is **unrelated** and is not the fix: it chooses the *id form*
inside a lane, and the qualified form pins a server only by naming it (`<server>/<model>`) — a lane
pin never writes or clears a dispatch pin.

**Match client patience to the router's queue settings.** A queued request waits for a slot
server-side up to `queue_wait_timeout_s` (**default 600 s since #409** — the router no longer enforces a
60 s patience, because the maintainer ruled that the caller owns its own timeout; the waiting depth is
`queue_global_depth` for the whole fleet — #393's SPEC-R1 ruling retired the per-server cap, so one busy
machine no longer turns callers away at its own share — and `queue_per_key_depth` for what a single client
key may hold at once (#342)). The load client's `--timeout` must stay **above** the router's wait timeout:
then an oversubscribed fleet produces the router's own
`504 queue_timeout` — a measured router decision, visible in `queue_events` — instead of the
client hanging up mid-queue, which records a client-side `status 0` transport failure and now also
ends the router's side of the request: since #322 a dispatched attempt is cancelled within one
`client_disconnect_poll_s` of its client going, so the slot returns and the ledger writes its own
`499 client_cancelled` row against the server that was working rather than leaving an orphan that
kept burning engine time to the read timeout (#321 measured exactly that on a two-slot machine; the
drain lesson of #98 is still why a stuck slot starves everyone behind it). **That "ends the router's
side" claim is true of a dispatched attempt only.** A client that abandons a request sitting in the
warm gate's wait (#103) does not stop it: on a single-model server that wait runs out
`warm_probe_timeout_s` (default 180 s) whether or not anyone is listening, and since #361 its row
reads `499 client_cancelled` with `warm_gate_ms` near that timeout — abandonment inside the gate, not
a hung engine (#361's shape is 2080ti row 585664: `warm_gate_ms` 180 052 against a client that gave up
at 120 s). Whether the wait should end early is #360, so expect such a slot to stay held for the rest
of the probe window. A client that abandons a
**queued** request looks the same as before #169: null-server `499` row. Only set `--timeout` *below*
the queue timeout when measuring client abandonment on purpose —
and then read the transport line accordingly. The same rule governs `--failfast-timeout` (#134): it must
sit **above** the router's queue timeout, so an armed fail-fast cuts genuinely wedged attempts without
miscounting a legitimate queue drain as a stall.

**The tooling's own defaults are calibrated to the old 60 s ceiling (#409), so read this before a
deep-wait run.** `--timeout` defaults to 120 s and `--failfast-timeout` to 70 s, and a router on its
shipped default now waits 600 s. Left at defaults, a run against an oversubscribed fleet hangs up first:
the report shows `status 0` transport failures where the router was making a `504 queue_timeout` decision,
which is #134's miscounting bug re-created at a larger number. So either pass
`--timeout 660 --failfast-timeout 610` (or any pair above the router's `queue_wait_timeout_s`), or set
that setting down on the box under test and match the client to it. The tooling defaults stay conservative
on purpose — a soak that holds a wedged attempt for ten minutes is a worse trap than a flag to remember.

**One fresh key per run.** Mint a throwaway key per run (`mint_key create --name <ticket>-<date>` on the
router's own machine, or `POST /admin/api/v1/keys` against a remote one — see "Authentication") so the
run's `RequestLog` rows are tagged with that key: post-run reconciliation isolates one run at a time
(see "Reconciling with the requestlog" below), and revoking it afterwards makes the run self-cleaning.

## Reconciling client numbers with the server-side requestlog

The client report and `RequestLog` are two views of one ledger. The rules that make them reconcile
(the same accounting the #104 audit used; the code's own statement is `monitor/analytics._failed`):

- **One client request = one *or more* rows.** Every dispatched attempt logs its own row: a failover
  rescue writes the failed-attempt row (`upstream_5xx`, or `transport_error`/status 0) **plus** the
  eventual 200 row — identically on the SSE transport before the first delta (#126 twins). Client
  failures matching server-side 5xx/0 rows exactly (1:1) is the signature of *no rescue firing*;
  fewer client failures than rows means rescues happened.
- **`model_requested` is the id the client SENT, not the id that answered (#200).** A `--bare-pct`
  run writes bare rows (`model_requested = qwen3.5-2b`) beside namespaced ones, and the ledger's
  `server_id` says which server actually served the bare id — so the client's `by_model` counts and
  the `id-form mix` line reconcile against the ledger without guessing, and "which server won a
  two-candidate id" is a query, not an inference.
- **Some rows have no client-side twin at all.** When a candidate must load a model before serving,
  the router runs its internal warm-up probe (#103); a failed probe logs a `warm_probe_failed` row
  (502) under the requesting key even though the client never sees that probe's status. Expect the
  row histogram to contain classes the client report cannot show. Read that 502 the other way when
  the client gave up during the gate: since #361 a caller that hung up inside the gate's wait gets a
  `499 client_cancelled` row instead, attributed to that server and carrying a `warm_gate_ms` close to
  `warm_probe_timeout_s`, and that pairing — client `ReadTimeout` / `status 0` beside a gate-length
  `499` — is abandonment, not a wedged engine (#360 is the open question of whether the wait should
  end early, so the row can arrive a minute after the client left).
- **Out-of-queue refusals log one null-server row each (#133).** Requests the router never
  dispatched — `503 queue_full`, `504 queue_timeout`, `model_unavailable` / `server_offline`
  (#32/#124), warm-guard `model_warming` (#103), load-failure `model_load_failed` (#312),
  swap-cooldown `model_swap_cooldown` (#333), sticky
  `sticky_target_unavailable` — are answered
  before any engine attempt, and each writes exactly one RequestLog row with `server_id = NULL`:
  its refusal class, the model/profile name the client asked for, and for the queue family the
  wait the refusal ended. Client `by_status` counts reconcile row-for-row with these rows; per-
  server views exclude them on purpose — a refusal is the router's admission decision, not a
  server's failure. Query them with `GET /admin/api/v1/analytics/refusals` (per model/profile) or
  `select ts, model_requested, error_class, status from requestlog where server_id is null`.
  `summary` reports them as `refusals` beside `errors`; the live queue snapshot
  (`GET /admin/api/v1/analytics/live`) shows the same pressure *while it happens*.
- **Fault buckets are the client half of that refusal ledger (#134 × #133).** The run's
  `availability` bucket should line up with the window's null-server refusal rows for the run's key:
  every refusal is exactly one client answer *and* exactly one row. Count *class histograms*
  (`analytics/refusals`) against the bucket rather than demanding one-total-equals-one: multi-stage
  refusals log more than one row per client attempt when the refusal chains (run B4a measured
  ≈2.0 refusal rows per attempt — 87,320 client attempts ↔ 177,379 refusal rows, dominated by
  `queue_full` + `model_warming` pairs). `engine` should match dispatched 5xx rows (one per failed
  attempt, more with failover); `transport` deliberately has *no* row when the client aborted before
  the router answered — a stalled client is not a server fault, and the server often still logs the
  request it finished serving after the client left.
- **Two swap counts, and they are not the same measurement.** The report's `model_switches`
  (`batchsoak`/`soak`) counts what *this client's own workers* switched to: stickiness is per worker
  unless `--pool-phase` makes it per pool/lane (#363), so with several workers a single-model engine can
  be re-loading on nearly every admission while the client still reports `model_switches: 0` —
  2026-11-05 measured 99 model transitions between served rows against a report claiming zero. With
  `--admin-token` the checkpoint counter `engine_model_changes` (#363) counts a server's `serving_model`
  changing between snapshots: the machine's side, sampled once per `--report-interval` so it is a
  **lower bound** rather than the ledger's total. #333's router-side
  `swaps_in_window`/`swap_refusals` (the `[servers]` checkpoint line, and `GET
  /admin/api/v1/analytics/live`) count swaps the router actually caused, which is the number the
  cooldown's caps are enforced against; the ledger's `model_swap_cooldown` rows are its refusals.
  Quote the router's counter when judging churn, and the client's when judging what the run offered.
- **Filter to the run's key.** `/admin/api/v1/analytics/requests?window=…&limit=…` (or the Requests
  page) lists per-request detail — key name, server, `error_class`, queue wait, pin state — so
  every client-visible failure of *this* run is explicable. Error-class semantics are api.md §7.
- **The ratio names the broken half.** With #133 in place, refusals land in the log too: once
  attempt multiplicity (failover pairs, probe rows) is folded out, client and server 5xx counts
  should match. A client 5xx-heavy count still *far above* same-window rows means refusals from
  a router older than #133, or rows the retention sweep already pruned. Rows *far above* client
  failures mean failover rescued requests that never looked like failures client-side.

## Surviving an engine outage and writing the report to disk (#94, #134)

A soak exists to *measure* a fleet, including one that dies mid-run. Three hardening layers make an
outage a **reported result** instead of a hang — and (#134) keep the measurement honest about *what
kind* of outage it was:

- **Fail-fast guard:** once `--failfast-after` (default 8) consecutive failures pile up, every
  further attempt is capped at `--failfast-timeout` seconds instead of tying a worker slot up until
  `--timeout`. Each capped attempt is recorded as `stall_guard_timeout(...)` (a transport-bucket
  failure), and the final summary counts `stall_guard_trips`. The cap must sit **above** the router's
  `queue_wait_timeout_s` (#134): the old 15 s cap aborted attempts that were
  legitimately draining a queue and tallied them as transport stalls — inflating the fault ledger and
  abandoning slots the drain had already paid for. Its 70 s default was chosen against the router's old
  60 s ceiling and no longer clears the shipped 600 s one — see "Match client patience to the router's
  queue settings" above for the pair of flags to pass on a deep-wait run.
- **Per-model cool-off, escalating:** a model failing `--cool-off-after` (default 3) requests in a row
  is skipped from the pick pool. `batchsoak` prints the event as a `[cool-off] <model> for Ns …` line
  (`batchsoak.py:401-403`); plain `soak` reports it as the `cooling_off=N` count in each checkpoint and
  totals `cool_off_events` in the final summary. The window *escalates*:
  each successive cool-off of the same model doubles it (`--cool-off` base, default 60 s, growing
  60 → 120 → 240 … up to `--cool-off-max`, default 900 s), and the model's own next success resets
  the ladder to zero. Run B2's flat 60 s windows re-probed a dead 2080ti host **5,503 times in 4 h**
  while its reload churn degraded the healthy half of the fleet; escalation backs the probe rate off
  geometrically instead, without ever stopping the measurement — when *every* model cools off, picks
  continue anyway, and `cool_off_events` counts how often cooling fired.
- **Retry-After deferral (`--retry-after-max`, default 30 s; 0 disables, #182 — batchsoak only):** several
  of the router's refusals carry a `Retry-After` telling the client when to come back — the warm gate's
  `503 model_warming` (`proxy/router.py:1699-1702`), `503 model_load_failed`, which hints the rest of the
  window a failed load is remembered for (#312), `503 queue_full`, which now hints the drain ahead of
  the caller — waiters queued × that server's recent mean served time, clamped to
  `queue_wait_timeout_s` (#362), where it used to answer 1 s,
  a rate-cap `429` (`proxy/ratelimit.py:163-171`), and a relayed engine 503 that keeps its own hint
  (`proxy/router.py:1491,1583`). A refusal hinting within the cap is treated as a *scheduled deferral*,
  not a verdict: batchsoak sleeps the hint (plus ≤1 s jitter), then re-issues the same request **once**. The
  re-issued request never starts past the issue deadline (deferrals are never issued into the quiet
  drain), only the final outcome books cool-off/stats — a deferral the client honored does not advance
  the outage ladder and `requests` counts the logical request once. Hints above the cap, transport
  errors, and `--retry-after-max 0` keep the pre-#182 book-immediately behavior. The final summary and
  each JSONL checkpoint report `retry_after_waits` (deferrals taken) and `retry_after_recovered`
  (deferrals that turned into successes), so a run's success rate reads as a floor a compliant client
  would actually experience instead of a worst case that ignores the header.
  What this changed for queue stress (#362): a saturated fleet used to hand back `Retry-After: 1` on
  every `queue_full`, so a compliant client re-issued into the back of a queue whose real drain was
  tens of seconds — 2026-11-05 measured 6 152 deferrals and 4 recoveries on that hint. The hint is now
  the drain, so most `queue_full` refusals on an oversubscribed machine sit **above** the 30 s cap and
  book as refusals instead of being waited out; `retry_after_waits` counts the short hints (a shallow
  queue, a machine that has served nothing yet). Compare `retry_after_waits` against the ledger's
  deferral rows before concluding the client was ignored.
- **SSE stall guard (`--stream-stall-timeout`, default 30 s; 0 disables):** a stream that falls
  silent *after* its first delta is a wedged engine, not a slow queue, so inter-chunk gaps are bounded
  far tighter than the request timeout; the cut lands as `stream_stall_timeout(…)` (transport bucket,
  TTFB preserved). The guard arms only after time-to-first-byte — a queue-parked stream legitimately
  waits up to the full `--timeout` for its first chunk and is never cut. soak/batchsoak arm it by
  default; other commands leave it off.

Together these guarantee the soak always reaches its `--duration` and prints the final cumulative
summary; a wedged worker (even an unexpected exception, recorded as `worker_error:<Type>`) can never
end the run early. `--filter` remains the way to *target* the healthy fleet while the outage is
recorded in the histograms. Every soak checkpoint carries the live ledger —
`fault_avail=… fault_engine=… fault_abort=…` — so an availability outage, an engine outage and a
client-abort outage are distinguishable *during* the run, not just at the end.

**Direct file output.** Redirecting stdout to a file makes Python block-buffer it — the first real
2-hour soak produced 13k requests but an empty report because the buffered checkpoints died with the
reclaimed shell. Use `--out report.txt` instead of `>` : every line is flushed to disk as it is
printed. For a genuine multi-hour run, detach it so harness cycles cannot reclaim it:

```bash
setsid nohup uv run python -m scripts.loadtest soak \
  --key-file /tmp/lr_key.txt --filter 0.8b \
  --duration 7200 --concurrency 4 --report-interval 900 \
  --out /tmp/opencode/soak_2h.txt >/dev/null 2>&1 &
tail -f /tmp/opencode/soak_2h.txt      # checkpoints land live, even mid-run
```

The same rule governs an **agent's own harness shell**: a B5 run launched through OpenCode's
background-shell tool was reclaimed mid-session when the session idled (~70 min in), taking all
four load clients down with it. The kill left kill-records in the ledger that read like fleet
trouble unless you reconcile against the known kill window — `499 client_cancelled` rows,
`server_id NULL` when the clients died while queued (#169) and attributed to the server that was
answering when they died mid-attempt (#322, which also means such a row carries a real
`latency_ms`: the seconds the machine spent on work nobody was waiting for). Launch detached, keep
the PIDs in a file, and record the launch/kill times when reporting.

**Stopping a detached run (or a router) safely.** Kill a run by pattern, `pkill -f 'scripts.loadtest'`,
never by port. `lsof -ti:8000 | xargs kill` matches every process *holding a socket* on that port —
which includes OpenCode's own server, since agent `curl`/fetch testing against the router leaves
client connections held there; that exact one-liner took down two OpenCode servers (2026-10-20).
The same discipline applies to the router listener: kill only the LISTEN socket
(`lsof -ti:8000 -sTCP:LISTEN | xargs -r kill`) or target the process by name/PID — AGENTS.md
carries the same warning for the same reason.

## Batch-affinity soak (`batchsoak`, #93 + #98)

Plain `soak` re-picks a random model **every request**. On servers in single-model mode
(servers flagged `single_model_mode` — LM Studio / oMLX batch-serving only the one loaded model,
#98) that shape is exactly wrong: a request for a new model defers behind the drain of the served
one, so randomized steady traffic spends the whole run queueing behind model churn and filling
the deferral queue. `batchsoak` drives such fleets the way they *want* to be driven and measures
the gate path instead of randomizing it away:

- **Sticky model phases** — `--concurrency` workers (default 2), each staying on **one** model for
  `--sticky-min..--sticky-max` requests (default 15..28 — enough requests to batch a served model),
  then switching. Every switch is a deliberate collision with the gate: watch the switch-side
  requests' queue wait and `queue_events` growth.
- **Shared batch phase (`--pool-phase`, #363)** — the phase becomes **shared** rather than per-worker:
  the whole pool, or with `--fair-server` each lane, serves **one model at a time** and moves to the
  next model together when the phase ends. That is the shape a `single_model_mode` engine batches — the
  model gate (#98) stays open, every slot has work, and the fleet can reach the 10–60 req/min band.
  Without the flag this mode measures gate **churn** (#333's subject), not **throughput** (#312/#321's):
  N workers offer N models at every instant, so the machine swaps on nearly every admission. The header
  and the final summary print which shape ran, and `--json-out` records it as `phase`.
- **Phase length on the clock (`--phase-seconds SECONDS`, #363)** — the phase budget is normally
  `--sticky-min..--sticky-max` requests (per worker, or per shared phase). A request budget cannot end
  when throughput is the thing being measured: the 2026-11-05 run asked for 30..60 requests per worker,
  served ~23 in 1 200 s, so **no phase ever ended** and the report printed `model_switches=0` while the
  ledger recorded 99 model transitions. A seconds phase ends on the clock at any throughput; 0 (the
  default) keeps the request-count form, so existing `--seed` runs (#250) stay comparable.
- **Warm-up sweep** (`--no-warmup` skips it) — one sequential one-token request per pool model
  *before* the timed phase. A freshly (re)booted engine **refuses connections while it cold-loads**
  (its HTTP listener stalls until the load completes); without warm-up that churn pollutes the
  soak's steady-state latency/error stats. A warm failure is reported, not fatal — cool-off retires
  models that stay dead.
- **Collision bursts** — every `--burst-every` seconds (default 300; `0` disables), `--burst-k`
  requests (default 4) land **concurrently on distinct models**: some hit the batch-affinity gate,
  some defer in the queue, some reach the queue cap. In this mode queue events during bursts are
  the **intended signal** (like `features`' queue mode) — what matters is that *steady* requests
  avoid them and that bursts drain. Under `--pool-phase` a burst is by construction a foreign grab, so
  it ends the resident phase: keep bursts for the queue-caps measurement and use `--burst-every 0`
  when the question is throughput (#363).
- **Size-weighted picks** — the size hint in the model id weights picks (`<=3B` ×3, mid ×2,
  `>=20B` ×1; `--no-weight` for uniform): heavier models serve and drain slower, so a uniform pool
  would over-serve them. The pool is every model the key advertises (chat **and** embeddings, each
  pick issued on its own route, and the run header prints the split; virtual profiles stay in —
  cool-off retires one whose servers die mid-run); `--filter` narrows
  to one server/family as usual.
- **Quiet drain** — issuing stops `--quiet` seconds (default 30) before the deadline and in-flight
  requests land on their own (`--drain-grace` bounds the wait, default 120) instead of being
  severed: a cancelled client request keeps burning engine time server-side after the client gave
  up, so a healthy batchsoak must show `drain_abandoned=0`.
- **Per-server attribution (opt-in)** — `--admin-token` (or `BUNCHA_AI_ADMIN_TOKEN`) lets the tool
  sample the **read-only** admin snapshot `GET /admin/api/v1/analytics/live` at every checkpoint
  and print a `[servers]` line with each server's `active / queued / serving / single_model` state.
  `queue_episodes` counts checkpoints where any server was queueing — direct server-side evidence
  that the deferral path was active under this load. The same samples drive `engine_model_changes`
  (#363): how often a server's `serving_model` differed from the previous checkpoint, i.e. the
  **machine's** transitions, sampled once per `--report-interval` and therefore a LOWER bound. It rides
  beside `model_switches` because that client counter can read 0 while the ledger records a swap per
  admission. A failed admin fetch prints
  `[attribution blip]` and never disturbs the load half. Without the token the run is purely
  client-side like every other mode.
- **Machine-readable output** — `--json-out stats.jsonl` appends one JSON line per checkpoint (sent/ok,
  status + per-model histograms, latency percentiles, switches/queue-episodes/cool-off/stall-guard
  counters, per-server live snapshot when sampled) for post-run analysis; `--out` stays the
  human-readable report tee. Checkpoint-line schema: `t`, `sent`, `ok`, `by_status`, `by_model`,
  `lat_ms_p50/p95/p99`, `model_switches`, `queue_episodes`, `cool_off_events`,
  `stall_guard_trips`, `engine_model_changes` (#363: the machine's `serving_model` transitions — 0
  without `--admin-token`, like `servers`), `phase` (#363: `shared`/`seconds`/`request_budget`, i.e.
  which shape ran — the field that says whether the run's numbers are churn or throughput),
  `retry_after_waits`/`retry_after_recovered` (#182), `by_fault` (#134: the fault-bucket ledger at that checkpoint — `availability`/
  `engine`/`transport`/…), `transport` (#126: the `json`/`stream` buckets, each `sent`/`ok`/
  `by_status`/`by_error`/`by_fault`/`lat_ms_p50/p95`, plus `ttfb_ms_p50/p95` on `stream`), `forms`
  (#200: the same shape split by id form — `bare`/`qualified`), `lanes` (#200: the same shape per
  fairness lane, keyed by server; absent without `--per-server-concurrency`), and `servers`
  (name → `active`/`queued`/`serving`/`single_model`, plus #333's router-side `swaps_in_window` and
  `swap_refusals` when the router reports them; empty without `--admin-token`).
- **Mixed model-id forms per request** (`--bare-pct N`, #200) — ~N% of requests address the model
  **bare** (`qwen3.5-2b`) and the rest use the advertised `<server>/<model>` / `<user>/<profile>` id,
  so both resolution paths collide inside the same sticky phases and queue dynamics. Bare ids are a
  different code path in the router: they match every authorized server hosting the id (an id on two
  servers is a multi-candidate routing decision), then a uniquely-named profile, then an engine id
  containing a slash. Embeddings **are** eligible here, which is exactly the shared-embedding case
  where two servers advertise one id. The warm-up sweep always uses the advertised id — warming means
  loading a model on the server that serves it, and a bare id may resolve elsewhere. Checkpoints carry
  an `[id-form] bare=…(ok …) namespaced=…(ok …)` sub-line, `--json-out` a `forms` split, and the final
  summary the `id-form mix` + `[bare]`/`[namespaced]` lines. Cool-off keys the advertised model, so an
  outage retires both forms together.
- **Mixed transports per request** (`--stream-pct N`, #126) — ~N% of chat requests ride SSE and the
  rest JSON inside the same sticky phases and queue dynamics, so stream and non-stream
  fault/failover behaviour collide in ONE run; embeddings are never eligible (they have no SSE form).
  Mixed checkpoints carry a `[transport] json=…(ok …) stream=…(ok …)` sub-line, every `--json-out`
  line a `transport` split (sent/ok, status+error histograms, latency, stream TTFB), and the final
  summary its `transport mix` + `[json]`/`[stream]` split lines.

### Per-server fairness lanes (`--per-server-concurrency N` / `--fair-server`, #200)

With the shared pool, offered load follows the advertised **id count**: 10 ids on one host and 2 on
another means ~5:1 offered load, so a run measures the busiest host and calls it the fleet. Fairness
mode replaces that pool with **one lane per server, `N` sticky workers each** (`--fair-server` is
`N=1`), so every server is offered the same load:

- A lane offers **only its own server's ids** — no worker can hand server A a request meant for B,
  and each lane sends the **qualified** `<server>/<model>` id (`--lane-pin qualified`, the default),
  because that is the only form that *pins* a server: a bare id is scored across every authorized
  server hosting it, so B13's "2080ti lane" served its chat targets but sent its embedding ids to
  LM Studio. A `--bare-pct` alongside fairness lanes is therefore ignored and printed as
  `[lane-pin] … ignored` rather than silently dropped.
- **`--lane-pin bare`** is the other question: mix forms inside the lanes and let the router choose
  placement. Selection still respects lanes (a worker only ever offers its lane's ids), so what you
  measure is *where the router puts a lane's bare load* — with two candidate servers that is a
  distribution, and one server winning nearly all of it is a finding, not a tooling bug.
- **Bursts are spread one target per lane** (round-robin, distinct models), so a periodic collision
  tests every lane's queue at once instead of piling onto the host with the most ids.
- **Virtual profiles are spread round-robin across lanes.** A profile is served by whichever of its
  member servers the router picks, not by one lane's server, so a lane's numbers are the load it
  *offered*, not the server that *served* — say so in a report rather than implying otherwise.
- The report adds a `fairness lanes: N server(s) x N worker(s) = … workers, ids per lane: <server>=N`
  header followed by one `[<server>] requests=… ok=… …` line per lane, checkpoints add a
  `[lanes]` line, and `--json-out` adds `lanes`. The header always states the active lane pin, so a
  report cannot present lane numbers whose placement meaning is ambiguous. With `--admin-token` the
  final summary also prints each lane's offered load as `<server>=workers/max_concurrent=ratio x`
  (`batchsoak.py:185-201`) — equal workers is what the mode guarantees, the ratio is what says which
  server is actually **saturated** rather than which one the tool loaded hardest. Without the token
  that line says `capacity unknown` per lane, because `max_concurrent` comes from the admin snapshot.
- `--concurrency` is unused in this mode; the run prints `workers=lane_count × N`. 0 (the default)
  keeps the shared pool, so existing run scripts are unchanged.

```bash
# every server offered the same load, one steady worker each, pinned to its own ids
uv run python -m scripts.loadtest batchsoak --key-file /tmp/lr_key.txt \
  --admin-token "$ADMIN_TOKEN" --fair-server --duration 900 \
  --out /tmp/opencode/fair.txt --json-out /tmp/opencode/fair.jsonl

# the same lanes, half the traffic bare, to see where the router actually puts it
uv run python -m scripts.loadtest batchsoak --key-file /tmp/lr_key.txt \
  --admin-token "$ADMIN_TOKEN" --fair-server --bare-pct 50 --lane-pin bare --duration 900 \
  --out /tmp/opencode/fair-bare.txt --json-out /tmp/opencode/fair-bare.jsonl
```

### Churn or throughput? The flag that decides what a batchsoak measures (#363)

The same flags measure two different things, and the difference is `--pool-phase`. The pair below from
2026-11-05 on `2080ti` (server id 9: **one slot** — `max_concurrent 1` — `single_model_mode`, 13
advertised models, all starting unloaded) is the worked example of why it matters: the first run was
built to reach the 10–60 req/min band and could not, the second reached it.

**Two runs of this recipe are only comparable if they are on the same side of 2026-11-06.** Server id 9
ran a 2080ti until that morning and an AMD RX 7600 after it — same host, same server row, different
silicon, and the request log dates the change precisely (last row naming `2080ti/…` at 05:35:11, first
naming `7600/…` at 07:49:19). So a `2080ti` figure and a `7600` figure are two machines, not one machine
before and after a config change, and a swap-rate number re-taken across that date is a re-measurement
rather than a confirmation (#385).

```bash
# per-worker stickiness (today's default): 5 workers → 5 models offered at every instant
uv run python -m scripts.loadtest batchsoak --key-file /tmp/lr_key.txt --admin-token "$ADMIN_TOKEN" \
  --concurrency 5 --duration 1200 --seed 5150 --sticky-min 30 --sticky-max 60 --delay 2 --jitter 2 \
  --timeout 120 --max-tokens 96 --burst-every 400 --burst-k 3 --cool-off 0 --failfast-after 100000 \
  --out /tmp/opencode/bs-steady.txt --json-out /tmp/opencode/bs-steady.jsonl
```

| What the client reported | What the ledger recorded |
| --- | --- |
| `model_switches=0` — no worker ever reached its 30-request budget (~23 completed in 1 200 s) | **99 of 111** consecutive served rows were on a **different** model |
| 98 served of 117 (83.8 %), 18 `504 queue_timeout`, 1 `ReadTimeout` | ≈**5 req/min** (peak minute 8), under the 10/min floor at every worker count tried |
| — | `warm_gate_ms` p50 **7.7 s** (on 100 of the 112 served rows) against engine `latency_ms` p50 **3.7 s**: a swap costs ~2× the generation it serves |
| — | `queue_wait_ms` p50 **36.7 s** on a machine that runs **one** request at a time |

Read together, those say the router was not slow — it was **shuffled**. Five workers sticky on five
models keep the model gate (#98) closed for foreign grabs, so every admission paid a load before it
generated: the one slot spent 11.5 s per request (7.8 s gate + 3.7 s generation), which is a
60 ÷ 11.5 ≈ **5.2 req/min** ceiling — the measured figure, and no worker count can exceed a machine
whose slot is busy swapping.

Check the fleet's real slots before quoting a ceiling like that: `GET /admin/api/v1/servers` per row,
or the `[servers]` line's `workers/max_concurrent` under `--fair-server`. This section's first draft
assumed 2080ti had two slots and read its 5 req/min as half-utilisation; the row says
`max_concurrent 1` (#145 made 1 the default), so the machine was fully busy and the only thing to fix
was what it was busy with.

The shape that removes the swap from the per-request cost is the shared phase:

```bash
# batch-shaped load: one resident model per phase, phases on the clock, collision bursts off
uv run python -m scripts.loadtest batchsoak --key-file /tmp/lr_key.txt --admin-token "$ADMIN_TOKEN" \
  --pool-phase --phase-seconds 90 --burst-every 0 --concurrency 2 --duration 600 --seed 5150 \
  --filter 2080ti --delay 0 --timeout 120 --max-tokens 96 --cool-off 0 --failfast-after 100000 \
  --out /tmp/opencode/bs-poolphase.txt --json-out /tmp/opencode/bs-poolphase.jsonl
```

Measured on 2026-11-05 (same machine, same 96-token prompt): 292 steady requests, **287 served
(98.3 %)**, 4 `504 queue_timeout`, 1 `ReadTimeout`, `drain_abandoned=0`, and the ledger's side is 307
rows = 303 served on server 9 + 4 null-server refusals. **287 served in 600 s is ≈29 req/min
sustained** — the first measured run inside the band — with `model_switches=6` matching
`engine_model_changes=6`, i.e. six swaps for the whole run instead of one per admission.

The per-phase numbers are the useful part, because the band is per-model rather than per-machine:

| Resident model for the phase | Served in ~90 s | req/min |
| --- | --- | --- |
| `qwen3.5-0.8b` | 118 | ≈78 (above the band: a 0.77 s hold on one slot cannot sit inside 60/min) |
| `qwen3.5-2b` | 78 | ≈52 |
| `google/gemma-4-e4b` | 74 | ≈49 |
| `google/gemma-4-12b` | 18 | ≈12 |
| `google/gemma-4-31b-qat` | 3 (2 timed out cold) | ≈2 |

So the same machine answers 2–78 req/min depending on which model is resident, and `--filter` decides
which part of that range a report measures. `warm_gate_ms` was non-zero on 22 rows only — the loads —
and `queue_wait_ms` p50 fell from 36.7 s to **0.76 s**; the 4 refusals are one worker's request waiting
behind the 31 B cold load past `queue_wait_timeout_s`, which is the honest answer for a model that
cannot load inside the queue timeout. Read that with #409 in mind: this run measured against the old
60 s ceiling, and the shipped default is now 600 s, so the queue no longer refuses at 60 s — but the
request is still refused, because the warm gate's own patience does not rise with the queue ceiling:
#410 ruled (2026-12-13, option B) that it still answers `model_warming` at its 120 s bound, and stays
refused while #312's load-failure memory holds, which is the refusal shape this table keeps. Keep `--burst-every 0` for the throughput question (a burst is by
construction a foreign grab, so it ends the phase) and turn bursts back on for the queue-caps question,
where the refusals are the point.

`--fair-server` composes with both: with lanes, `--pool-phase` gives **each server** one resident model
at a time, which is what a mixed fleet needs — 2080ti batch-shaped while another machine is loaded by
its own lane's phase.

Cool-off and fail-fast hardening behave exactly as in `soak` (#94, #134 — including the escalating
cool-off windows and the 70 s fail-fast cap), with one batchsoak-specific twist: a sticky worker on a
dying model is **forced off it immediately** once the model cools off (with `--pool-phase` the whole
shared phase moves off it instead, #363), so a phase can never spend its whole request budget
hammering a dead engine.

```bash
# one-hour batch-affinity soak over a live single-model-mode fleet, with server attribution
setsid nohup uv run python -m scripts.loadtest batchsoak \
  --key-file /tmp/lr_key.txt --admin-token "$ADMIN_TOKEN" \
  --duration 3600 --concurrency 2 \
  --out /tmp/opencode/batchsoak.txt --json-out /tmp/opencode/batchsoak.jsonl >/dev/null 2>&1 &
tail -f /tmp/opencode/batchsoak.txt    # checkpoints + [servers] lines land live, even mid-run
```

## Worked example: reproducing the 2026-10-20 queue stress (#92 → #104)

The queue-stress soak of 2026-10-20 shaped this tooling and opened #104: against a fleet of six
servers at `max_concurrent=1` — **6 fleet slots** — it ran **16 workers**, oversubscribing ~2.7×
so the router's queue became the thing under test. A clean reproduction end-to-end:

```bash
# 1. mint a throwaway key, captured once — it tags every requestlog row of this run
uv run python -m scripts.loadtest.mint_key create --user admin --name stress-20261020
printf '%s' '<raw_key>' > /tmp/lr_key.txt

# 2. queue stress: concurrency above fleet capacity, client patience above the router's queue timeout
uv run python -m scripts.loadtest stress --key-file /tmp/lr_key.txt \
  --requests 200 --concurrency 16 --timeout 120 --out /tmp/opencode/qs.txt

# 3. analyse from the server side: per-attempt rows with key name, server, error_class, queue wait
curl -s -H "Authorization: Bearer $ADMIN_TOKEN" \
  "$BASE/admin/api/v1/analytics/requests?window=1h&limit=200"

# 4. revoke the key when the analysis is done (self-cleaning run)
uv run python -m scripts.loadtest.mint_key revoke --id <key_id>
```

What the original run's numbers teach (from the #104 audit):

- **1083 client failures split cleanly into two buckets:** 953 × `no_json_body` — 2080ti's engine
  500s passed through verbatim, 1:1 — plus 130 × `model_unavailable` from a dead `admin/fast`
  virtual profile: *admission refusals*, which left no server-side row at all (audit-era behavior;
  on a #133 build each would carry one null-server refusal row). The attribution line is what kept
  the two signatures apart, and they demand different responses.
- **The 1:1 ratio itself was the finding:** client failures matched server-side 5xx counts exactly —
  proof the non-stream path fired *zero* rescues while box-anon, on the same key, served
  2179/2181 attempts in the same window. Today the same shape shows *row pairs* (failed-attempt
  row + rescued 200 row) wherever a rescue fires; a 1:1 match now means genuinely nowhere to fail over.
- `max_consecutive_failures=12` bounded the outage window; queue pressure stayed visible in
  `queue_events(503+504)`, not in the fault bucket.

What a healthy reproduction looks like on today's build: all 200 requests complete — the queue
absorbs 16-vs-6 at defaults (`queue_wait_ms` rises, latency p95 stretches), `5xx_upstream=0`, and
`queue_events` only fire when the wait actually exceeds `queue_wait_timeout_s` or a queue fills.
That is the router *deciding*, measured. ~90 s of deliberate pressure on a fleet: run it against
fleets you own.

## Fake engine fleet (`fake_engine`, #166)

A fake **OpenAI-compatible echo engine** so throughput and priority behavior can be measured
without real LLM backends — CI-friendly, no GPU, no upstream keys, fixed latency. It is a server
*fixture*, not a load client: it is the one thing in this directory that serves (FastAPI + uvicorn,
the same stack real engines run on).

What it implements: `POST /v1/chat/completions` and `POST /v1/completions` (completion = the prompt
text, prefixed with the model name, so responses are checkable), `GET /v1/models` (the router's
health + discovery shape), streaming **and** non-streaming with OpenAI-format `usage`, and simulated
latency via `asyncio.sleep` — independent of token counts, so queue pressure is exactly what you set.
Token counts are word counts (whitespace-split), deliberately: the fixture tests the router's
accounting and routing, not tokenizer fidelity. With `max_tokens`/`max_completion_tokens` the
completion is cut/padded to land on *exactly* `min(requested, --max-echo-tokens)` words — predictable
output sizes for benchmark runs (the #103 warmth probe's `max_tokens: 1` also answers in 1 token, so
the warm-guard interacts with the fake fleet exactly as with an opaque real engine).

```bash
python -m scripts.loadtest.fake_engine --port 8101 --models fake-fast  --latency-ms 50
python -m scripts.loadtest.fake_engine --port 8102 --models fake-fast  --latency-ms 50
python -m scripts.loadtest.fake_engine --port 8103 --models fake-slow  --latency-ms 500 --jitter-ms 100
python -m scripts.loadtest.fake_engine --port 8104 --models fake-a,fake-b --latency-ms 200 --stream-chunk-ms 25
```

Flags: `--models` (comma-separated ids to advertise), `--latency-ms`, `--jitter-ms` (extra uniform
0..N ms), `--max-echo-tokens` (output cap, default 2048), `--stream-chunk-ms` (pace SSE deltas so
streams hold slots realistically), `--no-stream` (refuse `stream: true` with a 400 — exercises the
router's engine-error path). Register each instance in direct mode (the create runs health + discovery):

```bash
curl -s -X POST -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"name":"fake1","connect_mode":"direct","engine_url":"http://127.0.0.1:8101","max_concurrent":8}' \
  http://127.0.0.1:8000/admin/api/v1/servers
```

Then drive it with the normal suite — priority interleaving via keys of different priority
(`mint_key create --name hi --priority high` / `--name lo --priority low`), throughput via
`stress`/`soak` concurrency above the summed `max_concurrent`, failover by killing an instance
mid-run (that is a dead GPU node with 50 ms of honesty). Tear down by deleting the fake servers
and revoking the keys; the fixture holds no state.

The fixture itself is covered by `tests/test_fake_engine.py` (shape + one router integration run:
discovery, echoed usage in the requestlog, streamed reassembly). The 4–6-instance throughput /
priority measurement plan from #166 runs against a router instance as part of a load session.

## Simulated engine fleet (`sim_engine`, #370)

`fake_engine` answers every model instantly and holds them all at once, so the timing that routing
actually depends on cannot be measured with it: no load cost, no switch, no eviction, no refusal.
The hardware fleet is final at 5 slots, so those properties cannot be had by asking the real boxes
harder either. `sim_engine` is a fork of the fixture that models exactly five machine behaviours and
reuses `fake_engine`'s echo, token and SSE helpers, so the difference between the two is timing and
not the wire shape.

| Property | Flags | What it reproduces |
|---|---|---|
| Residency with a switch cost | `--models llama-7b:load-ms=4000,qwen:load-ms=1500 --resident 1 --load-ms 0` | `single_model_mode`'s shape: a non-resident model pays its load time and takes the only slot, evicting the previous model (#363's ~5 req/min ceiling, #333's cooldown) |
| Prefill proportional to prompt size | `--prefill-ms-per-1k-tokens 120` | a 10 000-token prompt is slower than a 10-token one, so `prompt_tokens` in the ledger is a variable (#315's `idle_fill`, #165's prefill rate) |
| KV-cache warmth and eviction | `--cache-ttl-s 300 --cache-mb 1024 --cache-hit-ms 20` | a second request on a resident model within the TTL pays `--cache-hit-ms` instead of its prefill; going over `--cache-mb` pushes a model out and its next request pays the load time again (#344's trade, #368's counts) |
| Capacity and refusals | `--max-concurrent 2 --retry-after-cap-s 60` | the router's own 503 `queue_full` envelope with a `Retry-After` drained from the holds the engine carries (#312's backoff, #362's hint). Size a residency-enabled box by this number and not by 1: since #896 a defended pair reserves the slot its conversation is warm on, so a box with N slots serves N conversations and only a box full to `--max-concurrent` makes an arrival wait for a pair (`tests/test_design_residency_slots.py` is the request-level witness; #384's B-plan line about a residency box serialising new conversations was written before that ruling and no longer holds) |
| A load that fails | `--load-fail-rate 1.0 --models llama-7b:load-ms=1000 --resident 1` | an attempt to bring a cold model up spends its load window and answers 500, leaving the model not resident — the only shape `warmth` records as a load failure, so later arrivals are refused `model_load_failed` **without** re-asking the engine (#312's memory, #384's A4) |
| Two model families | `--models chat-7b,embed-bge` — no flag; the client routes an id containing `embed` to `POST /v1/embeddings` | a machine serving **two** families, which is the only way #154's drain-point preference can ever be entered. `proxy._model_family` labels a turn from its **request path**, so a fixture with only chat doors has one family in every fleet at every seed, and #315's `affinity` verdict is a structural zero rather than a measurement (#655, #384's A1). Embeddings pay prefill and no decode, share the residency and load-failure behaviour of the chat path, and take the same slot, so `--max-concurrent` refuses them in the same `queue_full` shape |
| A fleet in one process | `--fleet fleet.toml` | N profiles, one command, so a queue or priority scenario is a spec file |

Switch the cache knobs **off** when the measurement is about time rather than warmth. Measured on
2026-11-06: with `cache_ttl_s`/`cache_mb` left at their defaults a 12 000-token prompt is a cache hit
and answers in 43 ms, so a run meant to watch a caller abandon a dispatched turn has nothing left to
abandon. With `cache_ttl_s = 0` and `cache_mb = 0` the same prompt pays its real prefill — 1.44 s at
`--prefill-ms-per-1k-tokens 120`, and ~10 s at 83 000 tokens — which is what makes #322's dispatched
phase and #333's starvation floor measurable at all. The byte budget being zero also means no pressure
eviction, so `evictions` stays 0 and #344's trade has to come from `--cache-mb` instead.

`GET /engine/stats` on each engine is the point of the whole thing: it reports the resident model set,
`loads`, `swaps` (models pushed out to make room — #333's cooldown counts these), `evictions` (models
pushed out by KV byte pressure — #344's trade), `load_failures` (cold loads that spent their window
and came up nowhere — #312's memory), `cache_expiries`, `cache_mb_used`, `refusals`,
`in_flight`, `mean_hold_ms` and the current `retry_after_s`. Wall clock alone cannot tell a 4 s load
from a queue wait, so a measurement that has to guess which one it saw is not a measurement.

```bash
python -m scripts.loadtest.sim_engine --port 8111 --models llama-7b:load-ms=4000 --resident 1 \
    --prefill-ms-per-1k-tokens 120 --cache-ttl-s 300 --cache-mb 1024 --cache-hit-ms 20
python -m scripts.loadtest.sim_engine --port 8112 --models fake-fast --latency-ms 50 --max-concurrent 2
curl -s http://127.0.0.1:8111/engine/stats | jq '{resident, loads, swaps, evictions, mean_hold_ms}'
```

The same fleet as one spec — `[defaults]` applies to every engine, one `[[engine]]` per machine:

```toml
# fleet.toml — a swapping single-model box, a fast multi-model one, and a refusing one
[defaults]
latency_ms = 50
max_concurrent = 4

[[engine]]
name = "swap"
port = 8111
models = ["llama-7b:load-ms=4000", "qwen-3b:load-ms=1500"]
resident = 1
prefill_ms_per_1k = 120
cache_ttl_s = 300
cache_mb = 1024
cache_hit_ms = 20

[[engine]]
name = "fast"
port = 8112
models = "fake-fast"

[[engine]]
name = "tiny"
port = 8113
models = "fake-a"
max_concurrent = 1          # below the router's own cap: the engine is what refuses
retry_after_cap_s = 5
```

```bash
python -m scripts.loadtest.sim_engine --fleet fleet.toml   # three engines, one process, one command
```

Register each port in direct mode exactly as above. One rule matters more than the others: keep the
router's `max_concurrent` **below** the engine's own cap unless the run is specifically about the
engine's refusal (#312's backoff, #32's failure window). With the router's cap lower it is the
router's scheduler that refuses — which is the normal case, and the difference between a measured
router decision and a measured engine one is the whole point of #133's error classes.

One consequence of `--fleet` to know before a run leans on an engine-side number: every engine in the
spec lives in **one process and one event loop** — that is what the mode exists for, one command and
nothing to tear down. The simulated waits are `asyncio.sleep`, so waiting is free, but each request
still pays Python to echo and account, so N engines share one core's worth of that and every one's
latency stretches as offered load rises. When the run is about a router decision this is fine, and
#384's B10 ran this exact shape (4 engines one process; the router capped the run at ~60 req/s against
the 650–750 req/s each engine answers when driven directly, so the shared loop never mattered). When
the measurement is about an engine's own capacity or its drain hint, give it a process of its own —
one `sim_engine` per port — so a loop that is busy is not read as a machine that is full.

Use it for the shape, not the absolute: the fixture answers in milliseconds unless you tell it not
to, so a run's numbers describe the profile you wrote. `tests/test_sim_engine.py` asserts the shapes
(a non-resident model costs `load-ms`, a warm turn costs less than a cold prefill, an eviction makes
the next request pay again, a full engine answers `queue_full` with a hint that says when a slot may
really open), and it is in the slow set because those are timing assertions.

### Calibrating a machine from a real fleet (#411)

Authored constants are right for a *shape* question and wrong for a *tuning* one: #381's lease ceiling
and #355's chain hand-over both end at "the number that decides the answer is the one we made up".
`scripts.loadtest.calibration` reads those numbers out of a running router's own ledger and writes a
sidecar `sim_engine` can load — a reader, not an instrument; nothing runs in the router and nothing is
stored that was not already a row.

```bash
python -m scripts.loadtest.calibration \
    --base-url https://router.example --token-file secure_content/your-admin-token \
    --window 7d --out calibration.json
```

`--window` names a lookback, so it can only ever read the period that ends *now*: two runs a week apart
are one sample taken twice. `--from` / `--to` (#929) name the period itself — `2026-12-14`,
`2026-12-14T09:46`, or a full ISO instant, with no offset read as UTC, the clock the ledger is written on,
and both ends matching what the admin Requests page accepts. `--to` alone ends the period there and keeps
`--window`'s length (so `--to 2026-12-14 --window 7d` is "the week before that"); `--from` alone runs to
now; an end that is not after its start is refused rather than quietly reversed. The printed header names
the period that was read, not the duration that was asked for:

```bash
python -m scripts.loadtest.calibration \
    --base-url https://router.example --token-file secure_content/your-admin-token \
    --from 2026-12-07 --to 2026-12-14 --out calibration-prev.json
```

Here is that header from a read of the live fleet on 2026-12-21 (`--from 2026-12-19 --to 2026-12-21T12:00`,
`--window` left at its `7d` default). It says **60h**, because 60 hours is what was read, and the unit is
the largest one that divides the period exactly — 51 hours says `51h`, never `2.1d`. The first version of
this printed `--window`'s value and the guard that was supposed to catch it only checked the two stamps:

```text
#411 calibration: 35103 rows over 60h (2026-12-19T00:00Z .. 2026-12-21T12:00Z) from https://router.example -> /tmp/opencode/929-amend-header.json
```

That flag is what a second, non-overlapping window needs, and it is worth having: #910 read one 7-day
window and found #899's relay signature (*box-anon*, 6 855 091 ms/1k prefill) absent from it, then read
the fortnight before that window and found the signature back, to the row, on 13 rows. A fleet-level
claim resting on a single sliding window is a claim about who happened to send traffic that week.

Three quantities, each read the way the router's own analytics means it:

| Quantity | From | Why |
|---|---|---|
| **Swap / load** | `warm_gate_ms` on served rows where it is **non-zero** | #211: null is "no gate ran", 0 is "already resident". A median over both would report a free swap on a box that has never loaded anything — so it matches `median_warm_gate_ms` (#334). Both `p50` and `p90` are written. |
| **Generation** | `decode_ms` over `completion_tokens` | `decode_ms` is the first-token→last-token window and nothing else. #216's floor (8 tokens) applies, so a one-token probe reply is not mistaken for throughput. |
| **Prefill** | `prefill_ms` over **uncached** tokens — on gate-verified machines only, or over the whole prompt where the engine reports no cached count (#928) | The cost being priced is rebuilding what a discarded cache held, so a warm row's 100 processed tokens do not divide by its 1 000-token prompt. And the row is only a prefill where that machine's ledger can record a model load separately (#928 D). |

Point one engine (or one fleet spec) at what it wrote:

```toml
[[engine]]
name = "box-anon"          # matches the ledger's server_name
port = 8111
models = "qwen3.8-flash-next-iq3_xxs"   # matches model_resolved
calibration = "calibration.json"
calibration_percentile = "p90"   # what a lease has to survive; p50 is the box's median
```

Single-engine mode takes the same three as flags (`--calibration`, `--calibration-machine`,
`--calibration-percentile`). Matching is by name, so a calibrated fleet names the real ids; the
startup header then says where each engine's numbers came from, what kind of machine they came from
(#899), and whether that machine's ledger can show a model load at all (#930), line by line — the two
engines below are two of the live fleet's own machines, as the fleet was read 2026-12-21:

```text
  box-anon: calibrated from box-anon via p50 (engine kind lmstudio, warm gate on by operator), cost tier measured
    google/gemma-4-e4b: load 9.0 ms from box-anon p50 (n=231)
  box-anon: calibrated from box-anon via p50 (engine kind strata, warm gate off), cost tier measured
    qwen3.8-flash-next-unsloth-ud-iq4_xs: UNMEASURED load on box-anon — keeping authored 4000 ms
    warm gate off on box-anon: no load window can exist in its rows, so an UNMEASURED load here is
    not its loads being cheap, and a model load has no column of its own — it sits inside `ttft_ms`, so
    #928 D refuses its prefill rows rather than pricing a load as a prefill rate
```

**A quantity the window never measured stays at its authored constant and is named.** That is the
normal state on a real fleet, not an error. The read #411 was built against — 30 071 rows, 24
`(machine, model)` pairs — found a measured load window on **5** pairs, all on one box, while the
busiest box (8 864 turns) has measured generation at 14.8 ms/token and prefill at 3 017 ms/1k and *no*
load window at all: its ledger holds no non-zero `warm_gate_ms`, because that column only fills where
a warm gate runs, which is a single-model-mode thing. The reader prints an `UNMEASURED` count for
exactly that reason, and `sim_engine` names the constant it kept, so a run's report shows which half
of its behaviour is the fleet's measurement and which half is still ours. Later reads of the same fleet
are larger because the fleet grew and the window slides: the 2026-12-16 read below has 45 pairs and 16
measured load windows, across 4 boxes rather than 1.

#### Whose numbers these are: the engine kind travels with them (#899)

Those three quantities are the costs of **a machine that brings weights into memory**. The ledger also
has rows for machines that are not one, and a 7-day read taken 2026-12-16 (135 027 rows, 45
`(machine, model)` pairs) showed what reading them as a box's costs produces:

| Machine | Kind | What the columns say |
|---|---|---|
| `box-anon` | `openai` | weight `qwen3.5-4b`: prefill **6 855 091 ms/1k**, decode **3 183 ms/token**; weight `google/gemma-3-4b`: prefill **3 598 667 ms/1k**, decode **0.9 ms/token** |
| `box-anon` | `openai` | prefill **33 533** and **67 913 ms/1k**, decode **0.2 ms/token** |

Neither row is wrong. `prefill_ms` really was that request's time-to-first-token and `decode_ms` really
was its generation window; the router is fronting an OpenAI-shaped endpoint, so the time belongs to whatever
answers it and the "uncached tokens" are a number in a JSON body. Dividing one by the other is not a prefill
rate — it is not even a smaller one. The two figures disagreeing by four orders of magnitude in opposite
directions is the signature.

So the sidecar records, per machine, the `engine_type` the router itself stored **and** whether that
machine's warm gate can run at all (#930) — schema **3** — and both sides say it out loud:

* the reader's summary names the relay machines by kind, names the count of machines with **no** kind
  recorded (never fingerprinted, or not visible to this token), and prints each machine's measured load
  windows beside each other, low and high with their pair and sample count:

  ```text
    3 machine(s) never load weights: box-anon (openai), box-anon (openai),
    box-anon (openai)
      Their rows are a turn's timings, not a load window or a prefill rate.
      sim_engine names the kind too and calibrates from them anyway: #900 ruled warn, not refuse (29355).
    measured load windows per machine, both extremes named (compare a pair with its own box):
        box-anon: loads 229 ms (Qwen4-35B-A3B-oQ8e-mtp, n=56) .. 26005 ms (Qwen3.6-35B-A3B-oQ6-mtp, n=1) over 4 pair(s)
        box-anon: loads 1456 ms (qwen4-35b-a3b-ud-iq4_xs, n=41) .. 6428 ms (qwen3.5-4b, n=3) over 3 pair(s)
        box-anon: loads 8622 ms (unsloth/qwen3.5-4b, n=4) .. 17583 ms (google/gemma-4-e4b-qat, n=1) over 4 pair(s)
        box-anon: loads 9.0 ms (google/gemma-4-e4b, n=75) .. 34447 ms (qwen/qwen3.5-9b, n=1) over 5 pair(s)
  ```
* `sim_engine` adds a note when the machine it is calibrating from is a relay — *"engine kind openai on
  box-anon: that is not a box the router watches loading weights, a load window or a prefill rate read from
  its rows prices a cost this machine never pays"* — and prints the kind in its start-up line and in
  `GET /engine/stats` beside the cost tier. A machine with no kind recorded is called unknown, not assumed
  a box. It says the warm-gate state in the same three places (#930), with its own note when the gate is
  off or unknown.

**The kind caught a relay no figure could.** Re-reading that window through this code named a third machine,
`box-anon`: fingerprinted `openai`, and every quantity `UNMEASURED` — 8 turns of a model
named `kokoro` and 8 of one named `parakeet-tdt-0.6b-v3`, none with a non-zero `warm_gate_ms` and none with
both a decode window and a token count. No outlier rule of any kind could have seen it, because it has no
figures to be wrong. That is also why `sim_engine`'s note says *"not a box the router watches loading
weights"* rather than *"someone else's API"*: the fingerprint records the door, never what is behind it, and a
machine serving audio models under an OpenAI-shaped door is not a box either way.

#### Which machines can have a load figure at all (#930)

The kind is not the only fact these figures rest on. `warm_gate_ms` — the load window itself — is stamped
only inside `if ch.server.single_model_mode …` (`proxy/router.py:4963`), and when the gate measures a load
it restarts the attempt clock, so the load leaves `ttft_ms` as well. Neither fact is visible in a sidecar
that names only the kind, and both live on the Server record, which the ledger never writes — so the read
asks the servers endpoint for them too.

What three consecutive 7-day reads of the live fleet showed (#910):

| Window | Rows | What the load column says |
|---|---|---|
| 2026-11-30 .. 12-07 | 55 556 | of the **12** machines with served traffic, **2** have any non-zero `warm_gate_ms` at all: `box-anon` on 3 of its 6 weights, `box-anon` on 10 of 10 |
| 2026-12-07 .. 12-14 | 132 622 | `box-anon`'s `google/gemma-4-E2B-it-MLX-8bit` loads are stamped: p50 **10 598 ms** (n=12). Its prefill reads **179.5 ms/1k** (n=20) |
| 2026-12-14 .. 12-21 | 84 098 / 87 046 | same box, same weight, load column **empty**, and prefill reads **66 921.6 ms/1k** (n=22) on one read of the week and **21 666.7 ms/1k** (n=26) on another |

The last two rows are the argument. The week the gate ran, the load has a column and the prefill figure is
179.5 ms/1k. The week it did not, the load has no column and the prefill figure is two orders of magnitude
larger — and it is not even stable between two reads of windows that overlap by six days (66 922 against
21 667), which is what you expect of a number that is whatever that first token waited for, in units of a
prefill rate. Where the gate does not run, a model load has no column of its own, so it arrives inside
`ttft_ms`, and `prefill_ms / uncached_tokens` divides it by tokens: a load wearing a prefill unit.

#928 has ruled on what the reader does with that (comment 29339, "A now, C next" — the ticket's D + E),
so the paragraph above is no longer only the field that says when the question arises:

* **D — provenance.** A prefill sample is accepted only from a machine whose own record says
  `single_model_mode` is on, because that is the only shape under which `warm_gate_ms` is stamped at all.
  An unknown flag is not "on" (#66): a narrower admin token must not silently price loads as prefills.
  The numerator is the row's own first-token wait, **never reduced by `warm_gate_ms`** (#928's amendment,
  comment 30515): #211 stamps the gate and then restarts the attempt clock (`proxy/router.py:5046`), so a
  row whose load column is non-zero never contained that load in its wait — subtracting priced a 1 000 ms
  prefill behind a 500 ms load as 500. Refused rows are counted on the pair, so `prefill=UNMEASURED` can
  say "this ledger cannot see loads" instead of "the window was short", and `sim_engine` says the same in
  its notes.
* **E — a missing cache count means zero cached.** A machine that reports no cached count at all (#437's
  LM Studio shape) has no `uncached_tokens` on any row; #931 called that unsamplable. It is now divided by
  `prompt_tokens`, the same rule `monitor/analytics._uncached_prompt` already applies to every rate the
  router shows (#486), and the pair says how many of its rows used that denominator. It is an estimate with
  a fixed error direction: an engine that hit its prefix cache and said nothing has that work charged to it,
  so the rate reads slow.

Measured effect on the live fleet, from the ruling: `box-anon`'s 14 load rows stop being priced as prefill —
`sim_engine` prints `UNMEASURED` for them instead of dividing a 4 000-token prompt by a 4½-minute wait — and
`box-anon`'s 897 clean rows are recovered at 38–124 ms/1k. What this does **not** do is the ticket's option
F: giving gate-less machines a load window of their own from the router's own knowledge of a model flip.
That is the instrument fix, it is routing-side, and #928 names it as the follow-up.

The flag is a setting, not a property of a machine. `box-anon` has **69** stamped load rows in the first
window and its `single_model_mode` was **off** in the read that produced the figures above (2026-12-21), so
"this box never shows a load" would have been true in one week and false in the next. It is not always
anybody's decision either: `box-anon` had the flag on by its operator, `box-anon` and `box-anon` had
it on by **inference** (#255 — and inference never turns it off, so an on-by-inference flag is an earlier
verdict nobody has re-checked), and 16 of the 19 server records carried it off.

So the sidecar carries `single_model_mode` with `single_model_inferred`, and both readers distinguish **on
by operator**, **on by inference**, **off**, and **unknown** (the server was not in this token's answer) —
four states, never collapsed, because #66 is exactly the difference between "it does not" and "I did not
look". The reader prints the states after the figures. Here is the tail of that same 2026-12-21 read, which
is what a run now ends on:

```text
  3 machine(s) never load weights: box-anon (openai), box-anon (openai),
  box-anon (openai)
  12 machine(s) have no warm gate, so no load figure can exist on them and their prefill figure may be a
  load wearing a prefill unit: box-anon, box-anon, box-anon, box-anon, box-anon,
  box-anon, box-anon, box-anon, box-anon,
  box-anon, box-anon, box-anon
    Absence, not cheapness (#411): their empty load column is not evidence they never swap. #928 is the
    ruling on what makes a row a prefill sample.
  2 machine(s) have their gate on by inference, not by anybody's word — inference never turns it off, so
  this is an earlier verdict standing (#255): box-anon, box-anon
  24 pair(s) report swap=UNMEASURED: 24 of them are on machines with no warm gate at all, so none can
  (#930); sim_engine will name its authored constant instead.
```

That quote is what the schema-3 reader printed on 2026-12-21. Since #928 the gate line says what happens to
those rows rather than what a ruling will decide about them — "their prefill rows are refused rather than
read" — each refused pair carries its count, and a third line names the machines #928 E did sample: those
that report prompt tokens and no cached count, whose rate is over the whole prompt and is therefore a
ceiling on the box rather than a measured prefill speed.

That last line is the point of the whole field: before #930 it read "the window held no non-zero
`warm_gate_ms` row for them", which told a reader to read a longer window. Every one of those 24 pairs was
on a machine whose ledger cannot show a load at any window length. `sim_engine` says the same thing in its
start-up line and in `GET /engine/stats`. Naming is the ruling: #900 chose warn, not refuse (option A,
comment 29355), so nothing here blocks a machine on any of it.

### The other empty column: a prefill clock with nothing to divide it by (#931)

The gate is not the only instrument a figure can rest on and the reader now says so. The prefill **rate** is
a duration over tokens, and `monitor/analytics._derived` computes `prefill_ms = ttft_ms if
prefill_clock else None` — a duration that needs no token columns at all. So a machine can write an honest
time-to-first-token and never write what it is a time-to-first-token *for*, and every pair on it prints
`prefill=UNMEASURED` for a reason no length of window fixes.

Here is the tail of a read made the same way as the one above, on the same day, over
`--from 2026-12-19 --to 2026-12-21T12:00` (35 103 rows):

```text
  box-anon/google/gemma-4-e4b n=5142 swap=9.0ms (n=63) decode=69ms (n=5040) prefill=UNMEASURED
  ...
  17 pair(s) report swap=UNMEASURED: 17 of them are on machines with no warm gate at all, so none can
  (#930); sim_engine will name its authored constant instead.
  1 machine(s) never write uncached_tokens, so no prefill rate can be sampled on them even where the
  prefill clock is right: box-anon
    Their `prefill_ms` is a real duration with nothing to divide it by (#216's denominator). Read a
    machine that reports prompt tokens, or benchmark it (#413).
```

`box-anon` is the case that makes the line worth having, and it is the machine #910's three-window read
already flagged: 5 142 rows this window, its warm gate **on** by its operator, load measured on 63 of them
(one of only two machines in this read with any load figure, the other being `box-anon`), decode
measured on 5 040 rows, and `cached_tokens` / `uncached_tokens` NULL on every served row it has ever
written. It is the place a reader would least expect a permanently unwritable column, and its prefill figure
is unreachable for a reason unrelated to the gate.

#928 E moved this machine off the line above. Reporting no *cached* count is no longer "cannot be sampled":
it means zero cached for the purposes of the rate, exactly as `monitor/analytics._uncached_prompt` already
treats it (#486), so `box-anon`'s rows are divided by `prompt_tokens` and recovered at 38–124 ms/1k (the
ruling's own read, comment 29339). What is left on the line above is the machine that reports no token count
of **either** kind — a duration with nothing to divide it by at all — and the estimate machines are named
separately, with the direction of their error, because the two remedies differ: "read somewhere else"
against "this rate is a ceiling on the box, not its prefill speed".

Three exclusions keep the sentence honest, each with a test:

* a machine with **no** `prefill_ms` row is not listed — that is the sampling case, and the remedy there
  really is a longer window;
* `uncached_tokens = 0` is not a missing column. It is a full cache: the engine processed nothing, and
  dividing by zero is undefined *for a reason* (#66: `0` is an answer, `NULL` is the absence of one). E does
  not promote such a row to the prompt denominator either — that row measured a cache lookup, not a prefill;
* a machine with one row carrying `prompt_tokens` is not listed, since E makes that a denominator too;
* refusals and router-side estimate rows are dropped before the census, exactly as they are from every
  quantity, so an hour of `503`s cannot make a healthy machine look like it is not reporting.

Unlike the gate this is **not** a sidecar field and there is no schema bump: it is a property of the rows in
this read rather than of a server record, so `sim_engine` never sees it and nothing about a simulation
changes. Naming again, not verdicts.

**There is no plausibility threshold in any of this, deliberately.** The same read is the argument
against one: legitimate prefill on real weight-loading engines spans **42 ms/1k** to **17 642 ms/1k** — a
420-fold spread on one MLX box — and generation spans 7.3 to 334 ms/token, so any band wide enough to
admit what is real excludes nothing worth excluding. A load *ratio* fires for the same reason: a small
weight beside a large one legitimately differs by an order of magnitude on one machine. What did catch the
one figure worth catching — `box-anon/google/gemma-4-e4b`, a **9 ms** load p50 on 75 samples, on a machine
whose other measured loads are 5 948, 7 928, 10 922 and 34 447 ms — was that machine's own distribution
beside it. So the reader prints the comparison and leaves the judgement with the person about to price a
lease off the column, which is what #381's ceiling is.

**Schema bumps are not optional fields.** Schema 2 added the kind; schema 3 added the warm gate (#930);
schema 4 records which rows were allowed to be a prefill sample and over what denominator (#928); schema 5
makes the prefill numerator the row's own first-token wait, never less `warm_gate_ms` (#928's amendment —
#211 restarts the attempt clock, so the load was never inside that wait and subtracting under-reported it).
A sidecar without any of them does not merely lack a column: it answers "whose costs are these?", "can this
machine's ledger show a load at all?" and "is this `ms/1k` a prefill or a load wearing a prefill unit?" with
silence, and those are the questions that decide whether the numbers mean anything. Re-reading a window takes
a few minutes and asks nothing of the fleet beyond two admin `GET`s, so `load()` refuses an older file and
says how to refresh it.

**What #900 decided** (option A, comment 29355, 2026-12-23): *"I think A, since it should be able to
mirror 'real' engine behaviour, but yeah if something seems odd, it should flag it."* A calibration is
allowed from any machine, including the kinds that never load weights, and nothing on that list refuses —
`kokoro`, `parakeet` (#523) and an unknown kind go no further than being named, and so do relays. The
flagging is the whole response and the operator decides what to do with it. What ships is the sentence, in
the file, in the notes, in the header and in `/engine/stats`.

### Three cost tiers: measured, plausible, impossible (#898)

Calibration gives the simulator one fleet: the measured one. The maintainer's 2026-12-11 feedback asked
for three — *"3 types of simulated fleets. Real figures. Fake figures. Impossibly fast figures."* — and
percentiles are not the missing axis. Calibration deliberately writes real seconds over the authored
zeros, so two questions cannot be asked of a calibrated box at all: **is this decision a rule, or a
coincidence of the silicon we happen to own?** and **what does this rule say when the cost it prices
disappears?**

One key, applied per engine *after* calibration:

```toml
[[engine]]
name = "box-anon"
port = 8111
models = "qwen3.8-flash-next-iq3_xxs"
calibration = "calibration.json"
calibration_percentile = "p90"
cost_tier = "plausible"           # measured (the default) | plausible | impossible
```

Single-engine mode takes `--cost-tier`. On a `--fleet` run the flag is only what an engine left unsaid,
so one spec can hold a measured box and a hypothetical one in the same process — and it is that contrast,
rather than either engine alone, the answer comes out of.

| Tier | Load / swap | Prefill | Generation, warm turn, chunk pacing | What it asks |
|---|---|---|---|---|
| `measured` | as calibrated | as calibrated | as calibrated | the fleet as it is. The default, so no existing spec changes meaning |
| `plausible` | ×4, with a 4 s floor | ×4 | ×4 | "would this still hold on somebody else's hardware?" |
| `impossible` | 0 | 0 | 0 | "what survives when the cost this rule prices is gone?" |

`plausible` moves all three together on purpose: #381's ceiling and #355's hand-over both weigh a swap
*against* the prefill and generation a turn pays, so scaling one of them alone would produce a different
box with the same ranking by construction. The factor and the floor are not measurements — nothing here
measures a hypothetical machine — and they live in one place (`PLAUSIBLE_FACTOR`,
`PLAUSIBLE_LOAD_FLOOR_MS`) for whoever wants different ones. `decode_ms_per_token` is milliseconds per
token, so ×4 means four times **slower**.

What does not move: `max_concurrent`, `resident`, the cache TTL and byte budget, `--load-fail-rate`. The
first two are things the router is *told* about rather than costs the engine pays, and a tier that
resized them would be answering a cost question on a machine the fleet spec never named.

Two rules keep these tiers evidence rather than dials:

* **A cost the engine does not model stays unmodelled.** A 0 means "this engine pays nothing here", and a
  tier hands it nothing of its own — otherwise `impossible` makes "nobody has ever watched this box load"
  and "this box loads instantly" the same number, which is the confusion #66 and #411 exist to prevent.
* **The tier is printed, never implied.** The start-up header names it beside the provenance and the kind
  of machine the figures came from (#899) —
  `box-anon: calibrated from box-anon via p50 (engine kind lmstudio, warm gate on by operator), cost tier
  plausible` — and `GET /engine/stats` reports `cost_tier`, `calibration_source`,
  `calibration_engine_type` and `calibration_gate`, so a run says which fleet it simulated and what that
  machine's ledger could and could not show, instead of leaving a reader to remember the command line.

**`impossible` is not the same as `--load-ms 0 --latency-ms 0`.** Calibration writes 23 532 ms over the
first and 14.8 ms/token over the second, so the flag pair cannot reach the boundary once a machine is
calibrated — which is why the tier runs afterwards. That ordering is what makes "assume a swap costs
nothing" expressible about a box we have actually measured, and the header keeps naming the real machine
the hypothetical one was moved from.

**What the boundary is for.** #466's hold price, #355's hand-over yield, #381's lease ceiling and
SPEC-M1's lease are all arguments about what a change of mind costs. Run them at `impossible` and each
answers the same question in the open: a rule that still holds when a hand-over is free is a rule about
ordering, and one that dissolves there was never about the pair — it was about the cost. #490 measured a
box fifteen times slower ranking first, which is the standing proof that the second question is not
hypothetical.

## Security probe (`secprobe`, #195)

Everything else in this tool puts load on inference. `secprobe` proves a different thing on the same
base URL: **no HTTP path serves a config file** — the `.env` the router reads at startup, its `.git`
directory, the SQLite database, `config.yaml`, a project manifest, a PEM key. Scrapers hunt exactly those
paths, and the guarantee can break in the *deployment* while the app is still correct: a reverse proxy in
front with an alias for the working directory, or a static handler added in front of the router.

```bash
uv run python -m scripts.loadtest secprobe --base-url https://router.example
uv run python -m scripts.loadtest secprobe --base-url http://127.0.0.1:8000 \
    --out secprobe.txt --json-out secprobe.jsonl          # written evidence for the run's record
uv run python -m scripts.loadtest secprobe --base-url https://staging.example \
    --path '/server-status' --path '/phpmyadmin/index.php' # your front end's own paths, added
```

The run prints its sections in order — scraper battery, local-file shapes, `/static` traversal, pages and
controls, HEAD parity, transport hardening, who answered — and every row is a verdict rather than just a
status code:

| Verdict | Means |
|---|---|
| `ok` | refused the way the router refuses (404, a login redirect, a key refusal), or an expected surface answering 200 |
| `app-page` | the app's own HTML page — legitimate on `/` and on `/static/%2e%2e/`, which normalises back to `/` |
| `config-leak` | a body carrying a file's shape: `SQLite format 3`, `-----BEGIN`, a git config, AWS credentials, `BUNCHA_AI_…=`, `[tool.pytest]` |
| `disclosure` | a traceback frame or an absolute filesystem path in any response, whatever its status says — an error page that echoes a path is its own leak |
| `unexpected-200` | something answered where the router serves nothing: a body your proxy served, **or a 200 with no body at all** — the blank success a scanner books as a hit, and the shape #445 measured on a live instance |
| `control-missing` | `/healthz`, `/static/style.css`, `/openapi.json`, … did not answer as itself |
| `header-missing` | the response reads correctly but carries none of the browser-facing hardening headers #281 ships, or one with a weakened value — the half only a live run can see, because a proxy answering a path itself decides its own headers. `Content-Security-Policy` is the exception: it is checked for **presence**, not value (see below) |
| `server-error` / `unexpected-status` / `unreachable` | the router refused with a 5xx, or the request never landed |

**One header is read outside that table** (#444): `Strict-Transport-Security`. It is not in
`buncha_ai/security_headers.py`, because the router does not send it and a plain-HTTP deployment has nothing
to send it over — it belongs to nginx, Caddy, or Coolify's Traefik in front. The battery checked the headers
the app owns and said nothing about this one, which is how a live deployment went months without it, so the
run now prints its own section and verdict:

| Transport verdict | Means |
|---|---|
| `present` | over HTTPS, with the value quoted; a missing `max-age` is called out, because that pins nothing after the browser closes |
| `absent` | over HTTPS, no front proxy sending it: a typed `http://`, a stale bookmark, or a first visit stays in the clear, cookie included. `docs/self-host-https.md` §7 carries the Caddy form (#807 removed the shipped nginx profile) |
| `cleared` | `max-age=0` is there — a deliberate opt-out that drops any pin browsers recorded, not a control |
| `inert` | seen on a plain-HTTP response, where browsers ignore it; the HTTPS visit is the one this header protects |
| `not-applicable` | a plain-HTTP run: there is nothing here to read, and that is not a gap |

It is **advisory**: it does not change the exit code, and the counts are printed with it (`n of m responses
carried the header`) plus a `transport` object in `--json-out`, so a run's artifact cannot hide the reading.
Failing a run over it would make `RESULT: PASS` mean something other than "no path served a config file".

**The battery also asks the URLs that are themselves absolute paths** (#445): `/etc/passwd`, `/etc/shadow`,
`/proc/self/environ`, `/proc/self/cmdline`, `/bin/sh`, `/dev/null`, and their null-byte and double-encoded
forms — the set a scanner uses to look for a front end that maps a URL onto a local file. It was not in the
list before, which is why the tool said nothing about a live deployment that answers most of them with `200`
and **no body**. That shape matters twice: a blank success is what a scanner and an auditor read as a hit,
and the request never reaches the router, so the request log has no row for the probe and no monitoring built
on the ledger can see it. Each answer is the `unexpected-200` verdict, with the detail saying whether a body
came back or nothing did.

**The same run prints who wrote each response** (#445): the `server:` and `via:` values it saw, tallied, in
its own section and as an `answered_by` object in `--json-out`. `via:` is what a proxy adds to a request it
forwarded, so a row carrying the front end's `server:` and no `via:` was produced in front of the router —
which is how #445's blank `200`s were localised to Caddy rather than to the app. The values are printed as
observed and never turned into a verdict: nginx forwards no `via:` at all, so absence alone would convict a
deployment doing nothing wrong.

**One path in the battery is allowed to answer 200.** `/.well-known/security.txt` is RFC 8252's
disclosure file, and the router publishes it when the operator set `security_contact` (#281). A 404 there
is correct — it means nothing is published — and a 200 is accepted only when the body is actually a
`Field: value` disclosure file, so a front end answering that path with a page of its own is still
`unexpected-200`. A HEAD's status is the whole verdict, as everywhere else in the run.

**A pass has to be earned.** The run starts by fetching `/healthz`; if that is not a 200 the run stops
and says *the pass did not run*, and a proxy that answers 404 to everything trips `control-missing` for
the same reason — a deployment nobody reached, or a front end that 404s everything, must never read as a
green security pass. Exit codes: **0** clean, **2** findings (each one also printed as a row and written
to `--json-out`), **1** the instance could not be identified.

`--json-out` appends one JSON record per run — request count, per-verdict counts, every finding, and
`result: PASS|FAIL` — which is what the routine security review (#105) and the live penetration run
(#106) attach to their record, so a security pass that was skipped is visible (#195 comment 5303).

**It sends no inference and needs no key**, which is why `AGENTS.md`'s "put load only on fleets you own"
rule exempts it: 140 GET/HEAD requests against an instance you administer generate no queue pressure and
no engine work. What it still should not do is run against somebody else's server — the battery asks for
their `.env` path, and even when refused that is a probe of their deployment.

The path battery is **one list** (`scripts/loadtest/secprobe.py`), imported by
`tests/test_env_probe_hardening.py`. That test is the app-level half — it plants a sentinel `.env` and
searches every response for it, so a regression that starts serving the working tree fails on content.
`secprobe` is the deployment half, and it recognises files by shape because a live instance has no
planted sentinel to look for.

The header set works the same way with the owner on the other side: `buncha_ai/security_headers.py`
owns the list (#281) and `secprobe` imports it, so a header the app is required to send is the same
header a live run demands — and a mismatch is a finding, because a front end that rewrites
`cache-control` or `x-frame-options` on the way through has weakened the control while leaving the
header present.

The one header a live run checks for **presence only** is `Content-Security-Policy` (#281's strict
policy). A browser enforces two CSP headers as their *intersection*, so a nginx or Caddy in front that
adds its own stricter policy has hardened the response rather than weakened it — and asking a live
deployment for the router's exact directive string would report that hardening as a finding, telling the
operator to remove a control that helps. A *replaced* policy cannot be told from an added one from the
single value a probe reads, so the exact policy is pinned against the app instead, in
`tests/test_security_headers.py`: `script-src 'self'` with no `'unsafe-inline'` on every page the router
authors, and jsdelivr plus `'unsafe-inline'` only on `/docs` and `/redoc`, the two pages it does not.
That test also asserts the route census, so a route added later cannot inherit the exemption by having a
name that merely starts with `/docs`.

## Stream-to-upstream evidence probe (`streamprobe`, #434)

Ruling 23210 made **usage surviving reassembly** the verification gate for the lever that answers a
non-streamed caller from the engine's streamed answer, and ruling 23215 said that lever is on by default
only for an engine family a probe has measured. `EngineAdapter.stream_to_upstream_default` in
`proxy/engines/base.py` is therefore `False` for every family until this mode earns one, and the sentence
it earns goes in `stream_to_upstream_evidence` naming the machine, the engine version, the router build and
the date — #329's rule that a claim about a machine says *which* machine.

```bash
python -m scripts.loadtest streamprobe --server gpu1 \
    --key-file secure_content/client-key --token-file secure_content/admin-token \
    --reps 3 --log-file secure_content/router.log --json-out secure_content/434-gpu1.jsonl
```

Three legs, one prompt, one model, and the lever is the only thing that moves:

| Leg | Lever | What the engine is asked for | What the leg establishes |
|---|---|---|---|
| A | off | one body | the answer's text and `usage` as they are today — the baseline |
| B | on | a stream the router reassembles into one body | the gate: A's text and A's counts, out of the other shape |
| C | on | a stream, and the caller reads SSE | the engine's own streamed answer, so a B that disagrees with C has lost something in reassembly |

Verdicts, and the exit code each returns:

- **`earns-on` (0)** — A and B agree on text and on token counts, C agrees with B, nothing was refused, and
  the router's log shows the reassembly happening. Prints the evidence sentence ready to paste beside
  setting that family's default to `True`.
- **`keep-off` (1)** — the measurement answered *no*: a stream refused to reassemble, the counts do not
  survive reassembly, the engine reports no usage in either shape so the ledger would price an answer at
  nothing, or the reassembled body is not the buffered answer.
- **`inconclusive` (2)** — the measurement could not be made: a leg did not answer, the engine was
  nondeterministic at the temperature sent, the server is out of rotation, the token is not the server's
  owner (only an owner may turn the lever on — #434 inherits #439's direction), or engagement could not be
  confirmed.

**Engagement is the half nobody can see from the caller's side.** By ruling, a reassembled answer is
indistinguishable from a buffered one on the wire, so an engine that ignored the stream ask and answered a
body would compare identical here. The probe therefore reads the router's own log for
`stream_answer_reassembled`, which the door writes at **DEBUG** per reassembled answer: run the router with
`BUNCHA_AI_LOG_LEVEL=debug` and pass `--log-file`. A run that cannot see that line reports engagement
unconfirmed rather than claiming a family earned something it did not.

Two things this mode does that the others do not, both deliberate:

- It **writes, and puts it back**. `stream_to_upstream` on the named server goes to off for leg A and on for
  legs B and C, then returns to whatever the row held — `NULL` included, which is the engine family's
  statement — on the way out, even when a leg raises.
- It **defers a refusal instead of booking it** (`--retry-after-max`, #182). A `queue_full` mid-run says
  nothing about answer shape, and #338 is what ignoring a `Retry-After` costs somebody's fleet.

Run it on a machine you own: `--reps` sequential requests per leg is not load, but it is real engine work.

## What each run is for

- **`probe`** — breadth: does every advertised model answer on its correct route? Failures point at a
  model whose route or capability is misconfigured.
- **`random`** — representative sampling across the surface (model-id resolution, including
  namespaced `server/model` ids).
- **`stress`** — does the router queue, balance, and fail over correctly under a burst, and does the
  client's keep-alive pool behave at the concurrency ceiling? Watch `queue_events(503+504)`;
  `--bare-pct 50` puts half the burst on the bare-id resolution path (#200).
- **`soak`** — does the connection stay stable over time? Watch `reconnects(transport)`,
  `max_consecutive_failures`, and late-run 5xx drift.
- **`batchsoak`** — the batch-affinity shape: do sticky phases keep single-model-mode engines warm,
  do the gate's defer-and-drain paths behave on phase switches and bursts, and does the fleet return
  to zero queueing during the quiet drain? Watch `model_switches`, `queue_events`, `queue_episodes`,
  `drain_abandoned`, and the `[servers]` checkpoint lines. `--fair-server` loads every server equally
  and reports each lane separately; `--bare-pct` mixes the two id forms in the same run (#200).
- **`features`** — per-capability breadth with single-feature requests (long context, images, tool
  calls, queue admission), non-stream vs stream kept comparable. Watch `skipped_4xx` (engine doesn't
  support the feature), `misses` (2xx without demonstrating it), and `queue_events` in queue mode.
- **`realtime`** — the websocket turn protocol under load: do sessions open/stream/close cleanly, do
  N concurrent sessions share a busy model politely, and do held sessions survive and reconnect?
  Watch the style-comparison table (realtime vs stream vs http latency and TTFB),
  `sessions_dropped`, and `reconnects_failed`.
- **`secprobe`** — not load: is any path on this deployment serving a config file, or leaking a path in
  an error? Watch the `findings:` block and the `RESULT:` line, and keep `--json-out` with the run.
- **`streamprobe`** — not load: has this engine family earned the stream-to-upstream lever (#434)? Watch
  the three legs' text hashes and usage pairs, the router-log counters, and the verdict line, and keep
  `--json-out` with the run — that record is the evidence a family default is later quoted from.

### Measuring an idle-time pre-warm (#334) needs the run to *stop* asking

`prewarm_enabled` (#334) loads the most-used model on a machine that is doing nothing else, so a load
client cannot observe it while it is also keeping every machine busy: the pass declines a machine with
a request in flight or anything queued, and declines a model with a waiter anywhere. The recipe is a
**quiet window**, not a quieter rate:

```bash
uv run python -m scripts.loadtest soak --filter <family> --concurrency 2 --delay 2 \
  --duration 600 --key-file /tmp/lr_key.txt
```

`--delay` is the rate limiter, and a two-second gap between two-worker requests leaves machines idle
between them — that idle instant is what the pre-warm looks for. Read the result on the router's side,
not the client's: the client's report never sees a pre-warm (it issued no such request), while the
ledger holds one `error_class="prewarm_load"` row per engine ask, visible on the Requests page and in
`GET /admin/api/v1/analytics/requests` (`router_work: true`), and excluded from every traffic
aggregate. `batchsoak --pool-phase` is the opposite shape on purpose: one model resident per shared
phase keeps the model gate open, so a pre-warm finds nothing cold to warm and writes no rows — which is
the correct answer for a machine already doing its job. Revoke the throwaway key afterwards, and leave
the switch off on a fleet you do not own: a pre-warm spends engine time for a request nobody made.

## Relationship to the admin API

This tool exercises the **proxy** surface (`/v1/...`, client-key auth). It does **not** call the
admin REST API (`/admin/api/v1/...`) — with one opt-in exception: `batchsoak --admin-token` samples
the **read-only** analytics snapshot (`GET /admin/api/v1/analytics/live`) for per-server attribution
and nothing else. Use the admin API — or the `buncha-ai-configure` skill — to register servers,
set `max_concurrent`, and mint/revoke keys; use this tool to put load on the result.
