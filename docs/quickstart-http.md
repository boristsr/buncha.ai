# Quickstart — plain HTTP, no Caddy

**Goal:** a running Buncha.AI router with its admin panel, in about two minutes of typing.
No clone, no build — Docker pulls the published image and runs it.

**You end up with:** the panel at `http://localhost:8000/`, the database in a Docker named
volume, and a generated admin password in the container log.

**Use this guide when** the router lives on a LAN or a network you trust, or when something
else in front of it does TLS. For HTTPS on this same box with Caddy, use
[`quickstart-caddy.md`](quickstart-caddy.md). The fuller, reasoned versions of both paths —
including the build-from-source deploy — are [`self-host-http.md`](self-host-http.md) and
[`deployment.md`](deployment.md).

**You need:**

- a machine with [Docker](https://docs.docker.com/get-docker/) — Linux, macOS, or Windows
  with WSL2. No git, no Python, no source checkout.
- about two minutes, plus the image download on the first run (about 400 MB)

---

## 1. Generate two secrets and write the env file

One command writes both secrets into `buncha.env` without printing them:

```bash
cat > buncha.env <<EOF
BUNCHA_AI_SESSION_SECRET=$(openssl rand -hex 32)
BUNCHA_AI_ENGINE_SECRET=$(openssl rand -hex 32)
EOF
chmod 600 buncha.env
```

The two secrets do different jobs — the first signs browser sessions, the second encrypts the
upstream API keys you store later — so never reuse one value for both. **Run this once:**
re-running generates new secrets, and changing `BUNCHA_AI_ENGINE_SECRET` later makes every
stored upstream key unreadable.

## 2. Run the router

```bash
docker volume create buncha-ai-data
docker run -d --name buncha-ai --restart unless-stopped \
  -p 8000:8000 \
  -v buncha-ai-data:/data \
  --env-file buncha.env \
  ghcr.io/boristsr/buncha-ai:stable
```

Three things worth knowing about that command:

- The **named volume** holds the database and survives container removal. Because the image
  owns `/data`, a fresh named volume needs no permission fixing — there is no `chown` step on
  this path.
- `--restart unless-stopped` brings the router back after a reboot or a crash.
- **Port 8000 taken?** Change the *left* side of `-p 8000:8000` (e.g. `-p 8001:8000`) and keep
  the right side at 8000 — that is the port the app listens on inside the container. Do **not**
  set `BUNCHA_AI_PORT` in `buncha.env`: it changes the container-side listen port too, and the
  mapping goes dead while the container still reports up (a known trap, #1100).

**Why `:stable`?** It moves only when a release is cut, so it names the latest *release*.
`:latest` moves on every merge to `main` (PR-gated and checks-passed, but between releases), and
`:dev` is the ungated pre-release line; a version tag like `:v0.2.1` is the fully pinned form.
The channel table is [`deployment.md`](deployment.md) §5. (`stable` appears in the registry with
the first release cut after #1187 — until then pull the newest version tag instead.)

The first run downloads the image (about 400 MB, usually under a minute).

**Prefer Compose?** Same run, declared in a file. Write `compose.yaml` next to `buncha.env`:

```yaml
services:
  router:
    image: ghcr.io/boristsr/buncha-ai:stable
    container_name: buncha-ai
    restart: unless-stopped
    ports:
      - "8000:8000"
    volumes:
      - buncha-ai-data:/data
    env_file: buncha.env

volumes:
  buncha-ai-data:
```

```bash
docker compose up -d
```

No `docker volume create` step — Compose makes the volume for you, named after the directory
(`<directory>_buncha-ai-data`). `container_name` pins the name the rest of this guide uses, so
steps 3–6 are identical either way.

## 3. Wait for healthy

```bash
docker ps --filter name=buncha-ai
```

`buncha-ai` reports `(healthy)` once `/healthz` answers — the image's own healthcheck allows a
20-second start period and probes every 30 s, so give it up to a minute. The `alembic` lines in
`docker logs buncha-ai` are first-boot schema migrations — INFO, not errors.

## 4. Get your admin password

With no bootstrap password set, the first boot generates one and prints it **once**, in the
container log:

```bash
docker logs buncha-ai 2>&1 | grep -A6 "First-boot bootstrap"
```

## 5. Sign in

Open `http://localhost:8000/` — or `http://<machine's-IP>:8000/` from another machine on the
network — sign in as `admin` with that password, and **change it on the Profile page**.

The panel you should see has the signed-in side navigation — **Dashboard, Servers, Keys,
Analytics**, and for the admin account **Users** and **Settings**.

## 6. Prove it is answering

```bash
curl -s -o /dev/null -w "%{http_code}\n" http://localhost:8000/healthz    # → 200
```

---

## Upgrading later

```bash
docker pull ghcr.io/boristsr/buncha-ai:stable
docker rm -f buncha-ai
# then re-run the docker run from step 2
```

The database lives in the `buncha-ai-data` volume and survives; the entrypoint applies any new
migrations at startup. Compose users: `docker compose pull && docker compose up -d` does the
same three steps. For a box that must never move on its own, pin a version tag (`:v0.2.1`)
instead of `stable` — [`deployment.md`](deployment.md) §5 shows how to see which tags the
registry actually has.

## What next

1. **Connect an inference server.** The Servers page registers a machine; for one behind NAT or
   a firewall, tunnel mode prints a copy-paste `docker run` command —
   [`tunnel-agent.md`](tunnel-agent.md).
2. **Mint a client key** (`sk-lr-…`) on the Keys page and point any OpenAI SDK at
   `http://localhost:8000/v1`.
3. **Read the surface you are driving:** [`api.md`](api.md) for clients,
   [`admin-api.md`](admin-api.md) for configuration.

## Why this is not the internet-facing configuration

Plain HTTP carries admin tokens, client keys and session cookies **in the clear**, and the
session cookie is not marked `Secure` (correctly so for this deployment — a browser refuses a
`Secure` cookie over HTTP). That is fine on a network you trust. To face the internet, put TLS
in front: [`quickstart-caddy.md`](quickstart-caddy.md) is the shortest path — a LAN-only box
that wants TLS anyway has a variant there (Caddy's internal CA, no public name) — and
[`self-host-http.md`](self-host-http.md) §6 lists exactly what changes when a proxy appears.
