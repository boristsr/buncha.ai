# Self-host with Docker Compose — plain HTTP

A router on your own box answering plain HTTP on `:8000`. Use this when something in front
terminates TLS, or when `:8000` is reachable only from a trusted network. If this box should serve
HTTPS itself, follow [`self-host-https.md`](self-host-https.md) instead.

For the reasoning behind each choice, see [`deployment.md`](deployment.md) §2 and §3.

**Result:** a `router` container reporting `healthy`, the admin panel at `http://<host>:8000/`, and
its database in `./data`.

## 1. Configure `.env`

```bash
git clone <repository-url> && cd <repository>
cp .env.example .env
python3 -c "import secrets; print(secrets.token_urlsafe(48))"   # run twice
```

Set two different secrets:

```dotenv
BUNCHA_AI_SESSION_SECRET=<first value>
BUNCHA_AI_ENGINE_SECRET=<second value>
```

They do different jobs: `SESSION_SECRET` signs browser session and CSRF cookies (rotating it signs
everyone out and nothing else), while `ENGINE_SECRET` encrypts stored upstream API keys (rotating it
requires re-keying those keys; nobody is logged out). Neither lives in `./data`, so a database
restored without the `ENGINE_SECRET` that wrote it reports its stored keys as unreadable.

## 2. Make `./data` writable

`docker-compose.yml` bind-mounts `./data` at `/data`, and the container runs as uid `10001`. A
directory you created yourself is not writable by that uid; the router then exits with:

```
sqlite3.OperationalError: unable to open database file
```

Create it and hand it over before first start:

```bash
mkdir -p data && sudo chown 10001:10001 data
```

A named volume (`buncha-ai-data:/data`) inherits the image's ownership and needs neither step.

## 3. Start it

```bash
docker compose up -d buncha
docker compose ps
```

`ps` reports `healthy` once `/healthz` answers 200; the healthcheck allows 20 seconds of start-up
grace, so an initial `starting` is normal. First boot runs the Alembic migrations — lines like the
one below are progress, not errors:

```
INFO  [alembic.runtime.migration] Running upgrade c9e4a2f6d8b3 -> d1f4a9c7b2e8, ...
```

## 4. Sign in

With the bootstrap variables left blank, first boot generates an admin password and prints it
**once** to the console:

```
================================================================
  First-boot bootstrap: generated an ephemeral admin password.
    username: admin
    password: <the printed value>
  Log in now and change it. It is printed once here and is NOT
  written to the structured logs.
================================================================
```

```bash
docker compose logs buncha | grep -A6 "First-boot bootstrap"
```

The JSON log line beside it records the event (`bootstrap_admin_generated`) and no credential, so the
console output is the only copy. To avoid the generated password, set
`BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD` or seed `data/config.yaml`.

Open `http://<host>:8000/`, sign in as `admin`, and change the password on the Profile page. The panel
provides **Servers · Keys · Users · Settings · Analytics**, alongside `/v1` for inference clients and
`/admin/api/v1` for configuration.

Two details matter for scripted sign-in: the form carries a CSRF token tied to its own session cookie
(re-fetching the page invalidates a token you already hold, causing `403 CSRF validation failed`), and
a successful sign-in returns `303`, not `200`.

## 5. Verify it

```bash
curl -s -o /dev/null -w "%{http_code}\n" http://<host>:8000/healthz                    # 200
curl -s http://<host>:8000/openapi.json | python3 -c "import json,sys; print(json.load(sys.stdin)['info']['version'])"
```

The second command reports the running build from the app itself.

There is no proxy in this deployment, so the request log's **Client IP** is the peer that connected
— the caller's own address. `X-Forwarded-For` is trusted only from proxies listed in
`trusted_proxy_cidrs`, which is empty by default. If you later put a proxy in front, add it there;
otherwise every row names the proxy. See
[`deployment.md` § The client address your front proxy hides](deployment.md).

## 6. Plain HTTP limits

Plain HTTP is fine on a trusted network or behind a same-host proxy, but not as a public endpoint:

- Client keys (`sk-lr-…`) and admin bearer tokens travel in the `Authorization` header in clear.
- Session cookies are not `Secure` by default (`BUNCHA_AI_COOKIE_SECURE=false`), because browsers
  refuse to send a `Secure` cookie over plain HTTP.
- A published container port is reachable over IPv6 regardless of `BUNCHA_AI_HOST=0.0.0.0`
  ([`deployment.md`](deployment.md) §2).

If a front proxy terminates TLS, set these and restart:

```dotenv
BUNCHA_AI_PUBLIC_URL=https://router.example.com
BUNCHA_AI_COOKIE_SECURE=true
```

`BUNCHA_AI_PUBLIC_URL` is required for generated agent commands: without it, the router derives the
scheme from the plain-HTTP connection behind the proxy and prints `ws://…/tunnel` where the agent
needs `wss://`. See [`deployment.md`](deployment.md) §3 for what a front proxy may add or rewrite.

## 7. Operating it

- **Redeploy:** `docker compose pull` (or `docker compose build`) then `docker compose up -d`. On
  `SIGTERM` the app drains requests, flushes logs, and closes the database pool; keep
  `stop_grace_period` generous for streams.
- **Upgrades are forward-only:** do not run an older image against a newer database
  ([`deployment.md`](deployment.md) §6).
- **Back up `./data`:** it holds the SQLite database with every user, key, server, and request log.
  Follow [`deployment.md`](deployment.md) §8.
- Settings changed on the Settings page live in the database and survive redeploys; environment
  variables are read at boot only.

**Next:** [`self-host-https.md`](self-host-https.md) for HTTPS on the same box, or
[`tunnel-agent.md`](tunnel-agent.md) to connect inference servers on other machines without opening
their ports.
