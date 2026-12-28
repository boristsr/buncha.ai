# Deploy the router on Coolify

One path from an empty Coolify project to a router on a public HTTPS domain, running the published
image. For why each piece is shaped this way, read [`deployment.md`](deployment.md) §2 and §4.

## Before you start

1. **A GitHub account with `read:packages` on the package.** Images are private (#418). If you are not
   the owner, ask to be added to the *package* under **Package settings** → *Manage access* → role
   **Read**.
2. **A classic personal access token with `read:packages`.** Fine-grained tokens cannot authorise
   GHCR pulls.

## 1. Add the registry

In **Deploy → Private Container Registry** (project or team level), set:

| Field | Value |
|---|---|
| Registry URL | `ghcr.io` |
| Username | the GitHub account that owns the package |
| Password | your **classic** `read:packages` token |

A wrong credential is not reported here; it fails at the first pull (§6).

## 2. Create the service

Use **New resource → Docker Compose → Docker Compose Empty**.

- **Docker Compose Empty** stores the compose content in Coolify for editing in the UI. Use this for a
  single-person deployment.
- **Docker Compose from Git** with **Docker Compose file location** set to
  `deploy/compose.ghcr.yml` keeps the definition in git and redeploys on push. Use this when the
  deployment should be reviewable like code.

Do **not** point Coolify at the root `docker-compose.yml`: it declares `build: Dockerfile.router`, so
Coolify would try to build the image on a host with no shell. `deploy/compose.ghcr.yml` uses `image:`
and no `build:`; CI already builds both architectures from a tag (#418).

Paste `deploy/compose.ghcr.yml` and change two lines:

```yaml
services:
  router:
    image: ghcr.io/OWNER/buncha-ai:v0.2.1
```

- `OWNER`: the GitHub account publishing the images.
- Tag: one that exists in the registry. Releases publish `v0.2.1`, `v0.2`, and `stable` (#1187). Check:

  ```bash
  curl -s -H "Authorization: Bearer <classic read:packages token>" \
    https://ghcr.io/v2/<owner>/buncha-ai/tags/list | head -c 400
  ```

`stable` is the release line — the tag for a box you care about. A test box can ride `:latest`
(gated `main`, #943) or `:dev`. Pin a version tag for anything that must never move on its own: a
moving tag makes "which build is running" unanswerable and lets a redeploy change the code silently.

Leave `volumes:`, the `${NAME}` environment references, and the rest unchanged; the file's comments
explain them, including why there is no `ports:` or `healthcheck`.

## 3. Domain

Add `https://router.example.com` with **Internal port** `8000`.

Coolify may display this as `https://router.example.com:8000`; keep the port `8000`. Left at `80`, the
proxy routes to nothing while the container stays healthy, and the domain answers *no available
server*.

`8000` is the container port, not a public host port. Do not add `ports:`, which would expose a second
plain-HTTP path to the panel beside TLS.

### Strict-Transport-Security (#444)

Coolify's Traefik does not add `Strict-Transport-Security`, and the router never adds it. Add it with
Coolify *Custom Labels* on the service:

```yaml
- traefik.http.middlewares.buncha-hsts.headers.stsseconds=31536000
- traefik.http.middlewares.buncha-hsts.headers.stsincludesubdomains=false
- traefik.http.routers.<router-name>.middlewares=buncha-hsts
```

- `stsseconds` is `max-age`.
- Do not set `stsincludesubdomains=true` unless every sibling subdomain is HTTPS-only.
- Read the cautions about `preload` in [`self-host-https.md`](self-host-https.md) §7 before using it.

The router name in the third label must match the router Coolify created. Read it from Traefik
instead of guessing:

```bash
docker exec coolify-proxy traefik version
docker inspect coolify-proxy --format '{{json .Config.Labels}}'
docker exec coolify-proxy cat /etc/traefik/traefik.yml 2>/dev/null | head -40
```

If it is not visible there, **Service → Logs** has an `HTTP router` line naming the domain. A label
attached to the wrong router name fails silently while the deploy stays green.

Verify the header:

```bash
curl -sI https://router.example.com/healthz | grep -i strict-transport-security
uv run python -m scripts.loadtest secprobe --base-url https://router.example.com
#   --- transport hardening: Strict-Transport-Security (#444) ---
#     present     118 of 118 responses carried the header   scheme: https
```

`secprobe` reports the header as `present`, `absent`, `cleared`, `inert`, or `not-applicable`; it is
advisory and does not fail the run.

### Caller addresses behind Traefik (#680)

Traefik is the router's TCP peer, so request logs, dashboards, allow-lists, and sign-in caps key on
Traefik's address until you trust it. On the Settings page, under Security posture → **Trusted
proxies** (`trusted_proxy_cidrs`), add Traefik's address or the Docker network range (for example
`172.18.0.0/16`). You can also set `BUNCHA_AI_TRUSTED_PROXY_CIDRS` before boot.

Find Traefik's address with:

```bash
docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' coolify-proxy
```

The router reads `X-Forwarded-For` only from listed proxies, ignores unlisted peers' headers, and
runs uvicorn with `proxy_headers=False` (#982) so uvicorn's own loopback trust cannot override the
list. See [`deployment.md` § The client address your front proxy hides](deployment.md) for the full
rule.

## 4. Environment variables

The pasted compose declares variables as `${NAME}`, so Coolify builds the Environment Variables page
from them. Required entries (`${NAME:?}`) are highlighted and block deployment while empty — a router
booting without a session secret would otherwise generate an ephemeral one and lose every session on
restart.

| Variable | Value |
| --- | --- |
| `BUNCHA_AI_SESSION_SECRET` | required, its own value |
| `BUNCHA_AI_ENGINE_SECRET` | required, **a different value** |
| `BUNCHA_AI_PUBLIC_URL` | `https://router.example.com` — scheme included, **no port** |
| `BUNCHA_AI_COOKIE_SECURE` | `true` (the compose file defaults it) |
| `BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME` / `_PASSWORD` | optional; blank is fine |

Generate the secrets and keep them outside the host volume:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(48))"   # run twice
```

They are **not** in the data volume. A database restored without the `engine_secret` that wrote it
reports its stored upstream keys as unreadable; rotating `session_secret` signs everyone out.

`BUNCHA_AI_PUBLIC_URL` drives generated tunnel commands and client snippets. A bare hostname or a
value with `:8000` produces commands that cannot connect while the panel looks healthy. Coolify's
`${SERVICE_URL_ROUTER}` can supply it; the Settings page edits it live for future commands.

Leave the bootstrap admin variables blank and first boot prints a generated password **once**:

```
  First-boot bootstrap: generated an ephemeral admin password.
    username: admin
    password: <the printed value>
  Log in now and change it. It is printed once here and is NOT
  written to the structured logs. To avoid this, set
  BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD or seed data/config.yaml.
```

Sign in as `admin` and change it. Coolify's Logs panel keeps the current run only; if missed, stop
and start the service and read the top of the new boot.

## 5. Persistent storage

The compose declares the `buncha-ai-data` volume at `/data`; Coolify shows it read-only under
**Persistent Storage**.

- Coolify renames the Docker volume to `<resource-uuid>_buncha-ai-data` and owns it. Deleting the
  service with volumes pruned deletes the SQLite database: users, keys, servers, and request history.
- To keep data independent of the resource, add `external: true` and create `buncha-ai-data` on the
  host first (`docker volume create buncha-ai-data`). A missing volume then fails the deploy instead
  of starting empty.
- An instance created before the volume rename (it was `llm-router-data` until #582) needs the
  migration order in [`deployment.md`](deployment.md) §8; editing the compose name alone would mount
  an empty volume and present an empty panel.

Take a backup using [`deployment.md`](deployment.md) §8 before deleting anything.

### This route still has to have an application-level backup (#604)

A Coolify deployment usually has a VM or disk backup, but that is the **floor, not the requirement**:
it restores the whole machine at a point in time and cannot be verified before you need it. Coolify
does not take a verified copy of `buncha_ai.db`, and the image contains no repo checkout, so use the
two-container command in [`deployment.md`](deployment.md) §8 or run the repo script on the Coolify
host against the volume path:

```bash
uv run python -m scripts.backup_sqlite \
  --data-dir /var/lib/docker/volumes/<resource-uuid>_buncha-ai-data/_data \
  --dest /mnt/nas/buncha-ai
```

Run it from a repo checkout as a user that can read the Docker volume directory (root-owned), or with
sufficient privileges. It snapshots the live database read-only, so the container need not stop.

Schedule it with host `cron` or a systemd timer. On the deployment this guide describes the scheduled
task API failed twice and was never created (#604), so the host timer is the working path.

**This instance does not yet meet the rule.** As of 2026-12-09, the scheduled-task list for the
service is empty and the only copy of `buncha_ai.db` is the host's hypervisor snapshot — decision 1's
floor, not the requirement. A host timer running the command above closes the gap.

## 6. Deploy, and what the failure modes mean

Press **Deploy**. The build step does nothing; logs end with the app starting and `/healthz` answering.
The image's own `HEALTHCHECK` moves the card to **healthy**.

Two Coolify-specific failures before the router starts:

| What you see | Cause | Fix |
| --- | --- | --- |
| Deploy never starts; pull fails authentication | Missing registry credential, fine-grained token, or user not on the *package* | §1; check the package grant, not just repository access |
| `manifest unknown` during the pull | Tag does not exist (`v`-prefix trap #423, or a typo) | Ask the registry for tags (the `curl` in §2), then use one |

## 7. Confirm what you deployed

```bash
curl -s https://router.example.com/healthz
curl -s https://router.example.com/openapi.json | python3 -c "import json,sys; print(json.load(sys.stdin)['info']['version'])"
curl -s -H "Authorization: Bearer <admin token>" https://router.example.com/admin/api/v1/me
```

`/healthz` answers, `/openapi.json` reports the package version, and `/me` identifies the token's
account and admin status. A normal-user token gets `403 Admin privileges required` on Settings; use
an admin token.

### Measuring a deploy (#623)

- **Panel downtime:** poll `/healthz` once per second for a fixed window of at least 120 seconds. Do
  not stop after N healthy probes: Coolify's deploy call returns before the container is replaced, so
  a poller that stops early misses the real outage. The measured outages are 5–15 s.
  `sleep 1` is deliberate: every probe writes an access-log line into the same 500-line buffer used
  to capture boot logs.
- **Boot logs:** Coolify returns at most 500 lines and defaults to 100, so pass `lines=500`. Capture
  reads every 10 seconds during the deploy; at this rate nothing is lost. If you miss the migration
  logs, prove the range from `git diff <from>..<to> -- packages/router/alembic/versions` only when no
  migrations exist; for a migration-bearing range, exercise the affected door with real requests.
- **Model census:** `GET /v1/models` is per caller. Report the key's id and owner with every count,
  and compare admin-side per-server `model_count` across deploys.
- **Which build is serving:** use the router's own `GET /admin/api/v1/build` and quote
  `image_version`. Run `docker image inspect` only as a fallback when the process cannot answer or is
  crash-looping. The build route names the commit, image tag, Actions run, build time, and database
  revision; `source: baked` is the trustworthy answer.

```bash
curl -s -H "Authorization: Bearer <admin token>" https://router.example.com/admin/api/v1/build \
  | python3 -c "import json,sys; d = json.load(sys.stdin); \
print(d['source'], d['commit_display'], d['image_version'], 'schema', d['db_revision'])"
```

The container's image metadata and registry tags agree with this, but the HTTP read needs no shell.

## 8. Redeploying

**Deploy** again pulls the tag. A pinned version is a no-op until the tag changes.

Coolify sends `SIGTERM`; the app drains requests, flushes logs, and closes the DB pool before exiting.
Set the stop grace period to **≥ 30 s** for long streams. Upgrades are forward-only: an older image
will not start against a newer database revision (§9). Between `0.1.0` and `0.1.1` no migrations
exist.

Settings changed in the UI live in the database and each setting survives a redeploy. Environment variables are
read at boot and do not. **Surviving a redeploy is not the same as being backed up**: a bad migration,
pruned volume, or mistaken resource delete reaches the file too; §5 is the verified-copy procedure
(#604).

A redeploy briefly takes the panel down. Tunnel agents log refused handshakes while Traefik has no
upstream, then reconnect and receive `welcome`; inference hosts need no action.

## 9. Rolling back to an older build

`:dev` has no rollback handle: every redeploy pulls the latest `dev`. `main` publishes `:latest` and
moves the previous build to `:prevstable`; pin a `<family>-<sha>` tag or use `:prevstable` when you
need a fixed build.

An older image refuses to boot against a database migrated by a newer build: Coolify restarts the
container forever. Resolve the schema first with a `stamp` (not a `downgrade`) so newer columns remain
in place and coming forward is a normal upgrade. Full reasoning and failure modes are in
[`deployment.md`](deployment.md) §6.

1. **Back up the database** from the running container:

   ```bash
   docker exec <router-container> python -c \
     "import sqlite3; sqlite3.connect('/data/buncha_ai.db').backup(sqlite3.connect('/data/pre-rollback.db'))"
   ```

   Also save `GET /admin/api/v1/config`, the two signing secrets
   (`BUNCHA_AI_SESSION_SECRET`, `BUNCHA_AI_ENGINE_SECRET`) from Environment Variables — they are
   **not** in the volume — and the current revision:

   ```bash
   docker exec <router-container> python -c \
     "import sqlite3; print(sqlite3.connect('/data/buncha_ai.db').execute('select version_num from alembic_version').fetchall())"
   ```

   Verify the copy with `python -m scripts.backup_sqlite` from the host (#604); it dumps, checks, and
   runs the preflight in one call.

2. **Stamp the database to the older build's head** while the newer build is still running:

   ```bash
   docker exec <router-container> alembic -c packages/router/alembic.ini stamp <older-head>
   ```

   For the previous `main` build the head is `f2c8a4e6b7d1`. Do the next step before this container
   restarts, or the newer build runs `upgrade head` and stamps it forward again.

3. **Change the tag and deploy.** Set
   `image: ghcr.io/OWNER/buncha-ai:prevstable-<sha>` in the compose file and Deploy (or change it in
   git and let the webhook pull). Use the `<sha>` tag rather than `prevstable` so a later redeploy
   cannot silently move the rollback target.

4. **Read the logs.** Expect one `schema_ahead_of_code` warning naming extra columns, no
   `SchemaSkewError`, then a healthy `/healthz` and one proxied request per engine. The older Settings
   page has fewer fields; newer stored values remain inert and return when you deploy forward. A knob
   whose name changed does not carry back — write its value down first.

**Next:** if inference servers are not on the Coolify host, they connect out to the panel; see
[`tunnel-agent.md`](tunnel-agent.md).
