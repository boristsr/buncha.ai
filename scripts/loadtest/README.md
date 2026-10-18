# Router load-test tooling (`scripts/loadtest`)

A small, dependency-free load and probe client that drives the router's **OpenAI-compatible `/v1`
proxy** — the same surface a real inference client hits — and prints **semi-structured reports that
name the feature each run exercised**. It is built for two jobs from the dev-approved batch:

- **#92 — functional probe:** list every advertised model, then exercise each one (sequentially and
  in random mode), across both the chat and embeddings routes.
- **#93 — load generation:** a concurrency **stress** run (many in-flight requests to exercise
  queueing, load-balancing, failover, keep-alive) and a multi-**hour soak** that reports a running
  connection-stability summary.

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
--insecure              skip TLS verification (for https servers)
```

Stress:   `--requests N` (default 200)  `--concurrency N` (default 16)
Soak:     `--duration SECONDS` (default 3600 = 1h)  `--concurrency N` (default 8)
          `--report-interval SECONDS` (default 30)  `--delay SECONDS` (per-request rate limiter)
Random:   `--iterations N` (default 50)  `--report-every N` (default 10)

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

## What each run is for

- **`probe`** — breadth: does every advertised model answer on its correct route? Failures point at a
  model whose route or capability is misconfigured.
- **`random`** — representative sampling across the surface (model-id resolution, including
  namespaced `server/model` ids).
- **`stress`** — does the router queue, balance, and fail over correctly under a burst, and does the
  client's keep-alive pool behave at the concurrency ceiling? Watch `queue_events(503+504)`.
- **`soak`** — does the connection stay stable over time? Watch `reconnects(transport)`,
  `max_consecutive_failures`, and late-run 5xx drift.

## Relationship to the admin API

This tool exercises the **proxy** surface only (`/v1/...`, client-key auth). It does **not** call the
admin REST API (`/admin/api/v1/...`). Use the admin API — or the `llm-router-configure` skill — to
register servers, set `max_concurrent`, and mint/revoke keys; use this tool to put load on the result.
