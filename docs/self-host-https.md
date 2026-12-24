# TLS on the same box: run Caddy beside the router

This project does not issue or renew certificates. The router serves plain HTTP on `:8000` and
expects a front end to hold the certificate — Coolify's Traefik, your own nginx, or the Caddy this
page adds beside the router. If something else already terminates TLS, use
[`self-host-http.md`](self-host-http.md) and point that proxy at the router; the managed case is
[`deploy-coolify.md`](deploy-coolify.md).

**Result:** `https://router.example.com` on 443, port 80 redirecting to it, the router unexposed on
`:8000` inside the Docker network, and Caddy's certificate state in its own volumes.

The Caddy behaviour quoted here comes from Caddy's documentation. The router-side facts (body
limit, cookie flag, trusted proxy list) are this project's own.

## If you upgraded from the `tls` profile

Earlier releases shipped a `tls` compose profile (nginx plus two certbot services) and a template
under `deploy/nginx/`. Both are removed. An operator who deployed with
`docker compose --profile tls up -d` loses the front end on upgrade — ports 80 and 443 stop being
served while the router keeps answering on `:8000`.

To move off it:

1. **Let Caddy hold the certificate.** Add the Caddy service and Caddyfile below and start both.
   Caddy obtains and renews its certificate automatically, with no manual issuance or ordering step.
2. **`./certs` and `./certs-webroot` are unused by this project.** Archive or delete them once
   Caddy works. Deleting them does not revoke a certificate; revoke old keys at Let's Encrypt.
3. **Remove `BUNCHA_AI_DOMAIN` and `BUNCHA_AI_CERT_EMAIL` from `.env`.** Nothing reads them now;
   they were inputs to the removed templates. This also removes the old `#426` error
   `services.nginx.environment.BUNCHA_AI_DOMAIN` that broke no-TLS deploys.
4. **Router settings are unchanged.** `BUNCHA_AI_PUBLIC_URL`, `BUNCHA_AI_COOKIE_SECURE`, and
   `trusted_proxy_cidrs` mean the same thing, with Caddy's address instead of nginx's.

## 1. Prerequisites

| Requirement | Why |
| --- | --- |
| A (and AAAA if used) DNS record for `router.example.com` pointing here | Let's Encrypt must reach that name; a wrong record fails issuance |
| Ports **80** and **443** reachable from outside | 80 answers the HTTP-01 challenge; 443 serves traffic |
| Nothing already bound to 80/443 | Caddy fails to bind while the router still looks healthy |

Get `.env` as described in [`self-host-http.md`](self-host-http.md) §1, then set:

```dotenv
BUNCHA_AI_PUBLIC_URL=https://router.example.com
BUNCHA_AI_COOKIE_SECURE=true
```

Both are required. Without `COOKIE_SECURE=true`, the panel signs you in and immediately forgets you.
Without `PUBLIC_URL`, generated agent commands advertise `ws://` behind the TLS proxy instead of
`wss://`.

## 2. Compose file with two services

Keep the router unpublished: adding a `ports:` mapping beside TLS exposes a second plain-HTTP path
to the same app and changes the address the router sees.

```yaml
services:
  buncha:
    build:
      context: .
      dockerfile: Dockerfile.router
    image: buncha-ai:latest
    restart: unless-stopped
    env_file:
      - .env
    environment:
      BUNCHA_AI_DATA_DIR: /data
      BUNCHA_AI_PUBLIC_URL: ${BUNCHA_AI_PUBLIC_URL:-}
      BUNCHA_AI_COOKIE_SECURE: ${BUNCHA_AI_COOKIE_SECURE:-false}
    volumes:
      - ./data:/data
    networks:
      - front
    healthcheck:
      test: ["CMD", "python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4).status==200 else 1)"]
      interval: 30s
      timeout: 5s
      retries: 3
      start_period: 20s

  caddy:
    image: caddy:2-alpine
    restart: unless-stopped
    depends_on:
      buncha:
        condition: service_healthy
    ports:
      - "80:80"
      - "443:443"
    volumes:
      - ./Caddyfile:/etc/caddy/Caddyfile:ro
      - caddy-data:/data
      - caddy-config:/config
    networks:
      - front

networks:
  front:

volumes:
  caddy-data:
  caddy-config:
```

Pin the Caddy image to the patch version you deploy. `depends_on: service_healthy` means a first run
shows Caddy as `Starting` while it waits for the router.

## 3. Caddyfile

Create `./Caddyfile` next to the compose file:

```caddyfile
router.example.com {
	# HSTS belongs to the front proxy; see §7 for its cautions.
	header Strict-Transport-Security "max-age=31536000"

	reverse_proxy buncha:8000
}
```

Caddy provides:

- **Automatic certificates:** obtains, deploys, and renews Let's Encrypt certificates, and redirects
  HTTP to HTTPS. State lives in `caddy-data`.
- **Unbuffered SSE streams:** flushes immediately when the upstream response is
  `text/event-stream`, so streaming needs no configuration.
- **WebSockets on every route:** `reverse_proxy` upgrades and tunnels `/tunnel` and `/v1/realtime`.
- **No upstream timeout by default:** the caller waits on the router's `queue_wait_timeout_s`, not a
  proxy read timeout.
- **Forwarded headers:** sets or passes `Host`, `X-Forwarded-For`, `X-Forwarded-Proto`, and
  `X-Forwarded-Host`.

## 4. Start and verify

```bash
docker compose up -d
docker compose ps                       # buncha healthy, caddy running
curl -s -o /dev/null -w "%{http_code}\n" http://router.example.com/        # 301
curl -s -o /dev/null -w "%{http_code}\n" https://router.example.com/healthz  # 200
curl -s https://router.example.com/openapi.json | python3 -c "import json,sys; print(json.load(sys.stdin)['info']['version'])"
```

Sign in at `https://router.example.com/` and confirm you stay signed in; if not, check
`BUNCHA_AI_COOKIE_SECURE`. To check Caddy itself:

```bash
docker compose exec caddy caddy validate --config /etc/caddy/Caddyfile
docker compose logs caddy | tail -20
```

For the full proxy path, connect a tunnel agent from another machine
([`tunnel-agent.md`](tunnel-agent.md)): its `welcome` line proves TLS, WebSocket upgrade, and the
long-lived connection all work.

### Caller addresses in the request log

Caddy sends `X-Forwarded-For`, but the router trusts it only from peers in `trusted_proxy_cidrs`
(Settings → Security posture → **Trusted proxies**). By default every row names Caddy's address. To
name callers, give Caddy a stable address and list it, for example:

```yaml
networks:
  front:
    ipam:
      config:
        - subnet: 172.20.0.0/24
```

and on the Caddy service:

```yaml
    networks:
      front:
        ipv4_address: 172.20.0.11
```

Listing the whole subnet also works but trusts everything on that network. Adding a trusted proxy is
a **loosening** change and requires acknowledgement in config import (#279, #443). See
[`deployment.md` § The client address your front proxy hides](deployment.md).

## 5. Size limits

Caddy imposes no request-body ceiling by default, so large uploads hit the router's
`BUNCHA_AI_MAX_REQUEST_BODY_BYTES` (default **64 MiB**) and receive the router's error envelope. If
you add a Caddy `request_body` `max_size`, keep it at or above the router's value and note that a
`413` from Caddy does not carry the router's envelope.

The public sign-in and sign-up forms have a separate product cap of **512 KB per submission**
(`admin/body_guard.py`) with no file part and at most 8 fields. The limit is enforced while reading
the body, not from `Content-Length`, and a `413` from the router on `/login` is this cap, not the
proxy's.

## 6. Renewals and monitoring

- **Certificates renew automatically.** Back up `caddy-data` and `caddy-config` with `./data`;
  losing `caddy-data` costs one issuance and Let's Encrypt rate limits punish repeated losses.
- **Renewal failures are loud** in `docker compose logs caddy` (ACME errors naming the domain).
  Common causes: DNS moved, port 80 filtered, or rate limits from earlier failed attempts.
- **Two knobs close long-lived connections.** A config reload (`caddy reload` or recreating the
  container) closes open streams, and `stream_timeout` defaults to no timeout — leave it alone for
  a tunnel agent holding a WebSocket. A reload causes agents to reconnect with capped backoff.
- **Common front-end failures** are Caddy's: wrong DNS, 80/443 already bound, or a `bind` narrowed
  to one address family.

## 7. Strict-Transport-Security (#444)

Caddy redirects HTTP to HTTPS but sends no `Strict-Transport-Security` by default, and the router
never sends it — it belongs to the front proxy. Without it, a typed `http://`, stale bookmark, or
plain first request stays on HTTP. `BUNCHA_AI_COOKIE_SECURE=true` protects the cookie on HTTPS
requests but cannot stop a plain-HTTP first request.

The Caddyfile above adds `max-age=31536000`. Three cautions:

- `includeSubDomains` commits every subdomain to HTTPS for the whole `max-age`. Add it only if you
  control the whole domain and want no sibling on plain HTTP.
- `preload` asks for browser preload-list inclusion; it needs a long `max-age`, `includeSubDomains`,
  and HTTPS redirects everywhere, and removal is slow. Do not add it casually.
- `max-age=0` is the opt-out that clears an existing pin; use it while testing.

Check the header with `secprobe`:

```bash
uv run python -m scripts.loadtest secprobe --base-url https://router.example.com
#   --- transport hardening: Strict-Transport-Security (#444) ---
#     present     118 of 118 responses carried the header   scheme: https
```

The verdict is advisory and does not change the exit code.

## 8. What you do not get

- No certificate authority of your own that clients already trust. For a LAN-only deployment, Caddy's
  `tls internal` works, but every client must import Caddy's root certificate.
- No hidden `Server` header: Caddy answers `Server: Caddy`.
- No certificate plumbing in this repository; the front end and its renewal are yours.

**Next:** [`self-host-http.md`](self-host-http.md) for the plain-HTTP path,
[`deployment.md`](deployment.md) §3 for the reference, and [`tunnel-agent.md`](tunnel-agent.md) for
inference servers on other machines.
