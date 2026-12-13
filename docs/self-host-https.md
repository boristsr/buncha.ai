# Self-host the router with Docker Compose — with TLS on the same box

The plain-HTTP path ([`self-host-http.md`](self-host-http.md)) plus HTTPS served by this box itself: an nginx
that terminates TLS, and certbot to obtain and renew the certificate. Use it for a VPS with no managed proxy in
front of it. If something else already does TLS — Coolify, Caddy, an existing nginx — deploy the plain router and
point that at it instead; see [`deploy-coolify.md`](deploy-coolify.md) for the managed case.

For the reasoning behind the pieces, [`deployment.md`](deployment.md) §3 and its *Optional standalone TLS*
subsection. **Read that subsection's ordering first**: the sequence it used to document cannot work, and this
page follows the one that does.

**You end up with:** `https://router.example.com` on 443, 80 redirecting to it, the router still on `:8000`
inside the Docker network and not published to the host, and certificates under `./certs`.

---

## 1. Before anything else

| Requirement | Why |
| --- | --- |
| DNS: an A (and AAAA if you use it) record for `router.example.com` pointing at this host | Let's Encrypt reaches *that name*. A wrong or unpropagated record fails issuance, not the deploy |
| Ports **80** and **443** reachable from outside | 80 answers the HTTP-01 challenge, 443 is the service |
| Nothing already bound to 80/443 | `docker compose` will start and nginx will fail to bind, which looks like a broken profile |

Get `.env` as described in [`self-host-http.md`](self-host-http.md) §1 — the two secrets, and the two
profile-only variables #426 forces you to set even when they do nothing. Then set the four that matter here:

```dotenv
BUNCHA_AI_DOMAIN=router.example.com
BUNCHA_AI_CERT_EMAIL=you@example.com
BUNCHA_AI_PUBLIC_URL=https://router.example.com
BUNCHA_AI_COOKIE_SECURE=true
```

The last two are not optional. `COOKIE_SECURE=true` is what makes the session cookie `Secure` — a browser will
not send it otherwise, and you get a panel that signs you in and immediately forgets you. `PUBLIC_URL` is where
the router gets the address it advertises, which is what makes generated agent commands say `wss://…/tunnel`
rather than `ws://…/tunnel`; unset, the router guesses from the connection it sees, and behind its own TLS proxy
it sees plain HTTP.

## 2. Obtain the first certificate *before* starting the profile

This is the step the old documentation had backwards, and the reason is not subtle once you see it: nginx reads
`ssl_certificate` while parsing its configuration, and a missing file is **fatal**. With an empty `./certs`, the
nginx container does not crash-loop quietly — it exits:

```
[emerg] cannot load certificate ".../live/<domain>/fullchain.pem": BIO_new_file() failed
        (SSL: error:80000002:system library::No such file or directory)
```

So "start nginx, then ask for the certificate" fails at step one: nothing serves `:80`, and the challenge in
step two has no web server to answer it — while the router itself looks perfectly healthy. Measured against the
shipped template.

`certbot-obtain` (the one-shot in the compose file) cannot be used for this: `--webroot` writes the token into
`./certs-webroot` and lets Let's Encrypt fetch it *through nginx*, and it also declares
`depends_on: nginx`. It is the right helper for a state the first run is not in.

So ask while nothing holds port 80:

```bash
mkdir -p certs certs-webroot

docker run --rm -p 80:80 \
  -v "$PWD/certs:/etc/letsencrypt" \
  certbot/certbot:latest \
  certonly --standalone --preferred-http-01-port 80 \
    -d router.example.com --email you@example.com --agree-tos --non-interactive
```

Success looks like:

```
Certificate is saved at: /etc/letsencrypt/live/router.example.com/fullchain.pem
Key is saved at:         /etc/letsencrypt/live/router.example.com/privkey.pem
```

Those two paths are exactly what the nginx template asks for, which is the point of `--standalone` here: the
layout certbot writes is the layout the profile expects, and no webroot plumbing is involved.

If issuance fails, it is almost always one of: DNS not pointing here yet, 80 filtered by a cloud security group,
or Let's Encrypt rate limits from earlier failed attempts against the same name — which is why it is worth
getting right on the first try.

## 3. Start the whole profile

```bash
docker compose --profile tls up -d
docker compose --profile tls ps
```

Three services now: `router`, `nginx` (80/443) and `certbot`, the renewer. `nginx` waits for the router to be
`healthy` before starting, so a first `Starting` is normal.

Now the profile is worth trusting, and this was measured against the shipped template with certificates present:
nginx starts, `http://` answers `301` to the `https://` form, TLS terminates, and requests are proxied upstream.
The rendered config (`docker compose exec nginx cat /etc/nginx/conf.d/buncha-ai.conf`) carries what
inference traffic needs, which is the reason this template exists rather than a stock one:

```
proxy_buffering off;
proxy_read_timeout  3600s;
proxy_set_header Upgrade           $http_upgrade;
proxy_set_header Connection        $connection_upgrade;
```

Buffering off and long read timeouts are what SSE streams need; the `Upgrade`/`Connection` pair is what the
`/tunnel` WebSocket and the `/v1/realtime` client socket need, and the template passes them on **every** route,
so realtime needs no extra configuration.

## 4. Check it from outside

```bash
curl -s -o /dev/null -w "%{http_code}\n" http://router.example.com/                        # 301
curl -s -o /dev/null -w "%{http_code}\n" https://router.example.com/healthz                 # 200
curl -s https://router.example.com/openapi.json | python3 -c "import json,sys; print(json.load(sys.stdin)['info']['version'])"
```

Then sign in at `https://router.example.com/` — and note whether you stay signed in. If the panel asks you to
log in again after one page load, `BUNCHA_AI_COOKIE_SECURE` is not what §1 says it is.

The real test of the proxy path is not a `curl`. Register a server ([`tunnel-agent.md`](tunnel-agent.md)) and
connect one agent from another machine: a tunnel agent dials `wss://router.example.com/tunnel`, so its
`welcome` line is proof that TLS, the WebSocket upgrade and the long-lived connection all survive nginx.

### Who the request log says called (#680)

The profile's nginx writes `X-Forwarded-For`, but the router reads that header only from a peer it has
been told to trust, so out of the box every row names nginx's address. Fill nginx's own address into
`trusted_proxy_cidrs` (Settings → Security posture, **"Trusted proxies"**, `127.0.0.1/32` when nginx is on
this host) and the rows name your callers. Naming a peer is the loosening direction, because the address
that header yields is what the sign-in caps and the client IP allow list then key on — which is why the
list starts empty and why a config document that adds an entry needs an acknowledgement (#279, #443).
What a forwarded chain is worth once a proxy is listed, and the two-request check, are in
[`deployment.md` § The client address your front proxy hides](deployment.md).

## 5. Sizes worth knowing about

The template sets `client_max_body_size 32m;`. The router itself accepts request bodies to
`BUNCHA_AI_MAX_REQUEST_BODY_BYTES`, default **64 MiB**. So behind this profile, anything over 32 MB is refused
by nginx with `413` before the router ever sees it. Raise the template's value, or lower the router's, so the
two agree — and know which one refused you, because a `413` from nginx does not carry the router's error
envelope.

The third size is not a setting: the public sign-in and sign-up forms are bounded by the product at
**512 KB per submission** (`admin/body_guard.py`, #448), with no file part and at most 8 fields. Those two
routes are the only pages an anonymous visitor may POST to, and the bound is what stops a body from being
buffered before the CSRF check and the per-address sign-in cap are consulted. It sits far below both figures
above, so a proxy ceiling never has to cover it, and a `413` from the router on `/login` is this limit, not
the proxy's.

## 6. Renewals, and what to watch

* The `certbot` sidecar renews with `--webroot -w /var/www/certbot` every 12 hours. By now nginx *is* serving
  `:80`, which is the state that helper is for. Renewal writes into the shared `./certs` volume; **nginx needs
  a reload to pick up a renewed certificate**, so if a renewal ever lands and the panel still serves the old
  one, `docker compose --profile tls restart nginx`.
* `./certs` and `./certs-webroot` are the state here, alongside `./data`. Losing `./data` loses users and
  history; losing `./certs` costs one issuance, and Let's Encrypt's rate limits are the price of doing it often.
* Watch for the profile's own failure modes rather than the router's: `docker compose --profile tls logs nginx
  --tail 50`. The three that happen are a certificate path that does not exist (§2's order done backwards), 80
  or 443 already bound, and a DNS name that does not match `BUNCHA_AI_DOMAIN`.

## 7. Strict-Transport-Security: the header this profile does **not** send (#444)

Nothing here sends `Strict-Transport-Security`, and the router never sends it either — it is the front
proxy's control, and this router is often deployed on plain HTTP, where a browser ignores the header. So a
deployment built exactly as this page describes answers correctly over HTTPS and still lets a visitor arrive
over HTTP: a typed `http://`, a stale bookmark, a first visit, or a stripped `Upgrade-Insecure-Requests` gets
plain HTTP and stays there. `BUNCHA_AI_COOKIE_SECURE=true` protects the cookie on HTTPS requests; it cannot
stop the first request from happening in the clear.

Add it to the nginx side. In `deploy/nginx/templates/buncha-ai.conf.template`, in the `443 ssl` server block:

```nginx
add_header Strict-Transport-Security "max-age=31536000" always;
```

and, if you want the HTTP side to say it too while it redirects (harmless, and it makes the redirect
self-describing):

```nginx
add_header Strict-Transport-Security "max-age=31536000" always;
```

Caddy's equivalent, for a deployment where Caddy is the front end instead of this profile:

```caddyfile
header Strict-Transport-Security "max-age=31536000"
```

It is not in the shipped template on purpose, and the two cautions are why:

* `includeSubDomains` commits **every subdomain of that host** to HTTPS for the whole `max-age`. If
  `router.example.com` has a sibling you reach over plain HTTP on a LAN, that visit breaks for everyone who
  has visited the router since the header was set. Add it only when you mean the whole domain.
* `preload` is a different promise: it asks to be listed in the browser preload lists, which needs a long
  `max-age` (18 weeks), `includeSubDomains` and HTTP→HTTPS redirects on every subdomain, and it is hard to
  undo — a host is removed from the list on a schedule, not on your next deploy. Do not add it casually to a
  host you might later want on plain HTTP internally.
* `max-age=0` is not a weak setting, it is the opt-out: it tells browsers to drop any pin they already
  recorded for this host. That is the correct value while testing, and the reason to know it exists.

The shipped template starts at `max-age=31536000` with no `includeSubDomains` and no `preload` for that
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

* No certificate authority of your own, and no internal CA to trust — this is Let's Encrypt or nothing.
* The proxy's `Server` header: the router stops uvicorn's banner, but nginx advertises its own version unless
  you set `server_tokens off;` in the template.

---

**Next:** [`self-host-http.md`](self-host-http.md) is the no-TLS path, [`deployment.md`](deployment.md) §3 the
reference for both, and [`tunnel-agent.md`](tunnel-agent.md) for inference servers that reach this router out
through the proxy rather than being published beside it.
