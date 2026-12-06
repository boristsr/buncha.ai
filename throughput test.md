# Throughput Test — #166 fake-engine fleet: 30-min oversubscribed soak (loopback-only)

Exact reproduction of the 2026-10-23 run. Every socket is on 127.0.0.1: nothing
leaves the NIC, so a router IDS can never see this traffic. Do not touch port 8000
or any production router; this rig lives entirely on 8100–8105.

> Recorded 2026-12-06: this file is kept verbatim as the record of that run, so the
> names in it — `llm_router.db`, `.venv/bin/llm-router` — are 2026-10-23's spellings,
> not this build's. Do not "fix" them: a reproduction whose commands no longer match
> the transcript is no longer a reproduction.

## 0. Machine requirements

- Python 3.14 only (`requires-python = ">=3.14,<3.15"` in the root and every package, so 3.12 and
  3.13 cannot resolve; `uv sync` handles it).
- Repo cloned + `uv sync` (creates `.venv`), per `docs/development.md`.
- Ports 8100–8105 free: `ss -ltn | grep -E ':810[0-5]'` prints nothing.
- RAM headroom ≥ 4 GiB free. Full rig peak ≈ 2–3 GiB (router ~0.5 G, 5 engines
  ~0.1 G each, 128-worker client ~0.5–1 G). Do NOT run concurrency 128 on a box
  already holding a 45–50 GiB model (e.g. a Strata serve) — use `--concurrency 64`
  instead; throughput is slot-bound anyway.

## 1. Working dir (persistent disk — NOT /tmp; /tmp is tmpfs and was wiped by a
reboot the first time, destroying all evidence)

```bash
cd ~/llm_router_next            # your clone, already uv-synced
export BASE_DIR=~/fake166
mkdir -p "$BASE_DIR"
```

## 2. Start the 5 fake engines (6 models across 5 servers)

All bind 127.0.0.1 by default (`--host` default). Latency profile: two identical
fake-fast servers (failover pair), a mid, a slow, and a two-model server.

```bash
nohup .venv/bin/python -m scripts.loadtest.fake_engine --port 8101 --models fake-fast     --latency-ms 50                          > "$BASE_DIR/engine8101.log" 2>&1 &
nohup .venv/bin/python -m scripts.loadtest.fake_engine --port 8102 --models fake-fast     --latency-ms 50                          > "$BASE_DIR/engine8102.log" 2>&1 &
nohup .venv/bin/python -m scripts.loadtest.fake_engine --port 8103 --models fake-mid      --latency-ms 200 --jitter-ms 100        > "$BASE_DIR/engine8103.log" 2>&1 &
nohup .venv/bin/python -m scripts.loadtest.fake_engine --port 8104 --models fake-slow     --latency-ms 500 --jitter-ms 100        > "$BASE_DIR/engine8104.log" 2>&1 &
nohup .venv/bin/python -m scripts.loadtest.fake_engine --port 8105 --models fake-a,fake-b --latency-ms 150 --stream-chunk-ms 25   > "$BASE_DIR/engine8105.log" 2>&1 &
```

Verified run used 50 ms for fake-fast; the probe latencies this produces measured
63–527 ms end-to-end (~12–15 ms router overhead on top of engine latency).

Sanity: `curl -s http://127.0.0.1:8101/v1/models` … each returns its advertised ids.

## 3. Start the isolated test router (fresh data dir, loopback-only bind)

```bash
LLM_ROUTER_DATA_DIR="$BASE_DIR/data" \
LLM_ROUTER_HOST=127.0.0.1 LLM_ROUTER_PORT=8100 \
LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME=admin LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD='pick-a-local-pass' \
nohup .venv/bin/llm-router > "$BASE_DIR/router.log" 2>&1 &
```

`LLM_ROUTER_HOST=127.0.0.1` means the router never even listens on the LAN.
Up check: `curl -s http://127.0.0.1:8100/login -o /dev/null -w '%{http_code}\n'` → 200.

## 4. Mint an admin bearer token (fresh-DB bootstrap; docs/admin-api.md flow)

```bash
BASE=http://127.0.0.1:8100
curl -s -c "$BASE_DIR/jar" -b "$BASE_DIR/jar" "$BASE/login" \
  | sed -n 's/.*name="csrf_token" value="\([^"]*\)".*/\1/p' > "$BASE_DIR/csrf.txt"
curl -s -c "$BASE_DIR/jar" -b "$BASE_DIR/jar" -X POST "$BASE/login" \
  --data-urlencode "username=admin" \
  --data-urlencode "password=pick-a-local-pass" \
  --data-urlencode "csrf_token=$(cat "$BASE_DIR/csrf.txt")"
curl -s -b "$BASE_DIR/jar" -X POST "$BASE/admin/api/v1/tokens" \
  -H "Content-Type: application/json" \
  -d '{"name":"soak166-admin","expires_in_days":7}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["token"])' > "$BASE_DIR/admin_token.txt"
```

The token is shown ONCE; it is in `admin_token.txt` now. Verify:
`curl -s -H "Authorization: Bearer $(cat "$BASE_DIR/admin_token.txt")" $BASE/admin/api/v1/me`.

## 5. Register the 5 servers (direct mode — the create runs health check + model discovery)

```bash
AUTH="Authorization: Bearer $(cat "$BASE_DIR/admin_token.txt")"
for i in 1 2 3 4 5; do
  curl -s -X POST -H "$AUTH" -H "Content-Type: application/json" \
    -d '{"name":"fake'"$i"'","connect_mode":"direct","engine_url":"http://127.0.0.1:810'"$i"'","max_concurrent":16}' \
    $BASE/admin/api/v1/servers
done
curl -s -H "$AUTH" $BASE/admin/api/v1/servers | python3 -m json.tool | grep -E 'id|name|routable|model_count'
```

Expect servers 1–5, `routable: true`, 6 model ids total
(`fake-fast` is advertised by two servers → the router namespaces them
`fake1/fake-fast` and `fake2/fake-fast`: a failover pair). Total slots: 5×16 = 80.

## 6. Mint one client key

```bash
curl -s -X POST -H "$AUTH" -H "Content-Type: application/json" \
  -d '{"name":"soak166","priority":"medium"}' \
  $BASE/admin/api/v1/keys | python3 -c 'import sys,json;print(json.load(sys.stdin)["key"])' > "$BASE_DIR/key.txt"
```

(If the JSON field isn't `key`, dump the raw response once — the secret field is
shown only at creation.)

## 7. Preflight probe — must be 6/6 green before the soak

```bash
.venv/bin/python -m scripts.loadtest.run probe \
  --base-url http://127.0.0.1:8100 --key-file "$BASE_DIR/key.txt" --out "$BASE_DIR/probe.log"
```

Expected: all 6 namespaced model ids 200 OK; per-model latency ≈ configured +
~12–15 ms router overhead (verified range 63–527 ms).

## 8. The 30-minute soak (deliberately oversubscribed: 128 workers vs 80 slots)

```bash
.venv/bin/python -m scripts.loadtest.run soak \
  --base-url http://127.0.0.1:8100 --key-file "$BASE_DIR/key.txt" \
  --duration 1800 --concurrency 128 --stream-pct 50 --delay 0 \
  --timeout 90 --cool-off 0 \
  --out "$BASE_DIR/soak.log"
```

- `--out` flushes every record to the file (survives lost terminals; no shell
  redirection needed).
- Stability summary every 30 s (default `--report-interval`).
- `--cool-off 0` disables client-side model skipping — every fault stays visible.

Healthy run (verified on 2026-10-23):
- success_rate 100% throughout; 0 faults / reconnects / cool-offs
- throughput ≈ 65–67 req/s (slot-bound at 80); 5,800+ requests in 1800 s
- p50 ≈ 830–934 ms (queue dwell — 48 workers always queued), p95 ≈ 2.9–3.7 s
- completions split ≈ 2/3 JSON vs 1/3 stream (streams hold slots longer)

## 9. Analyze from the router's own DB (authoritative)

```bash
sqlite3 "$BASE_DIR/data/llm_router.db" <<'SQL'
SELECT status, count(*) FROM requestlog GROUP BY status;
SELECT model_resolved, count(*) n, round(avg(latency_ms)) avg_ms,
       round(avg(queue_wait_ms)) q_ms
FROM requestlog GROUP BY model_resolved ORDER BY n DESC;
SELECT server_id, count(*) n, round(avg(latency_ms)) avg_ms, round(avg(queue_wait_ms)) q_ms
FROM requestlog GROUP BY server_id;
SELECT streamed, count(*) FROM requestlog GROUP BY streamed;
SQL
```

All 200s; `queue_wait_ms > 0` is the queue-dwell proof; `fake-fast` attempts
should split across server ids 1 and 2.

## 10. Optional side-sampling during the soak (read-only admin snapshot)

Poll `GET /admin/api/v1/analytics/live` every 30–60 s with the admin bearer and
append to a JSON-lines file. Gotcha: it returns a JSON **list**, not an object —
store the payload as-is.

## 11. Teardown

```bash
pkill -f "scripts.loadtest.fake_engine"
lsof -t -i TCP:8100 -sTCP:LISTEN | xargs -r kill    # ONLY LISTEN sockets
```

Never bare `lsof -ti:<port> | xargs kill` (it also matches client connections —
that pattern killed OpenCode servers on 2026-10-16). The fixture holds no state:
on this disposable instance teardown is just deleting `$BASE_DIR` — **after**
copying `soak.log`, `probe.log`, `router.log`, and a tar of `data/` to durable
storage as evidence for the #166 comment.

## Deviations

- Busy machine: `--concurrency 64` — same ceiling, shallower queue, lower p50.
- 60 min: `--duration 3600`. Everything else stays.
