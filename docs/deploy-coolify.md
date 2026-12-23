# Deploy the router on Coolify

One path, start to finish: an empty Coolify project to a router on a public HTTPS domain, running the published
image. It is the path this instance was deployed by, and the log lines quoted below are what that deploy
actually printed.

For *why* each decision is what it is — why there are two secrets, what Coolify does to the volume, what a
front proxy does to the router's response headers — read [`deployment.md`](deployment.md) §2 and §4. This file
tells you which boxes to tick.

**Before you start**, two things have to exist and neither is in Coolify:

1. **A GitHub account with `read:packages` on the packages.** The images are private (#418). If you are not the
   owner, ask to be added to each *package* (not the repository): package page → **Package settings** → *Manage
   access* → invite, role **Read**.
2. **A classic personal access token** with `read:packages` and nothing else. This has to be a **classic**
   token: a fine-grained token's permission list has no entry that authorises a GHCR pull, which surprises
   everyone because fine-grained is the right answer for nearly everything else on GitHub.

---

## 1. Add the registry

**Deploy → Private Container Registry** (at the project or team level), with:

| Field | Value |
| --- | --- |
| Registry URL | `ghcr.io` |
| Username | the GitHub account that owns the package |
| Password | your **classic** `read:packages` token |

Nothing in Coolify tells you whether the credential works; you find out at the first pull. What a wrong
credential looks like is in §6.

## 2. Create the service

**New resource → Docker Compose → Docker Compose Empty**. The two Compose paths differ in where the deployment
definition lives, and it is worth picking deliberately:

* **Docker Compose Empty** (this guide): Coolify stores the compose content, so you edit it in Coolify's UI and
  redeploy. Right for one person running a router.
* **Docker Compose from Git**, with **Build configuration → Docker Compose file location** set to
  `deploy/compose.ghcr.yml`: the definition lives in git and a webhook redeploys on push. Right when the
  deployment should be reviewable like code.

Do **not** point Coolify at the repository root's `docker-compose.yml`. It declares
`build: Dockerfile.router`, so Coolify becomes your build machine — on a host you cannot log into to read the
build log, for an architecture that may not match. `deploy/compose.ghcr.yml` declares `image:` and no `build:`;
GitHub Actions already built both architectures from a tag (#418). This one property, `build:` present or
absent, is what decides the outcome, regardless of which resource type you clicked.

Paste the content of `deploy/compose.ghcr.yml`, and change two things:

```yaml
services:
  router:
    image: ghcr.io/OWNER/buncha-ai:v0.2.0
```

* `OWNER` → the GitHub account that publishes the images.
* The tag → the one the registry actually has. A `v*` release publishes the same spelling as the git tag —
  `v0.2.0`, `v0.2`, and `latest` — so the line above and the git tag match from `0.2.0` on. They did not match
  before: the first two releases published without `v` (`0.1.0`, `0.1.1`) because the workflow asked for
  `vX.Y.Z` with an attribute `type=semver` silently ignores (#423), and `0.1.1` was never published under
  *this* package's name at all, because the rename created the package instead of moving it (#582). So ask the
  registry instead of trusting either spelling:

  ```bash
  curl -s -H "Authorization: Bearer <classic read:packages token>" \
    https://ghcr.io/<owner>/buncha-ai/tags/list | head -c 400
  ```

`latest` always resolves, and on a test box it is a reasonable choice. On anything you care about, pin: `latest`
makes "which build is this host running" unanswerable and lets a redeploy silently change what is running.

Leave `volumes:`, the `${NAME}` environment references and everything else exactly as the file has them — the
comments in it explain each one, including why there is no `ports:` and no `healthcheck`.

## 3. Domain

**Domains** → add `https://router.example.com`, with its **Internal port** set to `8000`.

Coolify stores and renders that pair as `https://router.example.com:8000`; some forms ask for the port as a
suffix on the domain. Same setting, and what matters is the `8000`: left at the default `80`, the proxy routes to
a port nothing listens on, the container stays perfectly healthy, and the domain answers *no available server*.

`8000` there is the **container's** port. It is not a published host port and it is not part of the address a
browser uses. Adding a `ports:` mapping to the compose service would publish one, which puts a second,
unauthenticated, plain-HTTP path to the panel beside the TLS one.

### Strict-Transport-Security: Coolify's Traefik does not send it (#444)

Neither this service nor Coolify's proxy adds `Strict-Transport-Security`, and the router never adds it —
it is a front-proxy control. So a deployment on this page's default path has TLS and still answers a typed
`http://`, a stale bookmark, or a first visit in the clear, session cookie included. Coolify's *Custom
Labels* is where it goes, on the service, in the same place its other Traefik labels live:

```yaml
- traefik.http.middlewares.buncha-hsts.headers.stsseconds=31536000
- traefik.http.middlewares.buncha-hsts.headers.stsincludesubdomains=false
- traefik.http.routers.<router-name>.middlewares=buncha-hsts
```

`stsseconds` is the `max-age`; `stsincludesubdomains=true` commits every subdomain of that domain to HTTPS
for the whole year, which matters if any sibling is reached over plain HTTP on a LAN. `stspreload` is a
different promise again — see the cautions in [`self-host-https.md`](self-host-https.md) §7 before using it.

The last line is the one that bites: a middleware only applies to the router that names it, and Coolify names
its routers for you (from the domain and service), so the third label has to carry *that* name. It is not a
label you can copy from this page. Read it back from Traefik rather than guessing:

```bash
docker exec coolify-proxy traefik version            # is Traefik the proxy at all
docker inspect coolify-proxy --format '{{json .Config.Labels}}'
docker exec coolify-proxy cat /etc/traefik/traefik.yml 2>/dev/null | head -40
```

and if the router name is not visible there, Coolify's own proxy log is: **Service → Logs**, then look for the
`HTTP router` line naming your domain. A middleware label attached to a router name that does not exist fails
quietly — the deploy stays green and the header is simply absent, which is why the check below is part of this
section rather than a note.

Then prove it, from outside, with the tool the repo already ships (§9's probe run does the whole battery):

```bash
curl -sI https://router.example.com/healthz | grep -i strict-transport-security
uv run python -m scripts.loadtest secprobe --base-url https://router.example.com
#   --- transport hardening: Strict-Transport-Security (#444) ---
#     present     118 of 118 responses carried the header   scheme: https
```

`secprobe` reports that header as an advisory verdict line — `present`, `absent`, `cleared`, `inert` or
`not-applicable` — and does not fail the run over it, because a plain-HTTP deployment has nothing to send it
over.

### The client address Coolify's proxy hides (#680)

Coolify terminates TLS with its own Traefik, so the router's TCP peer is Traefik and every request row,
dashboard address, allow-list decision and per-address sign-in cap is keyed on that one address. Traefik
writes `X-Forwarded-For` on its own, so the fix is one setting on the Settings page — Security posture,
**"Trusted proxies"** (`trusted_proxy_cidrs`) — naming Traefik, after which the request log names the real
caller (#443).

Under Coolify that address is Traefik's address on the Docker network the two containers share: `docker
inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' coolify-proxy` prints it, and the
network's own range (e.g. `172.18.0.0/16`) is the wider of the two answers. Seeding
`BUNCHA_AI_TRUSTED_PROXY_CIDRS` on the service's Environment Variables page sets the same field before
boot. A client that reaches the container's port directly is not believed: an unlisted peer keeps its TCP
address whatever it puts in the header, which is what #443 changed from the old switch, and the chain is
read from the right so a client's own entry is never the one returned. That last guarantee depends on the
router starting uvicorn with its own forwarded-header middleware off (`proxy_headers=False`, #982):
uvicorn ships it on and trusts `127.0.0.1,::1` by default, so a service whose peer is loopback would have
had that peer's header believed whatever this list says. Full text, including Caddy and
nginx: [`deployment.md` § The client address your front proxy hides](deployment.md).

## 4. Environment variables

Do not type these into the Environment Variables page first. The compose you pasted declares them as
`${NAME}`, and Coolify builds the page from that — which is also how the `${NAME:?}` entries become *required*:
Coolify highlights them when empty and refuses the deploy until a value is entered. That is deliberate: a router
booting with an empty session secret does not fail, it mints a throwaway one and every session dies at the next
restart.

| Variable | Value |
| --- | --- |
| `BUNCHA_AI_SESSION_SECRET` | required, its own value |
| `BUNCHA_AI_ENGINE_SECRET` | required, **a different value** |
| `BUNCHA_AI_PUBLIC_URL` | `https://router.example.com` — scheme included, **no port** |
| `BUNCHA_AI_COOKIE_SECURE` | `true` (the compose file already defaults it) |
| `BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME` / `_PASSWORD` | optional; blank is fine |

Generate the two secrets and keep them somewhere that survives the host:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(48))"   # twice
```

They are **not** in the volume. A database restored without the `engine_secret` that wrote it reports its stored
upstream keys as unreadable, and rotating `session_secret` signs every browser out.

`BUNCHA_AI_PUBLIC_URL` is not decoration. It is what the router derives the tunnel URL from, so it is baked
into the agent command on the Servers page and into the client snippets. A bare hostname, or a value still
carrying `:8000`, produces commands that cannot connect while the panel itself looks healthy. Coolify's
`${SERVICE_URL_ROUTER}` can supply it from the wildcard domain, and the Settings page edits it live — effective
from the next generated command, no redeploy.

Leaving the two bootstrap admin variables blank is a real option, not a misconfiguration: first boot then
generates a password and prints it **once**, in a block set off by rules so it is not missed:

```
  First-boot bootstrap: generated an ephemeral admin password.
    username: admin
    password: <the printed value>
  Log in now and change it. It is printed once here and is NOT
  written to the structured logs. To avoid this, set
  BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD or seed data/config.yaml.
```

Sign in with `admin` and that password and change it. Coolify's *Logs* panel shows the current run only, so if
you missed it, stop and start the service and read the first lines of the new boot — the password is generated
per boot until an admin account exists, and once `admin` exists a restart prints nothing.

## 5. Persistent storage

Already declared by the compose (`buncha-ai-data` → `/data`), and Coolify parses it into its **Persistent
Storage** page, read-only there. Two consequences worth knowing before they matter:

* Coolify **renames** the Docker volume to `<resource-uuid>_buncha-ai-data` and owns it. Deleting the service
  with volumes pruned deletes the router's SQLite — its users, keys, servers, and request history.
* If the data must outlive the resource, add `external: true` to the volume and create it on the Coolify host
  first (`docker volume create buncha-ai-data`). Coolify then uses the declared name unchanged, and a missing
  volume fails the deploy loudly instead of starting against an empty one.
* An instance created before the volume was renamed (it was `llm-router-data` until #582) **cannot be moved by
  editing the compose name alone**. The deploy mounts a new empty volume and the old one keeps the database:
  the container goes healthy and the panel has nobody in it. [`deployment.md`](deployment.md) §8's "Moving the
  database to a renamed volume" is the order that survives it — back up first, fill the new volume, then deploy.

Take the backup in [`deployment.md`](deployment.md) §8 before deleting anything.

### This route still has to have an application-level backup (#604)

A Coolify deployment is the case decision 1 of #604 was written for. The host usually has a VM or disk backup
already, and that is the **floor, not the requirement**: it restores the router as a whole machine, at
whatever instant the snapshot was taken, and nothing about it can be checked before you need it. Nothing in
Coolify takes a verified copy of `buncha_ai.db`, and the image ships no repo checkout, so the route is either
the two-container-command form in [`deployment.md`](deployment.md) §8 ("Taking the backup"), or the repo's own
script run on the Coolify host against the volume's own path:

```bash
uv run python -m scripts.backup_sqlite \
  --data-dir /var/lib/docker/volumes/<resource-uuid>_buncha-ai-data/_data \
  --dest /mnt/nas/buncha-ai
```

Run it as a user that can read the volume — Docker's volume directory is root-owned — and from a checkout of
this repo, which is where `scripts/` exists. It reads the live database read-only and takes a consistent
snapshot, so the container does not have to stop.

Scheduling it is a host `cron` or systemd timer, not a Coolify scheduled task: on the deployment this document
describes the scheduled-task API failed twice and is not reachable with the token that manages the service
(#604's Change Request records both attempts, and the task was never created). The script's exit code is the
verdict, so a timer's own failure reporting is enough.

**This instance does not yet meet the rule.** As of 2026-12-09 the Coolify scheduled-task list for the service
is empty, and the only copy of `buncha_ai.db` that exists is the host's hypervisor snapshot — decision 1's
floor, not the requirement. A host timer running the command above is what closes the gap; that is an operation
on the host, and it is deliberately outside what this ticket's commit can do (#604's scope is the rule and the
tool, not the machine).

## 6. Deploy, and what the failure modes mean

Press Deploy. On success the build step is nothing (there is nothing to build) and the logs end with the app
starting and `/healthz` answering; the image carries its own `HEALTHCHECK`, so the card goes **healthy**.

If it does not come up, the two Coolify-specific failures are these, and they look like different problems than
they are:

| What you see | What it is | Fix |
| --- | --- | --- |
| A deploy that **never starts**, with the pull failing on authentication | The registry credential is missing, or the token is fine-grained, or your user is not on that *package* | §1. Also check the package is shared with the right account, not just the repository |
| `manifest unknown` during the pull | You named a tag that does not exist — the `v`-prefix trap (#423), or a typo | Ask the registry for its tags (the `curl` in §2), then name one |

Neither is a router fault: the router container has not started yet in either case.

## 7. Confirm what you deployed

Three checks, in that order:

```bash
curl -s https://router.example.com/healthz
curl -s https://router.example.com/openapi.json | python3 -c "import json,sys; print(json.load(sys.stdin)['info']['version'])"
curl -s -H "Authorization: Bearer <admin token>" https://router.example.com/admin/api/v1/me
```

`/healthz` answers, `/openapi.json` states the version the *package* carries — `0.1.1` in this build — and
`/me` says which account your token is and whether it is an admin. That last one matters more than it looks:
**Settings needs an admin account**, so a token minted for a normal user gets `403 Admin privileges required`
from Settings reads and writes, and the natural reading of that is "the panel is broken".

### Measuring the outage, the boot, and the fleet (#623)

Three things an operator reasonably wants out of a deploy, and the way each has to be taken for the number to
mean anything. All three cost real time on the two Coolify deploys this was learned on, because each was
measured in a way that could not produce the figure it asked for.

**1. How long was the panel down — poll for a duration, not a count, at one probe per second.** Start the
poller just before the deploy call, but run it for a **fixed wall clock of at least 120 s**, whatever it has
seen by then, and report the first non-`200` and the first `200` back out of that log:

```bash
( while true; do
    printf '%s %s\n' "$(date -u +%H:%M:%S.%N)" \
      "$(curl -s -o /dev/null -w '%{http_code}' --max-time 2 https://router.example.com/healthz)"
    sleep 1
  done ) > deploy-probe.log &
```

`sleep 1`, and the reason is item 2 below: **every probe writes an access-log line into the same 500-line
buffer item 2 is read from.** The outages this procedure measures are 5–15 s (measured: 4.975 s, 14.61 s
before that), so 0.3 s buys no resolution a 1 s poller lacks — and on 2026-12-11 the documented `sleep 0.3`
did buy something: 438 samples in 149 s is **2.94 requests/s**, which empties that buffer in **~170 s** and
destroyed the boot log this deploy needed, three alembic migrations in range.

Do **not** stop it after N consecutive healthy probes. A poller that stopped at "25 healthy" exited 226 ms
after the deploy call returned, and the container was replaced **5–22 s later** — after the poller was gone.
Two deploys in a row therefore ended with the outage unmeasured: one reported 14.61 s by luck, the next could
only say "between 0 and 21 seconds". The gap is real and is the thing you are trying to see: Coolify's deploy
call returns as soon as it has queued the work, and the app keeps answering `200` right up until its own
`SIGTERM` (§8). Only a poller still running when the recreate lands can tell you when that was.

**2. The boot log's reach is a rate, not a line count — capture it *during* the deploy.** The Coolify log read
returns at most **500 lines**, and its `lines` parameter **defaults to 100**: pass `lines=500` explicitly, or
the first read reaches ~34 s instead of ~170 s and the boot was never in it. What those 500 lines are worth in
minutes depends entirely on who is writing. Measured on this box with **nothing** running, 500 lines spanned
**15 min 09 s** (`23:20:09Z → 23:35:05Z`), i.e. ~0.55 lines/s, and **170 of those 500 were one server's tunnel
`discovery_ok` churn** — so the "5–8 minutes on a quiet panel" this section used to promise was already
generous. With a 0.3 s poller running it is **~170 s**; with the 1 s poller this section now asks for, roughly
**320 s** (one access-log line per second plus the panel's own ~0.55, against the same 500). And the boot
happens ~3 s after the deploy call while the flood starts immediately, so a deadline of "within two minutes"
against a buffer that drains in under three minutes is a coin toss — on 2026-12-11 it lost. The first read,
1 min 52 s after the call at the default 100 lines, covered ~34 s of the flood; the second, ~5 min later at
`lines=500`, had already scrolled past the schema gate, the alembic run, Uvicorn's startup, and the old
container's `SIGTERM`.

So read the log **while the window is open**, from a loop started before the deploy call, rather than
racing it:

```bash
# `coolify_logs` is the read you already have: the Coolify log API with ?lines=500&show_timestamps=true,
# or the Coolify MCP's get_logs with lines=500 (its maximum). Both are reads, so neither needs a request.
( while true; do
    printf '===== %s =====\n' "$(date -u +%FT%TZ)"
    coolify_logs 500
    sleep 10
  done ) > boot-log.capture &
```

At the rates above a 10 s gap loses at most ~30 lines and the next read re-serves the same tail, so nothing
is lost — and unlike a single read, this one does not care how fast the poller is running. Stop it when the
new container is answering.

If you still miss it, write the miss down ("boot logs not captured; this claim rests on the git diff")
rather than reporting a check you could not perform. A missing boot log does not block a deploy **when the
range has no migrations in it**: that is proved from the tree,
`git diff <from>..<to> -- packages/router/alembic/versions`, and that proof is better than a log line. For a
**migration-bearing** range it is weaker than it sounds — a diff proves the migrations existed, not that
they ran and exited 0 — and the witness worth recording instead is behavioural: drive a few dozen real
requests through the door that writes the columns those migrations add and count them. On 2026-12-11 that
was **177/177 requests `200`, 65 of them writing columns one of the three migrations adds**, which says
more about whether the schema is live than a scrolled-away alembic line does.

**3. A model census must name the account its key belongs to.** `GET /v1/models` answers **per caller** (§3 of
[`api.md`](api.md)), so on the same instant there are several correct totals. Measured once: **51** entries for
a key owned by the admin account, **55** model rows on the admin side, and **60** for the previous deploy's
key. Read side by side, that looks like ten models lost. It was not: the two TTS/STT boxes have
`share_scope: owner`, so the seven models on them were never visible to the admin-owned key at all, and the
previous census's key belonged to someone else. So next to every census number write the key's `id` and its
owning `username`, and prefer the **admin-side per-server `model_count` diff** as the deploy-to-deploy
invariant — that read does not depend on who is asking, and on the same deploy it was clean at **17 servers,
55 rows, identical either side of the call**.

```bash
curl -s -H "Authorization: Bearer <admin token>" https://router.example.com/admin/api/v1/servers \
  | python3 -c "import json,sys; print(sorted((s['id'], s['name'], s.get('model_count')) for s in json.load(sys.stdin)))"
```

The same rule applies to a key you mint for the check: mint it, name it, and revoke it when the deploy is
signed off, so the next deploy's census is not compared against a key nobody can account for.

Which build the *container* is has one answer that needs no shell on anything: **`GET
/admin/api/v1/build`** with an admin token (#464). It names the commit, the tag the image was published
under, the Actions run that built it, the build time, and the Alembic revision the database is stamped
at, and its `source` field says whether the answer was written by the image build (`baked`) — the only
kind worth checking a deploy against. Read it once at the start of a deploy and quote `image_version`
in the change note, because Coolify's own image field cannot tell you this: when you pointed the box at
`:dev` it shows the tag you typed, which never changes, while the tag itself moves. A `:dev` box
therefore answers `0.1.1` at `/openapi.json` whatever commit it is running, because that string comes
from the tree and every dev build since the `0.1.1` release carries it. The revision is not on that
surface, or on `/healthz`, on purpose: an anonymous caller is not owed a version (#464 rules the build
string admin-only), which is exactly why this authenticated read is the recipe here.

```bash
curl -s -H "Authorization: Bearer <admin token>" https://router.example.com/admin/api/v1/build \
  | python3 -c "import json,sys; d = json.load(sys.stdin); \
print(d['source'], d['commit_display'], d['image_version'], 'schema', d['db_revision'])"
```

Two other reads agree with it, and neither replaces it. `docker image inspect` on the host that pulled
the image shows `org.opencontainers.image.revision` (the commit it was built from),
`org.opencontainers.image.version` (`dev-<sha>` on a branch build), `org.opencontainers.image.created`
(when it was built) and a link to the Actions run that produced it — the same values read from the image
rather than from the process, which is the half to reach for when the process will not answer or is
crash-looping and so never serves that route. This deployment path does not give you a shell by
default, which is the reason the recipe leads with the HTTP read. And the registry names the same build
under the branch's own family: `dev-<sha>` and `dev-<UTC stamp>` for `dev`, `latest-<sha>` and
`latest-<UTC stamp>` for `main`; `prevstable` names the previous gated `main` build.

## 8. Redeploying

**Deploy** again pulls the tag. If you pinned a version, the redeploy is a no-op until you change the tag in the
compose content (or in git, for the from-Git path) and redeploy.

Coolify sends `SIGTERM` and the app drains in-flight requests, flushes request logs and closes the DB pool
before exiting, so set the stop grace period to **≥ 30 s** or long streaming answers get cut. Upgrades are
forward-only: an older image will not start against a database stamped at a revision its own migration chain
does not contain. That is fixable in one command, and the order matters, so a rollback is its own section
below rather than a warning here. Between `0.1.0` and `0.1.1` there are no migrations at all, so that upgrade
runs none.

Anything you change on the Settings page is stored in the database, not in the container, and survives a
redeploy. Anything you change in environment variables does not — it is boot-only. Surviving a redeploy is not
the same as being backed up: the file is the thing a bad migration, a pruned volume, or a mistaken resource
delete reaches too, and §5 above is what takes a verified copy of it (#604).

Migrations aside, a redeploy briefly takes the panel down, and anything connected to it notices. That is
normal and it is survivable — here is a tunnel agent's log across a real redeploy:

```
InvalidStatus: server rejected WebSocket connection: HTTP 502
InvalidStatus: server rejected WebSocket connection: HTTP 502
2026-11-22 04:47:09 [info] agent_start    engine_url=http://127.0.0.1:8080 router_url=wss://router.example.com/tunnel
2026-11-22 04:47:09 [info] connected      engine_url=http://127.0.0.1:8080 router_url=wss://router.example.com/tunnel
2026-11-22 04:47:09 [info] welcome        heartbeat_interval=15.0 server_id=1
```

Two refused handshakes while Traefik had no upstream, then reconnect and `welcome`. Nobody touched the inference
hosts.

## 9. Rolling back to an older build

A box pointing at `:dev` has no way *back*: every redeploy pulls whatever `dev` last pushed to GitHub, so
"the previous build" is not a thing you can name. `main` publishes the gated `latest` family and moves the
previous `latest` to `prevstable` before each new `main` build, so `:prevstable` names a known-good gated
build rather than an ungated one. A box that needs a fixed rollback handle should pin a `<family>-<sha>` tag
or use `:prevstable`.

The one thing to know before you start: the older image **refuses to boot** against a database the newer build
migrated, because its migration chain does not contain the stamped revision. Coolify reads that as a deploy
that fails and a container that restarts forever. So the schema step comes first, and it is a stamp, not a
`downgrade` — stamping rewrites the revision row and leaves every column the newer build added in place, so
nothing measured is lost, and coming forward again is just the normal upgrade.

The short version, with the reasoning and the failure modes in [`deployment.md`](deployment.md) §6:

1. **Back the database up**, from the running container. On the Coolify host, `docker ps` for the container
   this resource owns (Coolify's own resource page names it), then:

   ```bash
   docker exec <router-container> python -c \
     "import sqlite3; sqlite3.connect('/data/buncha_ai.db').backup(sqlite3.connect('/data/pre-rollback.db'))"
   ```

   Write down three other things while you are there: `GET /admin/api/v1/config`, the two signing secrets
   (`BUNCHA_AI_SESSION_SECRET`, `BUNCHA_AI_ENGINE_SECRET`) from the service's Environment Variables — they
   are **not in the volume** — and the revision the file carries:

   ```bash
   docker exec <router-container> python -c \
     "import sqlite3; print(sqlite3.connect('/data/buncha_ai.db').execute('select version_num from alembic_version').fetchall())"
   ```

   Checking the copy before relying on it is the next command, not a later one: `python -m scripts.backup_sqlite`
   run from the host does that dump, the check, and the preflight in one call, and verifies the file it wrote
   (#604).

2. **Stamp it to the older build's head** — still while the newer build is running:

   ```bash
   docker exec <router-container> alembic -c packages/router/alembic.ini stamp <older-head>
   ```

   For the previous `main` build that head is `f2c8a4e6b7d1`. Finish the next step before that container restarts: a
   restart of the *newer* build runs `upgrade head` and stamps the file forward again.

3. **Change the tag and deploy.** *Docker Compose Empty*: **Edit Compose File**, set
   `image: ghcr.io/OWNER/buncha-ai:prevstable-<sha>`, Deploy. *Docker Compose* from Git: change the tag in
   the repo and let the webhook pull it. Name the `<sha>` tag rather than `prevstable`, so a redeploy cannot
   quietly change which build you rolled back to — and not the stamp tag either: on this branch the stamp is
   the day the branch was cut, while the code in the image is `4dd15d8`'s.

4. **Read the logs.** One `schema_ahead_of_code` warning naming the extra columns, no `SchemaSkewError`, then
   `/healthz` and one proxied request per engine. The Settings page has fewer fields than before — that is the
   older build's own knob set. Anything you set on the newer build for a knob the older one does not have is
   still stored and inert, and it comes back into effect when you deploy forward; a knob whose **name** changed
   between the two builds does not carry back at all, so write that value down before you roll back.

---

**Next**, if inference servers are not on the Coolify host: they connect *out* to the panel and need no access
to any of this. That is [`tunnel-agent.md`](tunnel-agent.md).
