# TLS on the same box: run Caddy beside the router

This project does not issue or renew certificates (#807, maintainer: *"the project is complex enough
without having to handle every which way people want to handle certs"*). The router serves plain HTTP on
`:8000` and expects something in front of it to hold the certificate — Coolify's Traefik, your own
nginx, or the Caddy this page puts beside it on the same box. Use this page for a VPS with no managed
proxy in front of it. If something else already does TLS, deploy the plain router
([`self-host-http.md`](self-host-http.md)) and point that at it; the managed case is
[`deploy-coolify.md`](deploy-coolify.md).

**You end up with:** `https://router.example.com` on 443, 80 redirecting to it, the router still on
`:8000` inside the Docker network and not published to the host, and Caddy's certificate state in a
volume of its own.

**Everything Caddy-specific here is quoted from Caddy's own documentation, not measured by this repo.**
The commands in §4 are how you measure yours; the router-side facts (the body bound, the cookie flag,
the proxy list) are this project's and are stated as measured.

## If you upgraded from the `tls` profile

Earlier releases shipped a `tls` compose profile — nginx plus two certbot services — and a template at
`deploy/nginx/templates/buncha-ai.conf.template`. Both are gone, and an operator who deployed with
`docker compose --profile tls up -d` loses their front end on the upgrade: the profile has no services
any more, so 80 and 443 simply stop being served while the router itself keeps answering on `:8000`,
which is what makes the failure easy to mistake for the router's.

Moving off it:

1. **Caddy holds the certificate from then on.** Put the two files below (`docker-compose.yml`'s
   `caddy` service and `Caddyfile`) in place and start both. Caddy asks Let's Encrypt for its own
   certificate on first start, so there is nothing to issue by hand and no ordering trap — the trap the
   old profile needed a whole section to work around was nginx reading `ssl_certificate` at parse time
   and exiting when the file was missing.
2. **`./certs` and `./certs-webroot` become your business.** Nothing in this project reads them again.
   Archive or delete them once Caddy answers, and note that deleting them revokes nothing: if you want
   the old key out of circulation, revoke it at Let's Encrypt.
3. **`BUNCHA_AI_DOMAIN` and `BUNCHA_AI_CERT_EMAIL` are no longer read by anything** — they were inputs
   to the nginx and certbot templates, never `Settings` fields. Take them out of `.env`. That also ends
   #426: the `error while interpolating services.nginx.environment.BUNCHA_AI_DOMAIN` that stopped a
   *no-TLS* deploy was compose interpolating a disabled profile's required variables, and the disabled
   profile was the thing being removed.
4. **Nothing router-side changes.** `BUNCHA_AI_PUBLIC_URL`, `BUNCHA_AI_COOKIE_SECURE` and
   `trusted_proxy_cidrs` mean the same thing as before, with Caddy's address where nginx's used to be.

---

## 1. Before anything else

| Requirement | Why |
| --- | --- |
| DNS: an A (and AAAA if you use it) record for `router.example.com` pointing at this host | Let's Encrypt reaches *that name*. A wrong or unpropagated record fails issuance, not the deploy |
| Ports **80** and **443** reachable from outside | 80 answers the HTTP-01 challenge, 443 is the service |
| Nothing already bound to 80/443 | Caddy fails to bind, which looks like a broken deploy while the router stays healthy |

Get `.env` as described in [`self-host-http.md`](self-host-http.md) §1 — the two secrets. Then set the
two that matter behind TLS:

```dotenv
BUNCHA_AI_PUBLIC_URL=https://router.example.com
BUNCHA_AI_COOKIE_SECURE=true
```

Neither is optional. `COOKIE_SECURE=true` is what makes the session cookie `Secure` — a browser will not
send it otherwise, and you get a panel that signs you in and immediately forgets you. `PUBLIC_URL` is
where the router gets the address it advertises, which is what makes generated agent commands say
`wss://…/tunnel` rather than `ws://…/tunnel`; unset, the router guesses from the connection it sees, and
behind its own TLS proxy it sees plain HTTP.

## 2. One compose file, two services

The `buncha` service is the one in this repo's `docker-compose.yml` with one deliberate difference: **no
`ports:`**. Publishing `:8000` beside a TLS front end leaves a second, unauthenticated-by-TLS path to the
same app, and `deployment.md` § *The client address your front proxy hides* explains why that path also
changes what the router believes about the caller's address. Keeping it unpublished is the cleaner shape.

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

Pin the image the way the rest of this repo's files do — `caddy:2-alpine` floats to the latest 2.x, and
pinning the patch you actually deploy is what keeps a surprise out of a front end you do not re-test
every week. `depends_on: service_healthy` means a first run shows `caddy` as `Starting` for a while;
that is the router's health check, not a hang.

## 3. The Caddyfile

`./Caddyfile`, next to the compose file:

```caddyfile
router.example.com {
	# #444 — HSTS belongs to the front proxy, and Caddy sends none of its own.
	# See §7 for the three cautions before you widen this value.
	header Strict-Transport-Security "max-age=31536000"

	reverse_proxy buncha:8000
}
```

That is the whole front end. What it gets you, in Caddy's documented behaviour:

* **Certificates, issued and renewed.** With a hostname in the site address and 80 reachable, Caddy
  obtains a Let's Encrypt certificate itself, redirects HTTP to HTTPS, and keeps that certificate
  renewed. State lives in the `caddy-data` volume (§6).
* **SSE streams without a buffering line.** Caddy's proxy ignores its own `flush_interval` and flushes
  immediately when the upstream response's `Content-Type` is `text/event-stream` — nothing to
  configure. This is the difference that made the old profile carry `proxy_buffering off` and
  `proxy_read_timeout 3600s` for `/v1/chat/completions` streams: nginx buffers and times out unless
  told, Caddy recognises the stream.
* **WebSockets on every route.** `reverse_proxy` performs the HTTP upgrade and then tunnels
  transparently, so `/tunnel` (the inference-server agent) and `/v1/realtime` (the client socket)
  need no extra lines. The old profile needed a `map` block and `Upgrade`/`Connection` headers
  because nginx does not tunnel by itself. One caveat, and §6 explains what it costs: a **config
  reload** forcibly closes open streams.
* **No upstream timeout of its own.** The proxy transport's `response_header_timeout`,
  `read_timeout` and `write_timeout` all default to *no timeout*, so the ceiling a queued caller really
  waits on is the router's `queue_wait_timeout_s`, not the front end's. The old profile had to raise
  `proxy_read_timeout` from nginx's 60 s to outlive a deep queue; Caddy needs nothing.
* **`Host`, `X-Forwarded-For`, `X-Forwarded-Proto`, `X-Forwarded-Host`** are set or passed through by
  default, which is what makes §4's request-log check work.

## 4. Start it, and check it from outside

```bash
docker compose up -d
docker compose ps                       # buncha healthy, caddy running
curl -s -o /dev/null -w "%{http_code}\n" http://router.example.com/                        # 301
curl -s -o /dev/null -w "%{http_code}\n" https://router.example.com/healthz                 # 200
curl -s https://router.example.com/openapi.json | python3 -c "import json,sys; print(json.load(sys.stdin)['info']['version'])"
```

Then sign in at `https://router.example.com/` — and note whether you stay signed in. If the panel asks
you to log in again after one page load, `BUNCHA_AI_COOKIE_SECURE` is not what §1 says it is.

Caddy's own view of the certificate is worth one command rather than a guess:

```bash
docker compose exec caddy caddy validate --config /etc/caddy/Caddyfile   # parses before you trust it
docker compose logs caddy | tail -20                                     # "obtaining certificate" → "certificate obtained"
```

The real test of the proxy path is not a `curl`. Register a server ([`tunnel-agent.md`](tunnel-agent.md))
and connect one agent from another machine: a tunnel agent dials `wss://router.example.com/tunnel`, so
its `welcome` line is proof that TLS, the WebSocket upgrade and the long-lived connection all survive
Caddy.

### Who the request log says called (#680)

Caddy writes `X-Forwarded-For`, but the router reads that header only from a peer it has been told to
trust, so out of the box every row names Caddy's address. Fill Caddy's address into
`trusted_proxy_cidrs` (Settings → Security posture, **"Trusted proxies"**) and the rows name your
callers. Two ways to make that address stable enough to list:

* give the network a subnet you chose and Caddy a fixed address on it, then list that address:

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

* or list the whole subnet, which is wider than it needs to be — anything on that network can then write
  the header the sign-in caps and the client IP allow list key on.

Naming a peer is the **loosening** direction, which is why the list starts empty and why a config
document that adds an entry needs an acknowledgement (#279, #443). What a forwarded chain is worth once
a proxy is listed, and the two-request check that proves the entry is believed, are in
[`deployment.md` § The client address your front proxy hides](deployment.md).

## 5. Sizes worth knowing about

Caddy enforces no request-body ceiling of its own unless you add one, so a large upload runs into the
**router's** figure and the refusal is the router's own error envelope: `BUNCHA_AI_MAX_REQUEST_BODY_BYTES`,
default **64 MiB**. If you do set a proxy ceiling — Caddy's `request_body` directive has `max_size`,
which answers `413` before any handler runs (Caddy 2.10+, marked experimental upstream) — set it **at or
above** the router's, and know which component refused you, because a `413` from Caddy does not carry the
router's envelope.

The third size is not a setting: the public sign-in and sign-up forms are bounded by the product at
**512 KB per submission** (`admin/body_guard.py`, #448), with no file part and at most 8 fields. Those two
routes are the only pages an anonymous visitor may POST to, and the bound is what stops a body from being
buffered before the CSRF check and the per-address sign-in cap are consulted. It is measured while the body
is read rather than read off `Content-Length` (#953), so a submission that announces no length is still
caught at 512 KB. It sits far below both figures above, so a proxy ceiling never has to cover it, and a
`413` from the router on `/login` is this limit, not the proxy's.

## 6. Renewals, and what to watch

* Caddy keeps the certificate renewed by itself; there is no sidecar to run and no `nginx -s reload`
  equivalent to remember. The state is the `caddy-data` volume (plus `caddy-config`): back both up
  alongside `./data`, because losing `caddy-data` costs one issuance and Let's Encrypt's rate limits
  are the price of doing it often.
* A renewal failure is loud in `docker compose logs caddy` rather than silent — look for ACME errors
  naming the domain, which is almost always DNS having moved, 80 being filtered, or rate limits from
  earlier failed attempts against the same name.
* **Two knobs cut long-lived connections, and neither is on by default.** `reverse_proxy` closes open
  streams when its config is unloaded — that is a config reload (`caddy reload`, or recreating the
  container after editing the Caddyfile), and `stream_close_delay` is the option that exists to soften
  it; separately, `stream_timeout` forcibly closes streaming requests older than the value, and
  defaults to *no timeout*. Leave `stream_timeout` alone for a router front end: a tunnel agent holds
  one WebSocket open indefinitely by design. A reload does cost every connected agent a reconnect —
  the agent reconnects forever with capped exponential backoff (`packages/tunnel/.../client.py`), so a
  disconnected server flips to `offline` in the panel and comes back within the backoff window rather
  than needing a hand.
* The front-end failure modes worth recognising are Caddy's, not the router's: a name in the Caddyfile
  that does not match DNS, 80/443 already bound, and a `bind` directive narrowed to one address family.
  Docker publishes a mapped port on both families (measured for Docker 29 in `deployment.md` §2), so the
  last one only bites if you narrowed it on purpose.

## 7. Strict-Transport-Security: the header Caddy does **not** send (#444)

Caddy redirects HTTP to HTTPS but sends no `Strict-Transport-Security` of its own, and the router never
sends it either — it is the front proxy's control, and this router is often deployed on plain HTTP, where
a browser ignores the header. That is why §3's Caddyfile carries the line rather than commenting it out.
Without it, a deployment with perfectly good TLS still lets a visitor arrive over HTTP: a typed `http://`,
a stale bookmark, a first visit, or a stripped `Upgrade-Insecure-Requests` gets plain HTTP and stays
there. `BUNCHA_AI_COOKIE_SECURE=true` protects the cookie on HTTPS requests; it cannot stop the first
request from happening in the clear.

The one line that closes it is in §3. The three cautions that decide its value:

* `includeSubDomains` commits **every subdomain of that host** to HTTPS for the whole `max-age`. If
  `router.example.com` has a sibling you reach over plain HTTP on a LAN, that visit breaks for everyone
  who has visited the router since the header was set. Add it only when you mean the whole domain.
* `preload` is a different promise: it asks to be listed in the browser preload lists, which needs a long
  `max-age` (18 weeks), `includeSubDomains` and HTTP→HTTPS redirects on every subdomain, and it is hard
  to undo — a host is removed from the list on a schedule, not on your next deploy. Do not add it casually
  to a host you might later want on plain HTTP internally.
* `max-age=0` is not a weak setting, it is the opt-out: it tells browsers to drop any pin they already
  recorded for this host. That is the correct value while testing, and the reason to know it exists.

`max-age=31536000` with no `includeSubDomains` and no `preload` is the shape this guide carries for that
reason: one year on one host is the part with no hidden cost, and `includeSubDomains` is your call, not a
default this repo makes for you.

Then check it with the tool you already run against a live instance. `secprobe` reports this header as its
own verdict line — `present`, `absent`, `cleared` (`max-age=0`), `inert` (seen over plain HTTP, where
browsers ignore it) or `not-applicable` (a plain-HTTP run):

```bash
uv run python -m scripts.loadtest secprobe --base-url https://router.example.com
#   --- transport hardening: Strict-Transport-Security (#444) ---
#     present     118 of 118 responses carried the header   scheme: https
```

It is advisory: it does not change the exit code, because a deployment with no TLS has nothing to send it
over and the PASS line means "no path served a config file". Before #444 the battery checked the headers the
router owns and said nothing about this one, which is how a live deployment went months without it.

## 8. What you still do not have

* No certificate authority of your own that anything trusts — this is Let's Encrypt or nothing. Caddy can
  issue from its own CA (`tls internal`), which is the honest answer for a LAN with no public name to point
  at; every client then has to import Caddy's root certificate before it trusts the panel, and a fresh
  browser that has not shows a security error.
* An unadvertised `Server` header. The router stops uvicorn's banner (`server_header=False`); Caddy answers
  with `Server: Caddy`, and taking that out is Caddy's own configuration question, not one this repo has an
  answer for — as `deployment.md` §3 puts it, a front end advertises itself unless you tell it not to.
* Any certificate plumbing in this repository at all, which is the point of #807. The front end, its key,
  and its renewal are yours, and the only thing this project ships is the guide you just read.

---

**Next:** [`self-host-http.md`](self-host-http.md) is the no-TLS path, [`deployment.md`](deployment.md) §3 the
reference for both, and [`tunnel-agent.md`](tunnel-agent.md) for inference servers that reach this router out
through the proxy rather than being published beside it.
