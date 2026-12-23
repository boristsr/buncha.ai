# Connecting your own inference server

Who this is for: you own a machine with an engine running on it, and you want its models to be
routable through somebody's buncha.ai — without exposing your machine to the internet and without
having any access to that router's own configuration.

Everything here runs on **your** host, plus a few clicks on the router's web UI. Nothing needs a shell
on the router. If you operate the router itself, you want
[`deployment.md`](deployment.md) instead.

A **tunnel** server is the shape used when your machine is behind a firewall, NAT, or simply not
publicly addressable: a small agent container on your host makes one **outbound** WebSocket
connection to the router, and every inference request arrives down that connection. No inbound port is
opened, and the router never dials your machine. If your engine is already publicly reachable, you do
not need any of this — the router dials it directly; that is *direct* mode.

All names below are placeholders: `router.example.com` is the router, `OWNER` is the GitHub account
that publishes the images, and `gpu-box` is your server's name.

---

## 1. Before you start

Three things have to exist, and none of them is on your machine:

1. **An account on the router.** The router's owner gives you an **invite code** (Users page →
   *Invite codes* → *Create invite code*); with one, sign-up creates your account immediately. Without
   one, whether you can sign up at all depends on the router's `allow_public_signup` setting, and a
   signup so made waits for an admin to approve it. Your account is what owns your server: an owner can
   enable, rename and re-credential their own server, and nobody else can.
2. **An engine answering on your host.** Any OpenAI-compatible endpoint works — vLLM, LM Studio,
   llama.cpp's server, Ollama's `/v1` — and the router fingerprints the family itself, so you do not
   declare it. Check it answers from the same machine you will run the agent on:

   ```bash
   curl -s http://127.0.0.1:8000/v1/models | head
   ```

   That port belongs to your engine and has nothing to do with the router, which also happens to listen
   on 8000.
3. **A way to pull the agent image** (§2), plus Docker (or Podman) on the host.

---

## 2. Getting the agent image (once per person)

The command in §4 pulls whatever the router's `tunnel_image` setting holds — the shipped default is
`ghcr.io/OWNER/buncha-ai-tunnel:latest`. While the project is closed, that
package is **private** (#418), so an anonymous pull answers `unauthorized` — which looks like a broken
image rather than what it is: the host has not proven who it is.

**Ask the router's owner to add your GitHub username to the *package*, not the repository.** GitHub
lets a package owned by a personal account be shared person-by-person: package page → **Package
settings** → *Manage access* → invite, with the role **Read**, which means exactly "can download the
package". That is all a pull needs, and it does not require access to the repository. Prefer this over
being handed someone else's token: you mint your own, and removing you removes only you.

The grant is on **one package**, so an image rename means asking again: this image was
`buncha-ai-agent` until #941, and a grant made on that package does not open
`buncha-ai-tunnel`. A pull of a package nobody shared with you answers `unauthorized`, which is the
same message as a token that cannot authorise a pull — check which package the name is on first.

Two things the owner has to know to do this, so say them when you ask:

* While a package **inherits** its permissions from the linked repository, person-by-person access is
  not offered — inheritance has to be turned off in that same settings page first.
* Changing how a package gets its permissions **overwrites the permissions it already had**, so it is a
  one-shot decision, not a setting to fiddle with.

Then create your own token and use it:

1. GitHub → Settings → Developer settings → **Personal access tokens → Tokens (classic)** →
   *Generate new token*, with **only** the `read:packages` scope and an expiry you mean.
   It must be a **classic** token. A **fine-grained** token cannot authorise a GHCR pull — its
   permission list has no packages entry that does — which surprises everyone, because fine-grained is
   the correct answer for almost everything else on GitHub.
2. Log in. Paste the token at the prompt rather than putting it on the command line, where it lands in
   your shell history:

   ```bash
   docker login ghcr.io -u <your-github-username>
   docker pull ghcr.io/OWNER/buncha-ai-tunnel:latest   # proves the grant works
   ```

One honest caveat while the repository is private: **package Read is the image, not the source.** You
can run what you were given, but you cannot read or rebuild it. If you want that, ask the owner for
Read on the *repository* as well and build from the tag you want:

```bash
git clone --depth 1 --branch vX.Y.Z <repository-url> && cd <repository>
docker build -f Dockerfile.tunnel -t ghcr.io/OWNER/buncha-ai-tunnel:vX.Y.Z .
```

---

## 3. Register your server on the router

Open the router's **Servers** page and expand *Register a server*.

| Field | What to put, and why it matters |
| --- | --- |
| **Name** | A slug — `[A-Za-z0-9_.-]` only — unique among live servers and usernames. This is not decoration: clients address your models as **`<name>/<model>`**, so the name is part of whatever you put in a client config. Leave it blank and the router invents one. |
| **Connection type** | **Tunnel.** |
| **Engine URL** | The URL the **agent** will dial on *your* machine — usually `http://127.0.0.1:8000`. The router never dials it; it only records it and prints it into the command you are about to run. A loopback URL (`127.0.0.1` / `localhost` / `::1`) is rewritten to `host.docker.internal` in the generated command so the bridge-networked container reaches your host; a same-host engine must therefore listen on a bridge-reachable interface (`0.0.0.0` or the docker0 address), or you opt into `--network host` (§4). |
| **Max concurrent** | How many requests your engine should be given at once. Start under what it can truly handle; the router admits no more than this and refuses the rest with `503`. **`0` means the router sets no limit at all** (#697) — it admits whatever the engine answers for, so the provider's own ceiling (deepseek's 2500 is the example this rule came from) is left to the provider rather than guessed here. |
| Sharing | Whether your server is visible to nobody but you, to named people, or to everyone. Narrowing is always allowed; only you can widen it. |

After creating, the page shows two things **once**: the `tunnel_token` (`tun-…`) and a complete
`docker run` command. **Copy them now.**

* The token cannot be read back, ever. The command can be seen again — *connect instructions* returns
  it with the token replaced by `<PASTE_TUNNEL_TOKEN_FROM_CREATE>` — but the token itself comes only
  from creation, or from rotating it, and rotating immediately drops the running agent.
* **Check the image in that command before pasting it anywhere.** The router prints whatever its
  `tunnel_image` setting holds at the time you ask, and an instance that has not been upgraded since that
  default changed prints a reference that cannot resolve. It should read
  `ghcr.io/OWNER/buncha-ai-tunnel:<something you can pull>`. `latest` is the shipped default, and it is a
  real tag only once a release has published one: a `v*` tag is what publishes `latest`, and the renamed
  packages started empty because GHCR has no rename (#582, and again for this image under #941), so until
  the first release under this name
  they carry `dev` and `dev-<sha>` only, and `latest` answers `manifest unknown` **after** a successful
  registry login — which reads as a broken image rather than as a tag that was never published (#594).
  Before that release, use `:dev`. Edit only that string; nothing else in the command changes.

---

## 4. Run the agent on your inference host

```bash
# WARNING: TUNNEL_TOKEN is passed on the docker command line: it stays in shell history,
# process args, docker inspect and /proc/<pid>/environ. Regenerate it if this host is shared.
docker run -d --name buncha-ai-tunnel --restart unless-stopped \
  --read-only --tmpfs /tmp \
  --cap-drop=ALL --security-opt=no-new-privileges --pids-limit=64 \
  -m 1g --cpus 1.0 \
  --add-host=host.docker.internal:host-gateway \
  -e ROUTER_URL="wss://router.example.com/tunnel" \
  -e TUNNEL_TOKEN="tun-…" \
  -e ENGINE_URL="http://host.docker.internal:8000" \
  ghcr.io/OWNER/buncha-ai-tunnel:latest
```

* The command runs on Docker's default **bridge** network, not host networking. A loopback `ENGINE_URL`
  (`127.0.0.1` / `localhost` / `::1`) is rewritten to `host.docker.internal`, and
  `--add-host=host.docker.internal:host-gateway` makes that name resolve to your host on Linux as well as
  Docker Desktop. A same-host engine must listen on a bridge-reachable interface (`0.0.0.0` or the docker0
  address). If your engine only listens on loopback, opt into host networking and keep the hardening flags:

  ```bash
  docker run -d --name buncha-ai-tunnel --restart unless-stopped \
    --network host \
    --read-only --tmpfs /tmp \
    --cap-drop=ALL --security-opt=no-new-privileges --pids-limit=64 \
    -m 1g --cpus 1.0 \
    -e ROUTER_URL="wss://router.example.com/tunnel" \
    -e TUNNEL_TOKEN="tun-…" \
    -e ENGINE_URL="http://127.0.0.1:8000" \
    ghcr.io/OWNER/buncha-ai-tunnel:latest
  ```

  The bridge default matters most on macOS and Windows: `--network host` there reaches the Linux VM's
  loopback, not your machine's, so `127.0.0.1` inside the container fails. Measured on a Mac with Docker
  Desktop 29.6.1 (linuxkit 6.12.76) against an engine on macOS loopback (#428):

  | Run | Result |
  | --- | --- |
  | bridge network, `http://127.0.0.1:1235/v1/models` | `Connection refused` |
  | `--network host`, `http://127.0.0.1:1235/v1/models` | `Connection refused` — host networking reaches the **VM's** loopback, not yours |
  | bridge network, `http://host.docker.internal:1235/v1/models` | `200`, model list returned |

* The hardening flags (`--read-only --tmpfs /tmp --cap-drop=ALL --security-opt=no-new-privileges
  --pids-limit=64`) and resource caps (`-m`, `--cpus`) are stamped into every generated command. The
  defaults come from the router's `tunnel_memory_limit` and `tunnel_cpus` settings, so an operator can
  raise them on the Settings page (*Tunnel command & deployment*).
* `-e TUNNEL_TOKEN` stays on the command line, so the token is visible in shell history, process args,
  `docker inspect` and `/proc/<pid>/environ` to anyone who can inspect this host. Treat it like a
  credential: regenerate it from the Servers page if the host is shared, and never commit it.
* If the generated command starts with `ws://`, the router is not behind TLS: the tunnel token crosses
  the network unencrypted. Set `public_url` to an `https://` address and serve the router over TLS.
* The symptom of getting the network wrong is on the router's own side: the agent connects, registers and
  looks routable, and then every request to it fails on the engine hop (§6), because the failure is one
  hop *after* the tunnel.

* The image is built for both `linux/amd64` and `linux/arm64`, so an Apple Silicon or ARM box pulls the
  right one without being told.
* Nothing listens. The container opens no port and accepts no connections.
* `--restart unless-stopped` is what makes it survive a reboot; the agent does the rest of the resilience
  itself, reconnecting forever with backoff capped at 60 s.
* A router restart looks like a dropped link with close code 1012 ("service restarted"), and the agent
  simply reconnects. The router records that as its own event and does not notify the operator about it
  (#703) — restarting the router is not a machine going away, and one message per tunnel server per
  deploy is not information.

Watch it once, immediately:

```bash
docker logs -f buncha-ai-tunnel
```

What you want to see, in order: `agent_start`, then `connected`, then `welcome` carrying a
`server_id`. A `welcome` is the router telling your agent which server row it authenticated to, so it
also proves the token belongs to the row you meant.

**Upgrade guards (#1061).** Every `/tunnel` upgrade is charged to the router's unauthenticated
per-address rate bucket *before* the token lookup; a tunnel token that resolves refunds that charge,
so a legitimate reconnecting agent is not throttled for its address while an anonymous flood is. Once
a token resolves, at most two sockets per server row may be waiting for their `hello` at once (the
10-second hello window is unchanged); a third is refused with a `1013` close and a retry hint.

---

## 5. Check it from the router's side

On the **Servers** page your card should read **online**, with a model count above zero and
**routable**. A brand-new server can be online with no models for a moment: the router learns the model
list on its health cycle (`health_check_interval_s`, 60 s by default) and that probe *is* discovery,
because the probe is `GET /v1/models` through the tunnel. Under a minute is normal; several minutes is
not, and §6 is where to look.

Once the tunnel is up the card also carries an **`agent <build>`** tag (#626). That is your container's
own account of itself: the agent reads the build stamp its image was baked with and puts it in its connect
frame, so the tag answers "did this host actually restart onto the new image" — the question that has no
other answer from a machine you have no shell on. Two things about it are worth knowing before you trust
it. It is **reported, not verified**: whoever runs the container controls that string, so nothing about
routing reads it, and the tag is there for you to see rather than for the router to act on. And it appears
only while the tunnel is up: an agent that stopped connecting shows no tag, rather than the build it
reported last. A tag reading `agent unknown` means the image carries no build stamp, which is what a plain
`docker build -f Dockerfile.tunnel .` gives you — the published images always carry one (§8).

To use it: mint a client key on the **Keys** page, then list what your key can see —

```bash
curl -s -H "Authorization: Bearer sk-lr-…" https://router.example.com/v1/models
```

— and address your machine specifically as `<name>/<model>` when you want to be sure a request lands on
your hardware rather than on whatever else can serve that model.

---

## 6. When it does not come up

| What you see | What it is | What to do |
| --- | --- | --- |
| `unauthorized` or `denied` while pulling | Not logged in, the token cannot see the package, or the token is fine-grained | `docker login ghcr.io -u <you>` with a **classic** `read:packages` token; have the owner confirm your name is on the package's access list |
| The agent logs `connected`, then drops, and repeats with a growing `reconnect_in_s` | The token is wrong or has been rotated | Re-create the server, or have the owner rotate the token (`POST /servers/{id}/regenerate-token`, owner-only) and re-run with the new one. Note this drops the running agent as its whole point |
| The agent logs `handshake_refused` with `token_may_need_regenerating: true` and keeps retrying | The router refused the upgrade itself — 401/403/404, which is the token, not the network | Re-create the server, or have the owner rotate the token (`POST /servers/{id}/regenerate-token`, owner-only) and re-run with the new one. The agent backs off instead of exiting, so a container restarted by `--restart unless-stopped` does not hammer a router that will keep refusing it (#960) |
| `proxy_error` in the agent's log | The agent reached the router but cannot reach your engine | `ENGINE_URL` is the address *the agent dials*. On a bridge network that cannot be `127.0.0.1`; use `host.docker.internal` or opt into `--network host`; see §4 |
| Online, `model_count: 0`, not routable | Your engine answers nothing at `/v1/models`, or the first probe has not run yet | `curl -s <ENGINE_URL>/v1/models` on the host; then wait one health cycle and reload |
| The card reads online but carries a second badge — `disabled`, `guard off`, `address off` | Someone switched routing off, or a guard decided | Those are deliberate verdicts, not bugs: ask whoever operates the router. `disabled` in particular is an owner's switch and only your own account can flip it back |
| Requests to your model answer `503 queue_full`, with a `Retry-After` header | Normal admission control while your engine is full | Honour the header. A loop that ignores it is not load, it is an attack on your own machine, and the router will record every one of those refusals |

---

## 7. What the agent can see

Worth reading before you point a machine at somebody else's router.

* **It stores no secrets and listens on nothing.** The tunnel token is in the container's environment
  (and on its command line, so it is visible to `docker inspect`, process args and, on some hosts,
  `/proc/<pid>/environ`); there is no engine key in the agent at all — if the server row carries an
  engine key, the router relays it on each request.
* **It proxies whatever `ENGINE_URL` answers.** That is the job, and it is the whole blast radius:
  anything reachable from your host at that URL becomes reachable *through your machine* to the router's
  traffic. Point it at the inference endpoint. If `ENGINE_URL` names an admin console, a model store, or
  a host with other services on it, those are now in scope for whoever the router serves.
* **It proxies only a path on your engine, never an address someone names.** A frame that asks for
  `http://169.254.169.254/latest/meta-data/` — or any absolute URL, an authority, credentials, or a verb
  outside `GET POST PUT PATCH DELETE HEAD OPTIONS` — is answered with `bad_request_frame` and never dialled
  (#960). `ENGINE_URL` is the only destination this client will reach: an absolute path would have replaced
  it, and httpx permits exactly that. The router sends engine paths today, so this is the second gate, not
  the first — the same reasoning that makes the agent strip cookies (#950). A malformed frame is answered
  the same way rather than raised: an exception in the receive loop would end the tunnel and fail every
  other request riding on it. Answer bodies are framed in 4 MiB pieces so an oversized answer cannot push a
  frame past the size limit the connection is read with and take the whole tunnel down with it.
* **The destination is fixed at deploy.** The agent reads `ENGINE_URL` once from its runtime
  environment; the tunnel wire protocol carries no frame that changes a destination, and the
  `engine_url` the agent reports in its `hello` is never obeyed by the router (it is logged redacted
  for display only). Changing a server row's `engine_url` on the router therefore cannot retarget a
  running agent — changing where the agent dials means recreating the container. Any future
  server-driven retargeting must reopen this ruling (#993).
* **It holds only so much, and says so.** A request body past **64 MiB** (`TUNNEL_MAX_REQUEST_BODY_BYTES`,
  if you want a different ceiling) is refused with `body_too_large` and dropped rather than handed to your
  engine in pieces, and more than **512** open requests at once is refused with `too_many_requests`
  (#960). Open means held, which includes the requests whose body has already arrived and are waiting on
  your engine: counting only the ones still accumulating would let a hung engine grow this container with
  work that had already started. Nothing asked before any of that: the accumulation used to have no
  ceiling at all, so a peer on the router's side of the wire could grow this container's memory with
  frames alone. One id is one request: a `req` that reuses an id this connection is still holding — a body
  on its way, or an answer on its way — is refused with `bad_request_frame` rather than opening a second
  request wearing the first one's number (#960). A frame that is not JSON, is JSON but not an object, or names a request with something
  other than an integer — including a `req` or `cancel` whose id is a list, which used to raise — is
  answered with `bad_frame` or `bad_request_frame`, the same refuse-and-stay-up rule, because a raise here
  is what took the whole tunnel down.
* **It tells the router which build it is.** On connect the agent sends the build stamp baked into its
  image (#626), and the router shows it on the server card. It is your host's own claim, not the router's
  measurement: nothing about routing or admission reads it, and an agent built outside the publish workflow
  reports `unknown` rather than guessing. If you would rather that line not be published, build an image
  that bakes no stamp — the tag disappears, and nothing else about the tunnel changes.

---

## 8. Living with it

* **Pin the tag, and check the card.** `latest` makes "which build is this host running" unanswerable
  from the router's side, and you have no shell on the router to ask. Name a version in the command, then
  read the **`agent <build>`** tag after the restart (§5). It is the one read that separates a host that
  restarted onto the new image from one still running the old container — which is the failure an upgrade
  on a machine you do not administer actually has.
* **One server row, one machine, one connection.** The token *is* the credential for a row; re-running
  the same command on a second machine does not add a second server. A server holds **one connection at
  a time**: when a second tunnel presents the same token, the **newer connection replaces the older
  one** (#692's ruling) — the replaced connection's in-flight requests fail with *"replaced by a newer
  connection"* and its socket closes with code 1000. That is what makes a reconnect clean: an agent
  restarting, or a recreated container taking over, gets the row without waiting for the old connection
  to time out. The machine stays **online** through the swap: the retired link used to also write its row
  offline, fail everything parked in that server's queue, drop its conversation pins and close the
  outbound client the new link was already using, so one agent restarting cost that machine every request
  in its queue; the handler now checks whether a newer link holds the row before making that call
  (#960). The failure mode the rule accepts is named: two *different* machines sharing one token is
  a config error, and the older machine's in-flight work fails as a result — fix it at the source, one
  token per machine.
* **Upgrades are your side.** Pull the new tag and recreate the container; there is no state to migrate,
  because the models, keys and history all live on the router.
* If your engine loads and unloads models under memory pressure, that is fine and expected — the router
  re-reads `/v1/models` on its health cycle and stops routing to what has gone.
