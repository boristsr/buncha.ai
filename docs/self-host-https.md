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

## 7. What you still do not have

* No certificate authority of your own, and no internal CA to trust — this is Let's Encrypt or nothing.
* The proxy's `Server` header: the router stops uvicorn's banner, but nginx advertises its own version unless
  you set `server_tokens off;` in the template.

---

**Next:** [`self-host-http.md`](self-host-http.md) is the no-TLS path, [`deployment.md`](deployment.md) §3 the
reference for both, and [`tunnel-agent.md`](tunnel-agent.md) for inference servers that reach this router out
through the proxy rather than being published beside it.
