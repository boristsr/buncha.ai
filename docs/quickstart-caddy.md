# Quickstart — HTTPS with Caddy

**Goal:** `https://router.example.com` in front of Buncha.AI, with a Let's Encrypt certificate
that Caddy obtains and renews by itself, in about five minutes of typing. No clone, no build —
Docker pulls the published images and runs them.

**You end up with:** Caddy serving HTTPS on 443 (and redirecting 80 to it), proxying to the
router bound to `127.0.0.1:8000` — reachable only through Caddy. No certbot, no certificate
files to manage, no renewal cron.

**Use this guide when** the router needs to face the internet under its own name. For a
LAN-only box with no TLS, use [`quickstart-http.md`](quickstart-http.md); a LAN-only box that
wants TLS anyway has a variant at the end of this guide. The full reasoning
behind every front-proxy decision is [`deployment.md`](deployment.md).

**You need:**

- a machine with [Docker](https://docs.docker.com/get-docker/), with ports **80 and 443 free
  and reachable from the internet**
- a DNS **A record** (and AAAA if the machine has IPv6) for e.g. `router.example.com` pointing
  at that machine — certificate issuance fails until the name resolves there
- about five minutes, plus the image downloads on the first run (about 400 MB router, about 90 MB Caddy)

You do not need to know Caddy. The whole configuration is one line.

---

## 1. Generate two secrets and write the env file

One command writes everything the router needs into `buncha.env` without printing the secrets:

```bash
cat > buncha.env <<EOF
BUNCHA_AI_SESSION_SECRET=$(openssl rand -hex 32)
BUNCHA_AI_ENGINE_SECRET=$(openssl rand -hex 32)
BUNCHA_AI_PUBLIC_URL=https://router.example.com
BUNCHA_AI_COOKIE_SECURE=true
EOF
chmod 600 buncha.env
```

Replace `router.example.com` with your name. The two secrets do different jobs (sessions vs.
encrypting stored upstream keys), so never reuse one value for both — and **run this once**:
re-running changes `BUNCHA_AI_ENGINE_SECRET`, which makes stored upstream keys unreadable.

The last two lines are not optional:

- `BUNCHA_AI_COOKIE_SECURE=true` makes the session cookie `Secure`. Leave it off and the panel
  signs you in and immediately forgets you — a browser will not send the cookie back.
- `BUNCHA_AI_PUBLIC_URL` is the address the router advertises. Without it, generated agent
  commands say `ws://…/tunnel` where they must say `wss://…/tunnel`, and the first inference
  host you connect will not connect.

## 2. Run the router

```bash
docker volume create buncha-ai-data
docker run -d --name buncha-ai --restart unless-stopped \
  -p 127.0.0.1:8000:8000 \
  -v buncha-ai-data:/data \
  --env-file buncha.env \
  ghcr.io/boristsr/buncha-ai:stable
```

The bind is deliberately `127.0.0.1:` — the router should be reachable only through Caddy, not
directly over plain HTTP on the host's interface. The named volume holds the database and needs
no permission fixing. `:stable` moves only when a release is cut — the latest *release*; `:latest`
is the gated `main` line and `:dev` the pre-release one (channel table:
[`deployment.md`](deployment.md) §5). The first run downloads the image; the `alembic` lines in
`docker logs buncha-ai` are first-boot migrations, not errors.

## 3. Write the Caddyfile

One line of configuration. Caddy fetches the certificate for the name you give it, renews it
before it expires, redirects `http://` to `https://`, and passes WebSockets (the `/tunnel`
agent connection) and SSE streams through without extra settings:

```caddyfile
# Caddyfile
router.example.com {
    reverse_proxy 127.0.0.1:8000
}
```

Save that as `Caddyfile` (no extension) anywhere convenient — the next command mounts it.

## 4. Start Caddy

```bash
docker run -d --name caddy --restart unless-stopped --network host \
  -v "$PWD/Caddyfile:/etc/caddy/Caddyfile:ro" \
  -v caddy_data:/data \
  -v caddy_config:/config \
  caddy:latest
```

`--network host` is what keeps this simple: Caddy binds 80 and 443 on the host itself, and
reaches the router at `127.0.0.1:8000` with no port plumbing. The two volumes are Caddy's own
state — `caddy_data` holds the certificate, so a restart never re-issues.

On first start Caddy asks Let's Encrypt for the certificate. Watch it happen:

```bash
docker logs caddy 2>&1 | grep -i -m3 "certificate\|error"
```

If issuance fails it is almost always one of three things: the DNS record does not point at
this machine yet, port 80 is blocked by a firewall or cloud security group, or 80/443 is
already taken by another web server (`ss -tlnp | grep -E ':(80|443)\b'` shows who).

## Compose variant: the whole stack in one file

Prefer one file to two `docker run` commands? After steps 1 and 3 — the env file and the
Caddyfile — this `compose.yaml` replaces steps 2 and 4:

```yaml
services:
  router:
    image: ghcr.io/boristsr/buncha-ai:stable
    container_name: buncha-ai
    restart: unless-stopped
    ports:
      - "127.0.0.1:8000:8000"
    volumes:
      - buncha-ai-data:/data
    env_file: buncha.env

  caddy:
    image: caddy:latest
    container_name: caddy
    restart: unless-stopped
    network_mode: host
    volumes:
      - ./Caddyfile:/etc/caddy/Caddyfile:ro
      - caddy_data:/data
      - caddy_config:/config

volumes:
  buncha-ai-data:
  caddy_data:
  caddy_config:
```

```bash
docker compose up -d
```

The shape matches the two commands above: the router stays on `127.0.0.1:8000`, and Caddy keeps
`network_mode: host` — it binds 80 and 443 itself and reaches the router on loopback, so step
8's trusted-proxy answer (the bridge gateway) stays correct. Compose names the volumes after
the directory (`<directory>_caddy_data` and friends). `container_name` pins both names, so
steps 5–7 are identical; step 8's recreate becomes

```bash
docker compose up -d --force-recreate router
```

after appending the trusted-proxy line to `buncha.env`. The LAN variant further down swaps the
same Caddyfile under either path.

## 5. Wait for the router to be healthy

```bash
docker ps --filter name=buncha-ai
```

`buncha-ai` reports `(healthy)` once `/healthz` answers — allow up to a minute.

## 6. Prove it is answering

```bash
curl -s -o /dev/null -w "%{http_code}\n" http://router.example.com/          # → 308, the redirect to https
curl -s -o /dev/null -w "%{http_code}\n" https://router.example.com/healthz  # → 200
```

## 7. Sign in

Open `https://router.example.com/` and sign in as `admin` with the one-time password the first
boot printed — show it again with:

```bash
docker logs buncha-ai 2>&1 | grep -A6 "First-boot bootstrap"
```

Change it on the Profile page, and — the check that matters here — **browse one or two pages and
confirm you stay signed in**. A panel that forgets you on every page load means
`BUNCHA_AI_COOKIE_SECURE` is not `true`.

## 8. Recommended: make the request log name real clients

Caddy sends each caller's address in `X-Forwarded-For`, but the router ignores that header
unless you tell it Caddy is trustworthy — otherwise every row of the request log names the
same address instead of the caller's. That address is **not** `127.0.0.1`: step 2 publishes
the port, and Docker's port publishing rewrites the source of Caddy's connection to the
Docker bridge gateway, so the router sees Caddy arriving from the gateway (usually
`172.17.0.1`). Ask Docker which one this machine uses, then list it:

```bash
GW=$(docker network inspect bridge --format '{{(index .IPAM.Config 0).Gateway}}')
echo "BUNCHA_AI_TRUSTED_PROXY_CIDRS=[\"$GW/32\"]" >> buncha.env
docker rm -f buncha-ai
# then re-run the docker run from step 2
```

`rm -f` + re-run, not `docker restart`: the container reads `buncha.env` when it is
**created**, and `restart` reuses the existing container, so the new line stays invisible
until the container is recreated. The database lives in the volume, so recreating loses
nothing.

Trust this one address, no wider: once listed, the address the header supplies is what the
sign-in caps and the client-IP allow list key on, and a range strangers sit inside is a range
where they get to choose those addresses. The full rule — and how to check it in two
requests — is [`deployment.md` § The client address your front proxy hides](deployment.md).

---

## Variant: a LAN box with TLS, no public DNS

Steps 1–8 work on a private box with two swaps. Caddy's internal CA signs whatever name you
give it, so there is no A record and no Let's Encrypt — `router.lan` below is a placeholder:
resolve it in DNS or `/etc/hosts`, and expect a browser warning until you install Caddy's root
certificate (inside the `caddy_data` volume, at
`/data/caddy/pki/authorities/local/root.crt`).

1. In step 1's env file, point `BUNCHA_AI_PUBLIC_URL` at the name clients will use:
   `https://router.lan`.
2. Replace step 3's Caddyfile with:

```caddy
router.lan {
    tls internal
    reverse_proxy 127.0.0.1:8000
}
```

Everything from step 5 onward is identical, §8 included: Caddy still arrives at the router the
same way, so the trusted-proxy entry is still the bridge gateway, not loopback.

## What next

1. **Connect an inference server.** Tunnel mode prints a copy-paste `docker run` command whose
   agent dials `wss://router.example.com/tunnel` —
   [`tunnel-agent.md`](tunnel-agent.md). Its `welcome` line is the proof that TLS, the
   WebSocket upgrade and the long-lived connection all survive Caddy.
2. **Mint a client key** (`sk-lr-…`) on the Keys page and point any OpenAI SDK at
   `https://router.example.com/v1`.
3. **Upgrading later** is `docker pull` + `docker rm -f` + re-run for each container, same as
   [`quickstart-http.md`](quickstart-http.md) § Upgrading — Compose users: `docker compose pull`
   and `docker compose up -d`. Pin a version tag instead of `stable` on a box that must never
   move on its own — [`deployment.md`](deployment.md) §5.

## Troubleshooting

| Symptom | Cause, in order of likelihood |
| --- | --- |
| No certificate; Caddy log names the domain | DNS not pointing here yet; port 80 blocked; another server holds 80/443 |
| Panel forgets you after one page load | `BUNCHA_AI_COOKIE_SECURE` not `true` |
| Agent commands say `ws://` not `wss://` | `BUNCHA_AI_PUBLIC_URL` missing from `buncha.env` |
| `502` from Caddy | router not up — `docker ps`, then `docker logs buncha-ai` |
| Request log names one address for everyone | step 8 not done, done with `restart` instead of recreating, or the address listed is not the bridge gateway step 8's inspect command prints |

**Full versions of both paths:** [`self-host-http.md`](self-host-http.md) (no TLS) and
[`self-host-https.md`](self-host-https.md) (the nginx + certbot profile, for boxes with no
Caddy and no managed proxy).
