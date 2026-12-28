# AGENTS.md — driving buncha.ai from an AI agent

This file points an AI agent at the right contract for **operating** the router over
its API (registering servers, keys, virtual models, settings). For *contributing to
the codebase* — editing the source, running the tests, adding a migration — see the
development guide: [`docs/development.md`](docs/development.md).

## Start here

1. **Machine-readable contract:** `GET /openapi.json` (Swagger at `/docs`, ReDoc at
   `/redoc`). The admin API advertises an HTTP **bearer** security scheme, so the
   schema itself tells you how to authenticate.
2. **Human guide:** [`docs/admin-api.md`](docs/admin-api.md) — auth, token bootstrap,
   the configure-a-live-server flow, and the full `/admin/api/v1` surface with `curl`
   examples.
3. **Proxy (client) surface:** [`docs/api.md`](docs/api.md) — the OpenAI-compatible
   `/v1` API that inference clients call (authenticated with client keys, not admin
   tokens).
4. **Routing current state:** [`docs/routing.md`](docs/routing.md) — what the routing, queueing and
   prioritisation *do today*, in the order a request travels them, plus the policy rules that are not
   tuning. Read it **before changing routing**, and read ticket #309's comments for the decision
   history behind those rules. A change that contradicts a logged decision is a reversal and needs the
   maintainer (the triage rule below); when behaviour moves, this file is rewritten in the same commit
   and #309 gets a log entry.
5. **Routing design intent — two files, one id set:**
   [`docs/routing-principles.md`](docs/routing-principles.md) is the ruled wording: 31 principles, one to
   three sentences each, each one ending with **Decides:** naming the edge case it settles. Quote it in a
   ticket or a design discussion; it is the shortest statement of what was ruled.
   [`docs/routing-spec.md`](docs/routing-spec.md) carries what each id is worth today — status
   (`implemented` / `partial` / `not built` / `contradicted` / `decision pending`), where the mechanism
   lives, and the proofs that check it: a simulated-fleet test in `tests/test_design_*.py` and a live-fleet
   check in `scripts/queue_guard.py`. The ids (`SPEC-Q1`–`Q5`, `SPEC-P1`–`P3`, `SPEC-M1`–`M4`, `SPEC-C1`,
   `SPEC-H1`–`H3`, `SPEC-F1`–`F4`, `SPEC-R1`–`R4`, `SPEC-S1`, `SPEC-E1`–`E5`) are shared by the principles,
   the corpus, the guard and `docs/routing.md` §11, so a red test, a guard verdict and a ticket all name the
   same rule (`tests/test_routing_spec_currency.py` enforces that). Not the current state: where these
   disagree about what happens, `docs/routing.md` wins.
6. **MCP (agent-native) surface:** [`docs/mcp.md`](docs/mcp.md) — an MCP server that wraps
   the admin API as agent tools, so an agent can configure a live server using only MCP
   tools and one admin token.
7. **Contributing to the code:** [`docs/development.md`](docs/development.md) — how to run
   the router and tests, the repo layout, the conventions the code enforces, and the
   model → migration → handler → template → test loop for adding a feature.
8. **Configure-a-server runbook (bundled skill):** [`.opencode/skills/buncha-ai-configure`](.opencode/skills/buncha-ai-configure/SKILL.md)
   — an OpenCode skill that walks an agent from a base URL + one admin token to a live,
   routable inference server. OpenCode auto-discovers it from `.opencode/skills/` for any
   agent working in this repo; load it explicitly with the `skill` tool (id
   `buncha-ai-configure`) or `@buncha-ai-configure`.
9. **UI screenshots and page-driving (bundled skill):** [`.opencode/skills/ui-screenshot`](.opencode/skills/ui-screenshot/SKILL.md)
   — Chromium from `mcr.microsoft.com/playwright:v1.52.0-noble` in an ephemeral container, so an agent
   can answer "what does this page look like" with a picture instead of prose: one card of the Settings
   page, a collapsed register form, the flash a Save produced, and the counts that prove a control is
   missing. Nothing is installed on the host and nothing survives the run; sign-in, the per-card
   locator, and the kill-by-PID pattern are in the skill. Load it with the `skill` tool (id
   `ui-screenshot`) or `@ui-screenshot`.
10. **Debugging a routing problem (bundled skill):** [`.opencode/skills/router-debug`](.opencode/skills/router-debug/SKILL.md)
    — the investigation order for a routing, capability or refusal problem on a live router: the
    maintainer's ruled first step (#735) is to check whether the problem happens on the **fully
    qualified model** or **only on the virtual model**, because that split says whether the fault is
    in the backing engine or in the virtual model layer; the skill then points at where the
    evidence lives (the requestlog's refusal reasons, `docs/routing.md` §4–§6, loadtest `probe`,
    `queue_guard`). Load it with the `skill` tool (id `router-debug`) or `@router-debug`.
11. **Load-test tooling:** [`scripts/loadtest/README.md`](scripts/loadtest/README.md) — `list` / `probe` /
   `random` / `stress` / `soak` / `batchsoak` / `features` / `reasoning` / `realtime` / `secprobe` against a
   live router, plus `streamprobe` (#434 — not load: three legs on one model that decide whether an
   engine family has earned the stream-to-upstream lever, and the evidence a family default is recorded
   against), `fake_engine` (a fixed-latency echo engine, so throughput and priority can be measured
   without a real backend) and `sim_engine` (#370: its fork, which loads and swaps resident models, scales
   prefill with prompt size, evicts under KV pressure, refuses `queue_full` with a drain hint, and starts N
   profiles from one `--fleet fleet.toml`): the full flag reference, recommended load profiles, how to read
   the reports and reconcile them with the requestlog, safe kill patterns, and a worked queue-stress
   example. Which mode to pick, and the rules that keep a run from damaging someone's fleet or this machine,
   are summarised in **Load testing a live fleet** below.
12. **Keeping the docs true:** [`docs/development.md` § Documentation currency](docs/development.md) and
   [`docs/development.md` § Releasing a version](docs/development.md) — agents are the majority authors of
   the docs in this repo, so this is your step, not a reviewer's. The derivable half is guarded
   (`tests/test_docs_currency.py`: routes, `/v1` surface, settings, MCP tools, entry points, the version
   number), so a change that moves a documented fact and does not update the doc fails the suite. Update the
   docs in the same commit as the change; run the docwriter on interface prose you rewrote; read only the
   prose your change affected.
13. **Terminology, ruled in both directions:** [`docs/terminology.md`](docs/terminology.md) — every
   non-English word this project writes is decided there once, with the rejected alternatives and the
   source for each ruling. `scripts/locale/terminology.py` parses it, so the guide and the tooling cannot
   drift. Use it **English → target** when you write a catalog entry, UI copy, or a translated document; use
   it **target → English** when you are given Chinese (or any ruled language) text — a user report, a forum
   post, a screenshot — and must log it as English project text, so the issue title names the thing the
   code and the UI already name (`会话保持命中率` → "pin hit rate", not "session keep rate"). Quote the
   reporter's own wording verbatim beside your rendering, never translate a backquoted literal, a refusal
   code, a model id or a credential, and never invent target-language wording for an English issue: English
   is the source of truth (#353). `python -m scripts.locale.terminology --print zh-Hans` prints the table.
14. **Peering with another router:** [`docs/peering.md`](docs/peering.md) — what stage 1 (#1177) builds
   and what it deliberately does not: identity is an ed25519 key rather than a claimed instance UUID
   (#129 §2.1), a peer is a relationship and not a server, the handle is a claim on the shared prefix
   namespace (#207), the door a peer's router dials is `/peering/v1` and carries the peering code rather
   than any bearer credential (#1177 §8), and every peer must answer at a plain HTTPS URL because NAT
   traversal is #1178's and scheduling honesty for a remote queue is #1179's. Read it before changing
   `peering/` or `admin/peering.py`.

## Intent, and where it lives

Two documents in the repo root hold the **original design** rather than the current state:
`ProjectRequirements.md` and `TechnicalPlan.md`. Both were last revised by the rename passes (#576,
#577), and both are worth reading for *why* the router is shaped as it is — but not for what it does
now. Read them as intent, and check anything they claim about behaviour against the documents that
describe the present.

* **`ProjectRequirements.md`** — the goal (a specialised reverse proxy, not a cluster), the routing and
  priority rules, the tech stack, and the *Future Requirements* that were designed for and not built
  (model pairing, complexity-based routing). Dated in places: it calls the Anthropic door a *future*
  goal (it shipped), describes priorities as low/medium/high (the ladder has a fourth, keyless rung,
  #208), and predates the leaderboard, Analytics, the routing blacklist and cost reporting.
* **`TechnicalPlan.md`** — the original architecture in numbered sections. Its tunnel, proxy and data
  model sections still read true; its routing sections predate the **fleet-wide queue** (#393),
  **conversation residency** (#439) and **queue displacement** (#513) — it does not mention any of the
  three, and those are now most of what routing is.

The **state** lives in `README.md` (the product surface), `docs/routing.md` (what routing does today, in
request order), `docs/routing-principles.md` with `docs/routing-spec.md` (the ruled wording, and each
rule's status and evidence), `docs/security.md`, `docs/settings.md` and `docs/api.md`. Where a root
document and a state document disagree about what happens, the state document wins; where a ruling on a
ticket supersedes a principle, the ruling wins over both — #309 is where that history is logged.

Use the root documents for two questions only: **was this capability designed for?** (their *Future
Requirements* and `TechnicalPlan.md` §15) and **does it slot into the abstraction the plan put there?**
A change that works around one of those layers is a reversal worth naming in review, not an
implementation detail.

## Two different APIs — do not confuse them

| Surface | Path | Auth | Purpose |
|---|---|---|---|
| Admin REST | `/admin/api/v1/...` | `Authorization: Bearer <admin token>` (or session cookie) | configure the router |
| Proxy | `/v1/...` | client key `sk-lr-…` (`Authorization: Bearer <key>`) | run inference |

## Configure a live server (shortest path)

```bash
BASE=http://localhost:8000
AUTH=(-H "Authorization: Bearer $ADMIN_TOKEN")

# who am I / is my token valid?
curl -s "${AUTH[@]}" "$BASE/admin/api/v1/me"

# create a tunnel server; capture the shown-once tunnel_token + docker_command
curl -s -X POST "${AUTH[@]}" -H "Content-Type: application/json" \
  "$BASE/admin/api/v1/servers" \
  -d '{"name":"gpu1","connect_mode":"tunnel","engine_url":"http://127.0.0.1:8000","max_concurrent":4}'

# run the returned docker_command on the inference host, then poll until routable
curl -s "${AUTH[@]}" "$BASE/admin/api/v1/servers/7"   # wait for "routable": true (model_count > 0)
```

Direct mode (`"connect_mode":"direct"`) is live immediately — the create runs a health
check that also discovers models. Tunnel mode needs the agent container to connect.

## Load testing a live fleet

`scripts/loadtest` speaks the **proxy** surface, so it needs a client key (`sk-lr-…`), never an admin
token; mint a throwaway one per run — `mint_key` only works on the machine holding the router's
database, so against a remote router use `POST /admin/api/v1/keys` (`priority: high`, key shown once).
Pick the mode by the question being asked, not by how hard you want to push:

| Question | Mode | Why |
|---|---|---|
| Does every advertised model answer on the right route? | `probe` | one request per model, sequential — a census, not load |
| How does the router admit, queue and fail over? | `stress` with `--concurrency` **above** the summed `max_concurrent` of the fleet | the refusals are the measurement: `503 queue_full` vs `504 queue_timeout`, `queue_events` |
| Is a warm fleet stable over time? | `soak --filter <family> --concurrency 4 --delay 0.5 --duration 3600` | steady-state drift: reconnects, late-run 5xx, `max_consecutive_failures` |
| Has this engine family earned the stream-to-upstream lever? | `streamprobe --server <name> --reps 3 --log-file <router log>` (#434) | not load: one prompt three ways — lever off, lever on, caller streaming — and a verdict on whether the text and the token counts survive reassembly. Needs the server **owner's** admin token (a non-owner may turn the lever off and not on), and the router at `debug` so the log proves the engine really streamed |
| Does a single-model-mode server survive real engine churn? | `batchsoak` (`--sticky-min 1 --sticky-max 100` for medium churn, `--fair-server` for equal offered load) | sticky same-model phases are the shape these engines want; a uniform `soak` over all their models spends the run cold-loading (`--delay` is the rate limiter, not a cosmetic pause) |
| Can a single-model fleet reach the 10–60 req/min band? | `batchsoak --pool-phase --phase-seconds 120 --burst-every 0` (#363) | per-worker stickiness offers N models at once, so a `single_model_mode` machine swaps on nearly every admission and caps near 5 req/min at any worker count; one resident model per shared phase keeps the model gate open and every slot busy. With `--admin-token`, `engine_model_changes` is the machine's side of the churn — the client's `model_switches` can read 0 over a ledger full of transitions |

- **Match client patience to the router's queue.** `--timeout` must stay **above**
  `queue_wait_timeout_s` (**default 600 s since #409**; the tooling's own `--timeout` 120 s and
  `--failfast-timeout` 70 s defaults were calibrated against the old 60 s ceiling, so a deep-wait run
  needs them raised explicitly) so an oversubscribed fleet produces the router's own
  `504 queue_timeout` — a measured admission decision, visible in `queue_events` — rather than the
  client hanging up mid-queue, which records a client-side `status 0` and leaves the server-side half
  burning engine time as an orphan. Sub-second `--timeout` is only for measuring client abandonment
  on purpose. `--failfast-timeout` follows the same rule.
- **Repeating a run:** `--seed N` (#250) fixes the draw sequence on the modes that pick models at
  random (`random`, `stress`, `soak`, `batchsoak`), so a report can be re-run and compared. Quote the
  number the header prints; `seed: none` means that report is not comparable with another. The default
  is unseeded so a soak samples the machine instead of replaying one draw.
- **A hand-rolled repro loop must honour the refusal it just got.** `scripts/loadtest` has
  `--retry-after-max`, `--failfast-after` and `--failfast-timeout` for this reason; a `curl`/`httpx` loop
  written against one server has none of them, and that is how 2026-11-04 produced **140,742 ledger rows in
  one hour** from one throwaway key (#338): a loop asking two models alternately every ~5 ms, against a
  machine that could not serve either. Every one of those refusals carried a `Retry-After` — #312's
  remaining load-failure window, then #32's backoff (#338's diagnosis) — and the loop ignored all 140,275 of
  them. So: sleep the hint, stop after N identical refusals for the same model, and revoke the key when the
  repro ends. Refusal rows are not free: the Analytics window fetches every row inside its window on a page
  load (274 ms for this instance's storm day against 0.1 ms for a quiet one), and that one hour is still
  24 % of this machine's ledger (#338 measured both).
- **Put load only on fleets you own.** `secprobe` (#195) is the exception: it needs no credential and sends
  GET and HEAD only, so it produces no queue pressure and no engine work — that is what lets the security
  pass run against a deployment you administer but have no reason to load. Its `--engine-addresses` pass
  (#289) does take an admin token, but only for two admin GETs and a local DNS lookup per stored host, so
  it still asks nothing of an engine. It is still a probe of that deployment's paths, so never run it
  against a server somebody else owns without their permission.
- **Kill a run by pattern, never by port**: `pkill -f 'scripts.loadtest'`. `lsof -ti:8000 | xargs kill`
  matches every process holding a socket on that port — including the agent harness testing the router,
  which is how two OpenCode servers were lost on 2026-10-16. Kill the router's `-sTCP:LISTEN` socket
  only, or target it by name/PID (see *Free port 8000 carefully* below).
- **Read the report against the requestlog**, not on its own: the client's failure buckets are transport
  vs refusal, and the ledger's per-refusal rows are the router's side of the same run. Full flag
  reference, worked queue-stress example and `fake_engine` are in
  [`scripts/loadtest/README.md`](scripts/loadtest/README.md).

## Rules an agent must respect

- **English is the repo and project's primary working language.** All agent reasoning, code and
  template comments, commit messages, ticket titles/comments, reports, and all **initial/primary
  documentation** are written in English. Other-language documentation and localisation (e.g.
  zh-Hans) are always **translated off the English source** — English text is the source of truth;
  translations are secondary, additive, and never replace or diverge from the English original.
  #353 makes that true of the UI mechanically: templates hold English message ids, each language is a
  catalog of them, and an entry nobody has translated renders the English id rather than a blank.
  **Which word to translate to is decided in [`docs/terminology.md`](docs/terminology.md), not per task** —
  and when you are working from target-language text rather than writing it, the same table answers the
  inverse question so the English you write names what the code names (item 13).
- **Log first, investigate after.** When the user asks to *log* an investigation ticket,
  create it in Gitea and **stop** — no reproduction, analysis, or code changes yet.
  Investigate and work the ticket only when the user explicitly asks to **work on** it (#158).
- **Secrets are shown once** (`tunnel_token`, `key`, `docker_command`, admin `token`).
  Capture them from the create response; they cannot be re-read.
- **Working files go in `secure_content/`, never in `/tmp` and never beside the code.** The repo
  root has a git-ignored directory `secure_content/` (keep it mode 700, its files 0600) for the
  things an agent otherwise leaves lying around: the admin token it minted against the live instance,
  the helper that re-signs it in, repro scripts, notes, screenshots. `/tmp` is wiped by every system
  reboot — it has cost the agent its admin token twice — and anything else an agent writes either
  dirties `git status`, where the next `git add -A` commits it, or hides a secret in a place the
  repo's ignore rules were never written to cover. Name what you put there, and never print the
  contents into a reply, a ticket comment, or a commit message.
- **Ownership is enforced** (owner-or-admin) on every object; an admin acting on someone else's
  server may **narrow** sharing but never widen it (#141). A normal-user token is
  already blocked from users/settings/invites — use a dedicated operator account for
  least privilege. **No surface mints a token as another account** (#822): every mint route
  refuses a `user_id` that is not the caller's own, admins included. The operator pattern is
  that the operator account signs in, mints its **own** time-boxed token (`expires_in_days`) on
  its Tokens page (or via `POST /tokens` with its own session), and hands it over out of band.
  Admins keep see-and-revoke over every account's tokens — visibility, never proxy.
- **Names** (server/username/profile) are slugs `[A-Za-z0-9_.-]`, unique among active
  entries **case-insensitively** (#677): `GPU1` and `gpu1` are one name, so a second account
  cannot shadow an existing one by spelling it differently. The stored spelling is what the
  operator typed — it is the prefix of every public model id on that server — and only
  matching folds.
- **Bulk setup:** `POST /admin/api/v1/config` is additive/idempotent (never deletes);
  prefer it over many single calls for declarative configuration. Both config routes are
  **admin-only** (an operator token gets 403), and a tunnel server they create returns counters
  only — never its token — so start that server's agent with `POST /servers/{id}/regenerate-token`.
- **Errors** on the admin API are `{"detail": "..."}` (FastAPI), not the OpenAI envelope.
- **Free port 8000 carefully.** Never "clear" the port with a bare `lsof -ti:8000 | xargs kill`:
  `lsof -ti:<port>` matches *every* process with a socket on that port, and the OpenCode server
  itself is one — its agent testing (`curl http://127.0.0.1:8000/...`, fetch keep-alives) leaves
  the OpenCode process holding a client connection to the router, so the kill takes OpenCode
  down with the router (this killed two OpenCode servers on 2026-10-16). Kill only the listener
  — `lsof -ti:8000 -sTCP:LISTEN | xargs -r kill` — or target the process by name
  (`pkill -f 'buncha-ai'`) / PID instead. Same discipline applies to any port OpenCode is
  testing in this machine.
- **A live instance serves the templates on disk, not the ones it started with.** Jinja re-reads a
  template whose file changed (`admin/web.py:182`, `FileSystemLoader` with `follow_changes`), so editing
  `templates/*.html` while a router is running makes that process render new markup with the globals its
  own older `render()` supplies — `UndefinedError` on every page that extends `base.html`, while `/v1`
  and the admin REST API keep answering, so a quick `curl` to either looks healthy. Restart the listener
  (kill the `-sTCP:LISTEN` socket, start it again the way it was started) when you move code or
  templates the instance is serving, and say so rather than leaving someone's panel on `500`: this took
  the live instance's UI down for 3 h 43 m during #353 (#380).

### Triage: what may be scheduled without approval (#295)

The maintainer set this rule for unattended batches on 2026-10-31, after being asked to approve tickets
the agent had logged itself. It is scheduling discipline, not authority: everything above still binds.

- **Self-logged tracking tickets need no approval.** A ticket written from a finding, a doc
  contradiction, or a measured behaviour the code does not match is scheduled and executed without
  asking. Waiting for an approval nobody needs to give is the stall this rule removes.
- **Two things do need the maintainer:** a change that **reverses or relaxes a recorded decision**,
  and a **steering question** — a policy choice with more than one defensible answer, where picking
  one silently would be guessing.
- **How to tell which it is:** grep the ticket for steering language before scheduling rather than
  assuming. When a ticket contains both a workable half and a steering half, split the steering half
  into its own `decision` ticket and put the scope note on the original — that is what
  #276 → #288 and #277 → #289 did.
- **The `decision` label is the signal**, and the one place a maintainer has to read to find what
  waits on them. Nothing else on a ticket means "waiting on you".
- **Approval given is recorded, not assumed.** Where a maintainer answers in chat rather than on the
  ticket, the answer is posted as a ticket comment before the ticket moves — the pattern used for
  #244 (7459), #219 (7480), #208 (7484), #250 (7604) and #106 (7618).

An agent still may not reverse a recorded decision, and still may not act on a ticket whose answer
has not arrived. The `decision` label's meaning, the ownership and secrets rules, one-ticket-per-commit,
and the "log first, investigate after" rule (#158) are untouched by this subsection.

### Working the queue to completion (#737)

The maintainer's rule of 2026-12-11, verbatim: *"Keep working through tickets in the milestone until all
tickets are done, or you are blocked and need answers or reviews."* It is working discipline, not
authority — everything above still binds on every ticket you work.

- **One ticket finished is not a stopping point.** Take the next ticket, implement it, and keep going.
  Do not pause to ask whether to continue; asking is what this rule removes.
- **Two things stop you.** A ticket whose answer has not arrived — the `decision` label is that signal —
  and a step only the maintainer can take: a deploy, a merge, a milestone assignment, a live window on
  someone's fleet, a review of shipped work.
- **A blocked ticket says so in a comment** — what it waits for, who acts, what clears it — and then you
  move to the next one. Blocked is a comment, not a label (`docs/development.md` § Working with tickets).
- **Which queue.** Issues carrying a milestone are that milestone's queue, and putting an issue on one is
  the maintainer's act (#337: that is what adds `development-approved`). When no milestone covers the
  current work, the queue is this repo's open issues that the rules above let you schedule — not
  `decision`, not `future-idea`, not blocked — and when that set is empty you report the state rather
  than inventing work.

## Writing back to the maintainer

The reader of a reply is the project's maintainer, not another agent. They know the product well, but
they do not carry every ticket number in their head, and they often read replies on a tablet.

- **Say what a ticket is.** A ticket referenced in a reply that has not come up in this conversation
  gets one sentence of context: what it asks for, and where it stands (open, approved, worked, shipped
  in which commit). The same applies to a ticket comment or a commit you quote — say what it was about,
  not only its number. Never write `like #144's semantics (comment 5212, c49537d)` with no explanation.
- **Plain words before jargon.** Lead with what happened in ordinary sentences. Internal vocabulary —
  EWMA, warm gate, refusal row, door, overlay, eligibility — either stays out of the reply or is
  explained once on first use. Precise technical wording belongs in the ticket body and the code
  comments, not in the chat summary.
- **One idea per line.** Give the outcome and the consequence first, then what is blocked and who has
  to decide what. A dense paragraph that compresses five ideas into one line is worse than five lines.
- **Report state, not history.** Answer "what is done, what is blocked, what needs a decision" rather
  than giving a chronological account of how you got there.

```text
Don't write:  the round-trip mis-attributed to #144 (origin #207 comment 5212, landed c49537d)
Do write:     I filed #213 for this. #144 was a different change — it added the Notifications
              section to the Settings page — so the config export gap needed its own ticket.
```

## Testing

- **Never ask whether to add tests — add them.** When a change needs a test, or a fix lands without one,
  write the test in the same commit and say what it covers. Do not put "should I add a test?" to a ticket
  or to the maintainer. The only time to ask about a test is when it would need a decision the repo has
  not made (a policy choice, not a check).
- **Long-running tests go in the long set, never blocking the short one.** A test that takes more than
  about a second, or that waits on a real clock — a residency hold, a queue timeout, a backoff window, a
  soak — gets the `slow` marker (`pytest.mark.slow`) so `make test-quick` (`-m "not slow"`) stays the
  inner loop and the long set (`-m slow`) still runs it. Never drop a slow check from the long set to make
  the quick set faster, and never leave a slow test in the quick set.

The "reproduce once, run the relevant test exactly once" rule is in **Fixing a bug** below.

## Tickets and commits

- **At most 1 ticket per commit.** A commit implements or advances exactly one ticket and names
  it in the message (e.g. `fix(routing): ... (#132)`). Never carry changes for a second ticket
  in the same commit.
- **A ticket may have multiple commits.** Big fixes are a series of self-contained commits that
  all reference the same ticket — each one reviewable on its own.
- **Do not cluster tickets into large bundled commits.** Even when several fixes come out of one
  run or touch the same files, split them: one commit per ticket.

## Fixing a bug

When fixing a bug: reproduce once, apply the fix, run the relevant test **exactly once** to
confirm, then stop and report what you changed and the test result. Do not run repeated tests,
re-run passing tests, or verify further unless the test fails. If everything passes, you can
continue. If you think more testing is needed, mark the ticket with the labels **`done`** and
**`needs-more-testing`**, and leave the ticket open.
