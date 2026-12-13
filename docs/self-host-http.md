# Self-host the router with Docker Compose — no TLS

A router on your own box, answering plain HTTP on `:8000`, in about ten commands. This is the right page when
something in front of it terminates TLS, or when nothing in front of it can reach the internet at all. If you
want this box to serve HTTPS itself, read [`self-host-https.md`](self-host-https.md) instead — it is this page
plus the `tls` profile.

The *why* behind each choice is [`deployment.md`](deployment.md) §2 and §3. This page is the path.

**You end up with:** a `router` container reported `healthy`, answering `http://<host>:8000/` with the panel,
and its database in `./data`.

---

## 1. Get the compose file and the config

```bash
git clone <repository-url> && cd <repository>
cp .env.example .env
```

Fill in the two secrets, each its own value:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(48))"   # twice
```

```dotenv
BUNCHA_AI_SESSION_SECRET=<first value>
BUNCHA_AI_ENGINE_SECRET=<second value>
```

Two secrets, not one, because they do different jobs and rotating one should not damage the other:
`SESSION_SECRET` signs the browser's session and CSRF cookies (rotating it signs everyone out, nothing else),
while `ENGINE_SECRET` encrypts the upstream API keys you store on the Servers page (rotating it means re-keying
those keys, and nobody is logged out). Neither lives in `./data`, so a database restored without the
`ENGINE_SECRET` that wrote it reports its stored keys as unreadable.

### One thing that stops the first start, and has nothing to do with TLS

The compose file carries an optional `tls` profile whose services declare required variables:

```
error while interpolating services.nginx.environment.BUNCHA_AI_DOMAIN: required variable BUNCHA_AI_DOMAIN
        is missing a value: set BUNCHA_AI_DOMAIN in .env to use the tls profile
```

That is compose interpolating `${VAR:?}` for services the profile has **disabled**, before it decides which
services to run. So a plain, no-TLS deploy of `router` refuses to parse until those names exist. They do not do
anything here — set them to anything:

```dotenv
BUNCHA_AI_DOMAIN=unused.invalid
BUNCHA_AI_CERT_EMAIL=you@example.com
```

#426 carries the measurement and the candidate fixes. Until it lands, this is the workaround, and the error is
worth recognising because it names nginx and certbot in a deploy that has neither.

## 2. Give it somewhere to write

`docker-compose.yml` bind-mounts `./data` at `/data`, and the container runs as uid `10001`. A directory you
created yourself is not writable by that uid, and the router does not say so in words you would recognise:

```
sqlite3.OperationalError: unable to open database file
```

followed by a traceback, and `Exited (1)`. Measured. Create and hand it over before the first start:

```bash
mkdir -p data && sudo chown 10001:10001 data
```

A **named volume** instead (`buncha-ai-data:/data`) inherits the image's ownership and needs neither step.

## 3. Start it

```bash
docker compose up -d buncha
docker compose ps
```

`ps` reports `healthy` once `/healthz` answers 200 — the compose file's own healthcheck allows 20 seconds of
start-up grace, so a first `starting` is not a failure. The first boot runs the migrations; that is what these
log lines are, and they are not errors:

```
INFO  [alembic.runtime.migration] Running upgrade c9e4a2f6d8b3 -> d1f4a9c7b2e8, which administrator act an account's history row records (#292)
```

## 4. Sign in

With the two bootstrap variables left blank, first boot generates an admin password and prints it **once**, in a
block you will not mistake for anything else in the log:

```
================================================================
  First-boot bootstrap: generated an ephemeral admin password.
    username: admin
    password: <the printed value>
  Log in now and change it. It is printed once here and is NOT
  written to the structured logs. To avoid this, set
  BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD or seed data/config.yaml.
================================================================
```

```bash
docker compose logs buncha | grep -A6 "First-boot bootstrap"
```

"NOT written to the structured logs" is deliberate: the JSON log line beside that block names the event
(`bootstrap_admin_generated`) and carries no credential, so shipping logs somewhere does not leak the password.
The one copy is the console output above, which is why `docker compose logs` is the place to look for it.

Open `http://<host>:8000/`, sign in as `admin` with that password, and change it on the Profile page.

The panel you should see has **Servers · Keys · Users · Settings · Analytics**. That is the whole surface: a
`/v1` for inference clients, `/admin/api/v1` for configuring it, and this page for humans.

Two things worth knowing about the sign-in itself, because they trip up anything scripted against it: the form
carries a CSRF token tied to its own session cookie, so re-fetching the page invalidates the token you are
holding (a `403 CSRF validation failed` on an otherwise correct password), and a successful sign-in answers
`303` rather than `200`.

## 5. Prove it is answering the way you think

```bash
curl -s -o /dev/null -w "%{http_code}\n" http://<host>:8000/healthz                    # 200
curl -s http://<host>:8000/openapi.json | python3 -c "import json,sys; print(json.load(sys.stdin)['info']['version'])"
```

The second command is how you find out which build is running when nothing in the UI says so — the OpenAPI
document is generated by the app that is answering, so it cannot be stale the way a screenshot can.

### The address in the request log is the real one here (#680)

There is no proxy in this deployment, so what the request log's **Client IP** column shows is the peer the
router accepted the connection from — the caller's own address, and no setting is involved. That is also
the safe answer: `X-Forwarded-For` is read only from a proxy listed in `trusted_proxy_cidrs`, and this
deployment lists none. The day you put something in front, that list is the setting to fill in — an empty
list behind a proxy is why every row names the proxy instead of the caller — and §6 goes into what naming
a peer means for the address-based controls. See
[`deployment.md` § The client address your front proxy hides](deployment.md).

## 6. Plain HTTP: what it is for, and what it is not

Everything above is fine on a machine whose `:8000` is reachable only from a network you trust, or from a proxy
on the same host. It is not fine as a public endpoint, and the reason is not vibes:

* Client keys (`sk-lr-…`) and the admin API bearer tokens travel in the `Authorization` header, **in clear**.
* Session cookies are not `Secure` by default (`BUNCHA_AI_COOKIE_SECURE=false`), because a browser will refuse
  to send a `Secure` cookie over plain HTTP — the default is correct for this deployment and wrong for TLS.
* A published container port is reachable over IPv6 whatever the container is bound to, so
  `BUNCHA_AI_HOST=0.0.0.0` does not confine a published port to IPv4 (measured table in
  [`deployment.md`](deployment.md) §2).

If a front proxy terminates TLS in front of this, three lines in `.env` then a restart:

```dotenv
BUNCHA_AI_PUBLIC_URL=https://router.example.com
BUNCHA_AI_COOKIE_SECURE=true
```

`BUNCHA_AI_PUBLIC_URL` is not cosmetic. Generated agent commands take their address from it, and if it is unset
the router derives the scheme from the connection it actually sees — which, behind a TLS proxy, is plain HTTP —
so the Servers page prints `ws://…/tunnel` for an agent that needs `wss://`. The panel looks fine; the first
inference host to connect does not.

Your proxy's own headers are otherwise a pass-through: the router sets its security headers before the response
leaves it, and `deployment.md` §3 says what a front end may add, and what counts as a finding if it rewrites.

## 7. Living with it

* **Redeploys.** `docker compose pull` if you are using a published image, `docker compose build` if you are
  building from source, then `docker compose up -d`. On `SIGTERM` the app drains in-flight requests, flushes
  request logs and closes the database pool, so leave `stop_grace_period` generous for streaming.
* **Upgrades are forward-only.** Rolling an older image onto a newer database is unsupported
  ([`deployment.md`](deployment.md) §6).
* **Back up the one file that matters.** `./data` holds the SQLite database: every user, key, server and request
  log. [`deployment.md`](deployment.md) §8 is the procedure, and §8 also distinguishes which kind of restore you
  actually want.
* **Everything on the Settings page is in the database**, so it survives redeploys. Environment variables do not:
  they are read at boot.

---

**Next:** to put HTTPS on this same box, [`self-host-https.md`](self-host-https.md). To have inference servers
on *other* machines reach this router without opening ports on theirs,
[`tunnel-agent.md`](tunnel-agent.md).
