# Router load-test tooling (`scripts/loadtest`)

A small, dependency-free load and probe client that drives the router's **OpenAI-compatible `/v1`
proxy** — the same surface a real inference client hits — and prints **semi-structured reports that
name the feature each run exercised**. It is built for two jobs from the dev-approved batch:

- **#92 — functional probe:** list every advertised model, then exercise each one (sequentially and
  in random mode), across both the chat and embeddings routes.
- **#93 — load generation:** a concurrency **stress** run (many in-flight requests to exercise
  queueing, load-balancing, failover, keep-alive) and a multi-**hour soak** that reports a running
  connection-stability summary.
- **#96 — feature coverage:** a **features** matrix (short/long context, image, tool-calling,
  parallel queue) where every request tests exactly one feature, on both transports.
- **#97 — reasoning effort:** a **reasoning** comparison that asks the SAME question at each
  reasoning-effort level per model and reports whether the knob changes output depth/length.

Only `httpx` is used (already a router dependency). Run it as a module from the repo root:

```bash
uv run python -m scripts.loadtest <subcommand> [flags]
```

## Authentication

The tool talks to the **proxy** (`/v1/...`), so it authenticates with a **client key**
(`sk-lr-…`), *not* an admin token. The key can come from any of:

```bash
--api-key  sk-lr-...           # or
--key-file ./key.txt           # keeps the key out of shell history; or
LLM_ROUTER_API_KEY=...        # environment variable
```

The base URL defaults to `http://127.0.0.1:8000` and is overridable with `--base-url` or
`LLM_ROUTER_BASE_URL`.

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
already has `RequestLog` rows cannot be hard-deleted without a foreign-key violation.

## Subcommands

| Subcommand | What it does | Load shape |
|---|---|---|
| `list`   | Enumerate advertised models and the route each is probed on | none |
| `probe`  | One request to **every** model, sequentially, chat/embeddings chosen per model | 1 concurrent |
| `random` | N iterations, each picks a uniformly random advertised model | sequential |
| `stress` | N requests capped to `--concurrency` in-flight over one shared connection pool | burst |
| `soak`   | Continuous load for `--duration` seconds with periodic stability summaries | sustained |
| `features` | Single-feature matrix: short / long / image / tools / queue, on both transports | 1-per-model or N-at-one-model |
| `reasoning` | Reasoning-effort comparison: same question × each effort, per model, both transports | 1 baseline + 1-per-effort-per-model |

`probe`, `random`, `stress`, and `soak` all use a **route-flip fallback**: the `/v1/models` *list*
carries no capability flags, so the tool guesses chat-vs-embedding from the model id (and the owning
server) and, if that route errors, retries once on the other route before marking the model failed.

## Common flags

```text
--base-url URL          proxy base URL            (default http://127.0.0.1:8000)
--api-key / --key-file  client key (sk-lr-…)
--filter SUBSTR         restrict the model surface to ids/servers containing SUBSTR
                        (e.g. --filter apoc, --filter 0.8b) — see "Choosing load shape" below
--prompt TEXT           chat prompt (default "Reply with exactly one word.")
--stream                exercise the SSE streaming path instead of non-stream JSON
--timeout SECONDS       per-request timeout      (default 120)
--out PATH              append the whole run directly to PATH, flushed per write (#94):
                        no shell redirection needed, so a reclaimed console cannot eat the report
--insecure              skip TLS verification (for https servers)
```

Stress:   `--requests N` (default 200)  `--concurrency N` (default 16)
Soak:     `--duration SECONDS` (default 3600 = 1h)  `--concurrency N` (default 8)
          `--report-interval SECONDS` (default 30)  `--delay SECONDS` (per-request rate limiter)
          `--failfast-after N` (default 8)  `--failfast-timeout SECONDS` (default 15)
          `--cool-off SECONDS` (default 60)  `--cool-off-after N` (default 3)  — see
          "Surviving an engine outage" below
Random:   `--iterations N` (default 50)  `--report-every N` (default 10)
Features: `--feature short|long|image|tools|queue` (repeatable; default: all five)
          `--context-tokens N` (default 2048)  `--parallel N` (default 8, queue mode)
Reasoning: `--question TEXT` (fixed multi-step word problem by default)
           `--efforts a,b,c` (default `low,medium,high`)  `--max-tokens N` (default 1024)
           `--knob NAME` (default `reasoning_effort` — override for engine-specific equivalents)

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
queue_events(503+504)=N                     # stress / soak only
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

For a soak, a healthy run is **5xx_upstream=0, transport=0, queue_events=0** with a stable
`max_consecutive_failures`. A drift of 502s late in a run (100% early, degrading later) is the
signature of **engine model churn**, not a router queue problem — see below.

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

The knob under test is the OpenAI-compatible **`reasoning_effort`** request field. The router
forwards client bodies to the engine **verbatim** (only `model` is rewritten), so the field reaches
the engine untouched and a rejection comes back as the engine's own 4xx — which the mode attributes
as *knob rejection*, separately from a model fault. `--knob` renames the field for engines that
spell the equivalent differently (thinking budgets etc.).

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

## Choosing load shape (engines are small)

The advertised model surface is usually **much larger** than the fleet can serve at once: each server
has a low `max_concurrent` (real hosts are tuned to 1–2, not the schema default of 8), and LM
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

## Surviving an engine outage and writing the report to disk (#94)

A soak exists to *measure* a fleet, including one that dies mid-run. Two hardening layers make an
outage a **reported result** instead of a hang:

- **Fail-fast guard:** once `--failfast-after` (default 8) consecutive failures pile up, every
  further attempt is capped at `--failfast-timeout` seconds (default 15) instead of tying a worker
  slot up until `--timeout`. Each capped attempt is recorded as `stall_guard_timeout(...)` (a
  transport-class failure), and the final summary counts `stall_guard_trips`.
- **Per-model cool-off:** a model failing `--cool-off-after` (default 3) requests in a row is skipped
  from the pick pool for `--cool-off` seconds (default 60; `0` disables), printed as a
  `[cool-off] <model>` checkpoint. When *every* model cools off, picks continue anyway — the outage
  keeps being measured, and `cool_off_events` counts how often cooling fired.

Together these guarantee the soak always reaches its `--duration` and prints the final cumulative
summary; a wedged worker (even an unexpected exception, recorded as `worker_error:<Type>`) can never
end the run early. `--filter` remains the way to *target* the healthy fleet while the outage is
recorded in the histograms.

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

## What each run is for

- **`probe`** — breadth: does every advertised model answer on its correct route? Failures point at a
  model whose route or capability is misconfigured.
- **`random`** — representative sampling across the surface (model-id resolution, including
  namespaced `server/model` ids).
- **`stress`** — does the router queue, balance, and fail over correctly under a burst, and does the
  client's keep-alive pool behave at the concurrency ceiling? Watch `queue_events(503+504)`.
- **`soak`** — does the connection stay stable over time? Watch `reconnects(transport)`,
  `max_consecutive_failures`, and late-run 5xx drift.
- **`features`** — per-capability breadth with single-feature requests (long context, images, tool
  calls, queue admission), non-stream vs stream kept comparable. Watch `skipped_4xx` (engine doesn't
  support the feature), `misses` (2xx without demonstrating it), and `queue_events` in queue mode.

## Relationship to the admin API

This tool exercises the **proxy** surface only (`/v1/...`, client-key auth). It does **not** call the
admin REST API (`/admin/api/v1/...`). Use the admin API — or the `llm-router-configure` skill — to
register servers, set `max_concurrent`, and mint/revoke keys; use this tool to put load on the result.
