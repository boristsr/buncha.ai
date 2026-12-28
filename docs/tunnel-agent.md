# Connecting your own inference server

This guide is for someone who owns a machine running an inference engine and wants its models routable
through someone else's buncha.ai — without exposing the machine to the internet or having access to the
router's configuration. Everything runs on **your** host plus a few clicks in the router's web UI. To
operate the router itself, see [`deployment.md`](deployment.md).

A **tunnel** server is the shape for a machine behind NAT, a firewall, or otherwise not publicly
addressable: a small agent container makes one **outbound** WebSocket connection to the router, and
requests travel down it. No inbound port is opened and the router never dials you. If your engine is
already publicly reachable, use *direct* mode instead.

Placeholders: `router.example.com` is the router, `OWNER` is the GitHub account publishing the images,
and `gpu-box` is your server name.

## 1. Before you start

1. **An account on the router.** Ask the router's owner for an **invite code** (Users → *Invite codes* →
   *Create invite code*) to create your account immediately. Without one, signup depends on
   `allow_public_signup` and a new account waits for admin approval. Your account owns your server;
   only you can enable, rename, or re-credential it.
2. **An engine answering on your host.** Any OpenAI-compatible endpoint works (vLLM, LM Studio,
   llama.cpp server, Ollama `/v1`); the router detects the engine family itself. Check it is reachable
   from the host that will run the agent:

   ```bash
   curl -s http://127.0.0.1:8000/v1/models | head
   ```

   That port is your engine's, not the router's.
3. **Docker (or Podman)** and a way to pull the agent image (§2).

## 2. Get the agent image

The generated command pulls the router's `tunnel_image` setting, default
`ghcr.io/OWNER/buncha-ai-tunnel:latest`. While the project is closed, the package is **private** (#418):
an anonymous pull answers `unauthorized`.

Ask the router's owner to add your GitHub username to the **package**, not the repository: package page →
**Package settings** → *Manage access* → invite with role **Read**. That role allows pulling the image
without access to the source. Prefer this over borrowing someone's token — you mint your own and can be
removed independently.

Two things the owner needs to know:

- While a package **inherits** permissions from the linked repository, per-person access is unavailable;
  inheritance must be turned off first.
- Changing the permission source **overwrites existing permissions**, so it is a one-time decision.

This image was `buncha-ai-agent` until #941; a grant on that old package does not open the new one.

Create a **classic** personal access token with only `read:packages` (fine-grained tokens cannot
authorise a GHCR pull):

```bash
docker login ghcr.io -u <your-github-username>
docker pull ghcr.io/OWNER/buncha-ai-tunnel:latest
```

Package Read gives you the image, not the source. To build from a tag instead, ask for Read on the
repository and run:

```bash
git clone --depth 1 --branch vX.Y.Z <repository-url> && cd <repository>
docker build -f Dockerfile.tunnel -t ghcr.io/OWNER/buncha-ai-tunnel:vX.Y.Z .
```

## 3. Register your server

In the router's **Servers** page, expand *Register a server*:

| Field | Value |
| --- | --- |
| **Name** | A slug (`[A-Za-z0-9_.-]`) unique among live servers and usernames. Clients address your models as `<name>/<model>`, so choose a stable name. Blank lets the router generate one. |
| **Connection type** | **Tunnel** |
| **Engine URL** | The URL the **agent** dials on your machine, usually `http://127.0.0.1:8000`. The router only records it and puts it in the generated command. A loopback URL is rewritten to `host.docker.internal`; a same-host engine must listen on a bridge-reachable interface (`0.0.0.0` or docker0), or you use `--network host`. |
| **Max concurrent** | How many requests the engine may receive at once. The router refuses excess with `503`. `0` means no router-side limit (#697). |
| **Sharing** | Visible to you only, named people, or everyone. Only you can widen sharing. |

After creation the page shows the `tunnel_token` (`tun-…`) and a complete `docker run` command **once**.
Copy both now.

- The token cannot be read back. *Connect instructions* shows the command with
  `<PASTE_TUNNEL_TOKEN_FROM_CREATE>`, but the token itself comes only from creation or rotation, and
  rotation immediately drops the running agent.
- Check the image reference in the command before running it: it should be
  `ghcr.io/OWNER/buncha-ai-tunnel:<tag you can pull>`. `latest` is the default — the gated `main`
  line, which exists from the first push to `main` (#943). `stable` moves only with `v*` releases
  (#1187): pin it when you want the agent to change only when a release does. A `manifest unknown`
  error after a successful login means the tag was never published (#594) — and a package that
  started empty after a rename (#582, #941) carries no tags until its first publish.

## 4. Run the agent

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

- The command uses Docker's default **bridge** network. `--add-host=host.docker.internal:host-gateway`
  makes `host.docker.internal` resolve to your host on Linux as well as Docker Desktop. If your engine
  listens only on loopback, opt into host networking and keep the hardening flags:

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

  On macOS and Windows, `--network host` reaches the Linux VM's loopback, not your machine's; use the
  bridge command with `host.docker.internal` there. Measured on Docker Desktop 29.6.1 (#428):
  bridge + `127.0.0.1` fails with `Connection refused`; `--network host` + `127.0.0.1` also fails;
  bridge + `host.docker.internal` returns `200`.

- Hardening flags and resource caps are stamped into every generated command. The resource defaults
  come from `tunnel_memory_limit` and `tunnel_cpus` (Settings → *Tunnel command & deployment*).
- `TUNNEL_TOKEN` is visible to `docker inspect`, process arguments, and possibly
  `/proc/<pid>/environ`. Treat it as a credential and regenerate it if the host is shared.
- If the command starts with `ws://`, the router is not behind TLS and traffic is **unencrypted**. Set
  `public_url` to an `https://` address and serve the router over TLS.
- Wrong networking shows up on the router side: the agent connects and looks routable, then requests
  fail on the engine hop (§6).
- The image supports `linux/amd64` and `linux/arm64`. The container listens on no port.
- `--restart unless-stopped` keeps it running across reboots; the agent reconnects forever with backoff
  capped at 60 s. A router restart closes the link with code 1012 ("service restarted"); the agent
  reconnects and the router does not notify the operator (#703).

Watch the first start:

```bash
docker logs -f buncha-ai-tunnel
```

You should see `agent_start`, then `connected`, then `welcome` with a `server_id` confirming the token
belongs to the intended row.

**Upgrade guards (#1061).** Each `/tunnel` upgrade is charged to the router's unauthenticated
per-address rate bucket before token lookup; a valid token refunds that charge. Once a token resolves,
at most two sockets per server may wait for their `hello` at once (10-second window); a third gets a
`1013` close and a retry hint.

## 5. Check from the router

On the **Servers** page the card should show **online**, a model count above zero, and **routable**. A
new server may briefly be online with zero models while the health cycle (`health_check_interval_s`,
default 60 s) runs `GET /v1/models` through the tunnel; under a minute is normal.

The card also shows an **`agent <build>`** tag (#626) once the tunnel is up. The agent reads the build
stamp baked into its image and reports it in its connect frame, answering "did this host restart onto
the new image?". It is **reported, not verified**: the container operator controls the string, routing
never reads it, and it disappears when the tunnel drops. `agent unknown` means the image has no build
stamp (as with a plain `docker build -f Dockerfile.tunnel .`); published images always carry one.

Mint a client key on the **Keys** page and test:

```bash
curl -s -H "Authorization: Bearer sk-lr-…" https://router.example.com/v1/models
```

Address your machine explicitly as `<name>/<model>` when a request must land on your hardware.

## 6. Troubleshooting

| What you see | Likely cause | Fix |
| --- | --- | --- |
| `unauthorized` or `denied` while pulling | Not logged in, token lacks access, or token is fine-grained | `docker login ghcr.io -u <you>` with a classic `read:packages` token; confirm your name is on the package |
| `connected`, then drops with growing `reconnect_in_s` | Token wrong or rotated | Recreate the server, or ask the owner to rotate (`POST /servers/{id}/regenerate-token`) and rerun with the new token |
| `handshake_refused` with `token_may_need_regenerating: true`, retrying | Router refused the upgrade (401/403/404): token, not network | Recreate or rotate the token; the agent backs off rather than exiting (#960) |
| `proxy_error` in the agent log | Agent reached the router but not your engine | `ENGINE_URL` is what the agent dials; use `host.docker.internal` on bridge networking or `--network host` |
| Online, `model_count: 0`, not routable | Engine answers nothing at `/v1/models`, or first probe not run yet | `curl -s <ENGINE_URL>/v1/models` on the host, wait one health cycle, reload |
| Card has a second badge: `disabled`, `guard off`, `address off` | Routing was switched off by the owner or a guard | Ask the router operator; only your account can undo `disabled` |
| `503 queue_full` with `Retry-After` | Admission control while the engine is full | Honour `Retry-After`; ignoring it floods your own machine and records every refusal |

## 7. What the agent can see and do

Read this before pointing a machine at someone else's router.

- **No secrets stored, no ports opened.** The tunnel token is in the container environment (and on
  its command line, visible to `docker inspect`, process args, and possibly `/proc/<pid>/environ`).
  The agent stores no engine key; if the server row has one, the router relays it on each request.
- **It proxies whatever `ENGINE_URL` answers.** Anything reachable at that URL becomes reachable
  through your machine to the router's traffic. Point it at the inference endpoint only.
- **Only a path is dialled, never an address.** A frame carrying an absolute URL, authority,
  credentials, or a verb outside `GET POST PUT PATCH DELETE HEAD OPTIONS` is answered with
  `bad_request_frame` and never dialled (#960). `ENGINE_URL` is the only destination; the router sends
  engine paths, so this is a second gate. Malformed frames get `bad_frame` or `bad_request_frame`
  without taking down the tunnel. Answer bodies are framed in 4 MiB pieces.
- **Destination is fixed at deploy.** The agent reads `ENGINE_URL` once; the wire protocol has no frame
  to change it, and the `engine_url` the agent reports in `hello` is ignored by the router (logged
  redacted). Changing `engine_url` on the server row does not retarget a running agent — recreate the
  container instead.
- **Bounded work (#960).** Request bodies over **64 MiB** (`TUNNEL_MAX_REQUEST_BODY_BYTES`) are refused
  with `body_too_large`; more than **512** open requests (including those waiting on the engine) are
  refused with `too_many_requests`; a reused request id is refused with `bad_request_frame`.
- **It reports its build.** The agent sends the build stamp baked into its image (#626), shown on the
  server card. It is the host's own claim, not a router measurement, and nothing in routing reads it.
  An image built outside the publish workflow reports `unknown`. Build without a stamp to omit the tag.

## 8. Living with it

- **Pin the tag and check the card.** `latest` makes "which build is this host running" unanswerable
  from the router side. Pin a version and verify the **`agent <build>`** tag after restart (§5).
- **One server row, one machine, one connection.** The token is the credential for a row; re-running
  the same command on a second machine does not create a second server. A second connection with the
  same token replaces the first (#692): the older connection's in-flight requests fail with *"replaced
  by a newer connection"* and its socket closes with code 1000. The machine stays online through the
  swap (#960). Running two different machines on one token is a configuration error.
- **Upgrades are your side.** Pull the new tag and recreate the container. There is no local state to
  migrate — models, keys, and history live on the router.
- If your engine loads and unloads models under memory pressure, the router re-reads `/v1/models` on
  its health cycle and stops routing to models that disappear.
