# API surface

What the router's `/v1` API implements, what it deliberately does not, and what happens when
the engine behind a model does not implement an endpoint. This is the contract clients rely
on; the routing behaviour it describes is enforced by `tests/test_api_surface.py`.

The router is a **proxy**, not an engine. It implements the OpenAI request surface — routing,
auth, queuing, failover, streaming, body handling — and forwards the actual inference to
whichever engine you have registered. An endpoint being listed here means the router accepts
it and knows how to route it; whether a request succeeds still depends on the engine.

This document covers the **client** (`/v1`) surface inference callers hit. To configure the
router itself — register servers, keys, virtual models, settings, including from an AI agent —
see the admin REST API guide, [`docs/admin-api.md`](admin-api.md).

---

## 1. Supported endpoints

| Endpoint | Body | Notes |
|---|---|---|
| `POST /v1/chat/completions` | JSON | Streaming and non-streaming. |
| `POST /v1/completions` | JSON | Legacy text completions. |
| `POST /v1/embeddings` | JSON | |
| `POST /v1/responses` | JSON | Responses API, including `previous_response_id` chains (§6.8). |
| `GET /v1/responses/{id}` | — | Retrieve. Routed to the server that produced the response. |
| `DELETE /v1/responses/{id}` | — | Delete. Also drops the router's routing record for that id. |
| `POST /v1/responses/{id}/cancel` | — | Cancel a background response. |
| `POST /v1/responses/compact` | JSON | Compaction; a `previous_response_id` pins it to the owning server. |
| `GET /v1/models` | — | Namespaced catalog: `server/model` and `username/profile`. Models blocked by a server's availability control (#99) are not listed. Every entry carries `capabilities` and `context_length` for the door being served (#64) and the engine's own `architecture` modality lists (#800); an OpenAI-shaped entry also carries `reasoning_levels`, the thinking levels this id takes (#1031) — §5. A profile's entry says what every member offers — §4, §10. An `anthropic-version` header selects the Anthropic-shaped listing — §10. The admin Model Browser's *Requestable now* list is the same read for the account it is viewing (#238), so an id copied off that page is an id this route lists. Under `allow_anonymous_access` (#208) a keyless caller gets the narrowest answer that read can give: the models of servers shared with everyone, and no profiles. |
| `GET /v1/models/{model}` | — | Retrieve one model. Answered from the router's catalog, not proxied, and on the caller's **door**: an `anthropic-version` header gives the Anthropic shape and Anthropic-eligible candidacy only (#192, #64) — §10. Engine-reported fields ride through; `capabilities`, `context_length`, `architecture` and `reasoning_levels` are written by the same read the listing uses, so the two never disagree (#800, #1031). |
| `POST /v1/images/generations` | JSON | |
| `POST /v1/images/variations` | JSON | |
| `POST /v1/images/edits` | multipart | File part forwarded byte-for-byte. |
| `POST /v1/audio/speech` | JSON | JSON in, audio out; the response body is not touched. |
| `POST /v1/audio/transcriptions` | multipart | |
| `POST /v1/audio/translations` | multipart | |
| `POST /v1/moderations` | JSON | `model` optional — see §4. |
| `POST /v1/systemone` | JSON | Structured decisions, TypeSafe shape (#913): one `state` plus a keyed `questions` map of `choice` / `noul` / `score` reads, answered in parallel over the one prefilled state with a probability per option, a confidence and `diagnostics`. Non-generative — there is no prose to parse. The body is forwarded as sent; `model` is required so the request can be routed. |
| `POST /v1/decisions` | JSON | The same capability on OpenAI's Decisions shape (#913): a *list* of questions, each with a `name` and either a `predicate` or `choices` / `levels`. Both doors exist because engines serve both and the two clients are not interchangeable. |
| `POST /v1/messages` | JSON | Anthropic Messages API pass-through (#163) — §10. |
| `POST /v1/messages/count_tokens` | JSON | Anthropic token counting; heuristic estimate when no eligible engine serves it — §10. |
| `GET /v1/realtime` (WebSocket) | JSON events | The realtime turn session API (#100) — see §8. Plain HTTP methods on this path still answer the 404 below. |

Anything else under `/v1` gets an OpenAI-format 404 with `code: "endpoint_not_supported"`,
never FastAPI's `{"detail": "Not Found"}`:

```json
{"error": {"message": "This router does not support /v1/batches",
           "type": "invalid_request_error", "param": null, "code": "endpoint_not_supported"}}
```

## 2. Not implemented

| Endpoint | Why |
|---|---|
| `/v1/fine_tuning/jobs*`, `/v1/files*`, `/v1/uploads*` | Control plane, not inference. These create long-lived jobs and stored artifacts on one specific engine; routing them across a pool of engines has no coherent meaning, and the router's model catalog says nothing about who can train what. |
| `GET /v1/batches`, `/v1/evals*`, `/v1/assistants*`, `/v1/vector_stores*` | Batch/agent-platform features that belong to a single provider's account, not to a router in front of many engines. |

A client calling any of these gets the 404 above. It is a clean, machine-readable "this
deployment does not offer that", which is what an OpenAI SDK needs to report it usefully.

(Realtime was once on this list. As of #100 the router offers a realtime *session* API of its
own — turn-based, text-first, mapped onto the streaming chat surface — as §8. OpenAI's own
`/v1/realtime` audio wire remains out: no engine in this fleet speaks it.)

---

## 3. Bodies

**JSON** bodies are forwarded with two edits. The `model` field is rewritten from the public
namespaced id (`gpu-box/llama-3-8b`) to the engine's own bare id (`llama-3-8b`); an engine never
sees the router's namespace. And a **streamed** request on chat completions or completions to a
live-verified engine family (`lmstudio`, `omlx`) that did not send `stream_options` gets
`stream_options: {"include_usage": true}` added (#159), so the requestlog records real token counts
from the engine's usage chunk — that usage-only event is then stripped out of the stream before it
reaches the client, so the bytes a client sees are the engine's own minus that event. A client that
sent its own `stream_options` is never touched. Neither edit reaches a multipart upload, which is
not parsed as JSON at all (see below).

**Streamed token counts** are read per door from whatever the engine actually put on the wire. The chat
and completions doors read the usage chunk (#159's injection above); the Messages door reads its
`message_start` / `message_delta` pair (§10); the **Responses** door reads the `usage` object nested
inside its final `response.completed` event (#224). That door has no top-level usage event at all, which
is why a streamed Responses request used to record no counts while the same request answered as JSON
recorded every one of them. Nothing is invented: a stream that never sends `response.completed`, or that
ends on `response.failed` or an incomplete response, leaves prompt, completion and cached NULL — the
engine did not say (#66). The relay is untouched either way: `response.completed` reaches the client
byte-for-byte and no usage event is stripped from a Responses stream, because nothing was injected into
it.

**Per-model generation defaults (#150)** and **virtual-model defaults (#992)** are then filled in:
each field resolves **request > virtual model > answering model row** — a value the request sent is
never overwritten; a field it left unset takes the profile's `params` when the request named a virtual
model; anything still unset takes the stored default on the row of the model that answers (the
**Params** page, or `PATCH /admin/api/v1/model-params/{row_id}`). This applies to chat completions,
completions, and responses requests (and compact); embeddings, image, audio, moderation, **decision**
(#913) and Anthropic `/v1/messages` bodies are forwarded with no injection, and warm-up probes never
carry them. Request-defining fields (`model`, `messages`, `input`, `prompt`, `stream`,
`previous_response_id`) cannot carry a default at all.

**Nothing judges what one of those fields says (#504).** The router treats the values as opaque: a stored
`reasoning_effort` is not checked against the model's declared thinking levels (#502) or against anything
else this router knows, and an engine that answers `unknown reasoning effort 'default': use none, low,
medium or high` is relayed with that sentence and that status — the same answer a caller gets when it
typed the level itself. Ruling 23312 (maintainer, 2026-12-13) chose that stance because it is the safe
one: a level list is a snapshot of a chat template that later gets rewritten, and the machine this was
measured on defaults its own template to `xhigh`, a level its own error sentence omits. Validating a
stored level when the form saves it, and refusing one at dispatch on engine-read evidence, are parked
with that ruling rather than rejected. What the router does read is the channel, not the value: a request
that asks for a thinking level needs the `reasoning` capability — a level that spells thinking *off* asks
for no channel and needs nothing — so §4's `capability_not_supported` refusal still reaches it, and nothing
else about a level ever does.

**Multipart** bodies (file uploads) are also forwarded byte-for-byte, and only the `model`
part is edited — the replacement is spliced into the existing part in place rather than
re-encoding the form, so binary file parts, boundaries, and every other field survive
unchanged. Send the model as a plain form field named `model`; if it cannot be found the
request is rejected with 400 rather than forwarded with a namespaced id an engine would
reject.

**Size.** `BUNCHA_AI_MAX_REQUEST_BODY_BYTES` (default 64 MiB, runtime-editable on the
Settings page) caps a request body. It is checked against `Content-Length` *before* the body
is read, so an oversized request is refused with 413 instead of being buffered into memory:

```json
{"error": {"message": "Request body exceeds the 64 MB limit",
           "type": "invalid_request_error", "param": null, "code": "request_too_large"}}
```

The ceiling is named in the unit a reader reads it in — `64 MB` at or above 1 MiB, `4 KB` for a cap
set below it from the environment — and the realtime frame refusal quotes the same number (#271):
both surfaces enforce this one setting, so two doors cannot answer two different ceilings.

A request that arrives with **no client key** is held to `anonymous_max_request_body_bytes`
(default **1 MiB**, runtime-editable) instead — #208's size bound on the public door, and the
router's only request-size limit that differs by caller. It applies only while
`allow_anonymous_access` is on, and only where it is smaller than the general cap: raising it past
`max_request_body_bytes` loosens nothing, since that one still binds. It is checked at the same point,
before eligibility, queue admission and any engine call, so an oversized keyless upload costs the fleet
nothing; the message says which ceiling was hit, because presenting a credential really does lift it:

```json
{"error": {"message": "Request body exceeds the 1 MB limit for requests without a client key",
           "type": "invalid_request_error", "param": null, "code": "request_too_large"}}
```

The realtime socket is credential-only, so its frames are bounded by the general cap alone (#208).

A refusal here is counted, not just answered (#751). Each one writes a request-log row — `413`,
`error_class="request_too_large"`, `server_id` NULL, `model_requested` the route the caller addressed
rather than a model, since the body was refused unread. The answer-side ceiling below has recorded its
refusals since #266 shipped and the two caps are presented as one pair, so before this an operator could
count how often an engine's answer outgrew the buffer and could not count how often their own ceiling
saved the router, while a client pushing oversized uploads was invisible on the Requests page. This is
the one 4xx the ledger records: the cap firing is a fact about this box, whereas `model_not_found` and
`response_not_found` are the caller being wrong about the fleet and can be produced without limit —
#338 measured what a storm of refusal rows costs (140,742 rows in one hour, 274 ms per Analytics page
load against 0.1 ms on a quiet day), and the ruling keeps that rule everywhere else.

**Which doors enforce it.** Every `/v1` route reads its body through one function, so the ceiling above
covers all of them: the chat, completions, embeddings, responses and compaction doors, the Anthropic
door and its token-count route, the capability endpoints (images, audio, moderations) and the
Responses-API state routes (§6.8) — including `POST /v1/responses/{id}/cancel`, which can carry a body
and forwards it to the owning engine (#258). No `/v1` route reads a body anywhere else. The **admin**
surfaces are separate and bounded separately, by a fixed 2 MiB rather than this setting:
`POST /admin/api/v1/config` answers 413 with `Config document exceeds the 2 MB import limit` before the
document reaches `yaml.safe_load`, and `POST /settings` and `POST /model-params/{row_id}` redirect with
a flash naming the same limit. Those three sit behind a session, a CSRF token and — for the import — an
admin, so this is resource hygiene rather than a door an outsider can knock on; the reason it is a
constant and not a setting is that nothing an operator would tune lives there. **Every other admin write
is bounded at that same 2 MiB by a guard in the ASGI stack** (#600), which is the only place a bound can
sit above a route that declares `Form(...)` parameters — FastAPI parses those before the handler runs — so
the ceiling now covers the surface instead of the three routes that happened to remember it. It does not
apply to `/v1`: buffering a prompt to measure it would cost exactly what the ceiling above exists to allow.

Tunneled servers carry bodies as a run of 4 MB `req_data` frames (§4), so this setting — not
the 16 MB tunnel frame cap — is what bounds a request. Before frame chunking, a single
base64 frame capped tunneled bodies at roughly 12 MB and going past it dropped the whole
WebSocket, killing every other request multiplexed on it.

The router sets that frame cap itself: `main.py`'s `run()` passes `ws_max_size=MAX_MESSAGE_BYTES`
to uvicorn (#268), so the limit is the tunnel protocol's constant rather than whatever the ASGI
server defaults to. A deployment that raises the server's default does not silently lift the
documented cap, and the agent's own client limit is not what enforces it — a hand-written agent
chooses its own framing.

**A frame the router cannot use is refused, not punished (#265).** Text that is not JSON, JSON that
is not an object, a `res` head whose `status`/`headers` have the wrong shape, a `res_data` body that
is not a base64 string: each is answered with `{"type": "error", "code": "bad_frame", "id": …}` and
the connection stays up, and the router logs `tunnel_bad_frame` naming the server and the shape that
was expected. A frame naming a request this connection never issued (`res`, `res_data`, `error`) is
logged and ignored. Used to be different: any frame that raised while being read ran the same cleanup
a real disconnect runs — socket closed, every multiplexed request failed, queue failed, pins and
learned warmth dropped, server marked **offline** with #32's backoff behind it — so a buggy or updated
agent's single typo read to the operator as its host going away, and requests belonging to other
accounts failed with it. "Offline" now means the host went away.

**What a `res` head may name (#960).** The head is the agent's claim about the response, and the router
relays it through two layers that each reject part of it, so the router refuses the frame rather than
finding the fault while writing the caller's answer. `status` is an integer **200 to 599**: h11 accepts a
response status of 200–999 and uvicorn looks the reason phrase up in a table covering 100–599, so
200–599 is what survives both, and `True`, `0`, `199` or `99999` are refused as the bad frame they are. A
header **name** is RFC 9110's token production and nothing else; a header **value** is printable ASCII
plus a tab. A value with a non-ASCII character makes httpx raise inside the transport (it encodes header
values as ASCII), and a value carrying CR or LF is refused by h11 — the response-splitting case. Only
`content-type` and `retry-after` are forwarded to the caller (#267), but the head is refused whole
because a frame is not evidence about which headers exist.

**The first frame is held to the same rule (#960).** The `hello` read predates the receive loop and had
no check: a greeting that is not JSON, or is JSON but not an object, raised out of the handler — on a
socket already accepted and before the `try/finally` that books a disconnect, so the peer got a protocol
fault and the router logged a traceback where the handshake's own answer is a **1008** close, the same
refusal a bad token gets. It closes with 1008 now, and the row stays `offline`.

**Answers.** `BUNCHA_AI_MAX_RESPONSE_BODY_BYTES` (default **64 MiB**, the same size as the request
cap, **boot-only** — deliberately absent from the Settings page, because widening it means holding
more of an engine's answer in RAM, while narrowing it can refuse an answer an in-flight request is
already waiting for) caps an answer the router has to **hold** (#266). Nothing bounded
that direction before: the load pass behind #106 measured an engine answering 48 MB costing the
router +50 MB of RSS, with no setting an operator could set to say "no".

It covers the four reads where the router needs the body in memory — a non-streaming request, an
upstream `5xx` whose body is kept in case the whole walk fails, an upstream rejection relayed
verbatim, and a cold-model answer — plus realtime's one buffered read, for an engine that ignores
`stream`. **A streamed answer is not this cap's business**: the streaming doors hand chunks onward as
they arrive and accumulate nothing, so refusing a long generation would break legitimate requests for
no memory saving.

Over the ceiling the caller gets the router's own answer, never a truncated body:

```json
{"error": {"message": "Upstream answer exceeds the 64 MB limit",
           "type": "upstream_error", "param": null, "code": "response_too_large"}}
```

Two checks, because an engine may or may not announce its size: a `Content-Length` above the cap is
refused **before a byte of the body is read**, and a chunked answer is refused once the running total
passes the cap — so the router holds at most the cap plus one chunk of an answer it has already
refused. The refusal is **terminal rather than a failover trigger**: the generation has already been
paid for, walking on would pay a second one on another server for an outcome nobody can predict, and
there is no body left to relay, so the walk stops and the fault is attributed to the server that
produced it (`error_class="response_too_large"` on the Requests page). The upstream is closed before
anything is recorded and the queue slot is returned first (#264), which also aborts a tunneled
server's in-flight engine request: an answer nobody is reading stops being produced.

The walk's one branch that needs no body — an engine's `404`/`405`/`406`/`501` "no such route" answer,
which §5 only records and skips — now reads nothing at all, and is checked before the read rather than
after it. That was the one place a walk paid an engine's answer size for no reason, and reading an
oversized gap answer would have turned a recoverable capability gap into a refusal.

**Over a tunnel the same ceiling bounds unread frames, not the answer's length.** A tunneled answer
arrives as `res_data` frames at the router's read speed and no faster — a WebSocket offers the router
no backpressure it could push back on without stalling every *other* request multiplexed on that
connection, which is exactly what #263 and #265 removed — so an agent whose client had stopped reading
used to put an unlimited answer in the router's memory (#106 measured +120 MB, refused by neither
side). Each in-flight request now counts the answer bytes the router is **holding but has not handed
on**, against this same cap, and the request that outgrows it is the one that fails: its agent is sent
`cancel` so its engine stops generating an answer nobody will read, and the caller gets the same
`502 response_too_large`. A client that keeps reading never meets this bound, however long the
generation is — the count falls as chunks are relayed — so a streamed tunneled answer behaves exactly
like a direct one. A client that falls more than the cap behind is refused rather than making the
router hold the difference, and on a stream already underway that arrives as the mid-stream failure it
is: the terminal error event naming the cap (§7), since the status line has been sent.

**The one request header the router itself reads is `x-priority`** — `high`, `medium` or `low`, default
`medium` — and it says where the request sits in its server's dispatch queue. **It is our extension, not an
OpenAI field.** OpenAI's nearest spelling of a similar idea is a *body* field, `priority: auto | low`, on
the Responses API, and it means something different again; `service_tier: priority` is paid reserved
capacity. This router reads neither. The header cannot buy urgency a client key does not carry: it moves a
request only inside the band its key's priority tier entitles it to (#402), so a `low`-tier key asking for
`high` never overtakes a `high`-tier key that asked for `low`. Anything unrecognised, `anonymous` included,
is read as `medium`; a keyless request's header is ignored outright and it queues below all credentialed
traffic (#208). The realtime socket takes the same header on its upgrade handshake.

---

## 4. Model resolution

- `server/model` pins to that server's copy of the model.
- `username/profile` resolves a virtual model. Its strategy is `any`, `fastest`,
  `preferred_order` (the owner's pool order — formerly named `best`) or `custom`; `best` is still
  accepted on write as a temporary alias for `preferred_order` (#988), and responses always read
  `preferred_order`.
- A bare id matches concrete models first, then a uniquely-named shared profile.
- **The prefix folds; the model half does not (#797).** `box-d/llama-3` reaches the machine advertised
  as `Box-D/llama-3`, and `ALICE/Fast` the pool offered as `alice/fast`: #677 ruled a name is one name
  whatever case it was typed, and #797 ruled that reaches the wire. Exact match wins whenever anything
  matches exactly, so an id copied out of `GET /v1/models` is never re-routed by the folded rule, and an
  engine id of the `org/model` shape keeps falling through to the bare-id path — until someone
  registers a server whose name is that org in some case, which is the cost the ruling accepted.
  Everything after the first slash is the engine's identifier and is compared byte-for-byte, the catalog
  keeps offering the stored spelling, and the request log records the string the client sent.
- **A leading slash is a last-chance fallback (#981).** The caller's string is tried exactly as sent
  first; only when nothing matches is one leading `/` removed and the matching retried (so `/gemma`
  and `/google/gemma` reach `gemma` and `google/gemma`, while a model literally advertised as
  `/something` stays reachable and is never moved). Interior doubled slashes are never collapsed, the
  prefix still folds and the engine half still stays byte-for-byte, and a successful normalisation
  happens once before conversation identity and the connection pin are looked up so changing spelling
  does not lose residency. When even the stripped spelling matches nothing the 404 keeps the caller's
  original spelling and names the stripped one as the nearest candidate: *"The model '/gemma-4-12b' is
  not available to this key — did you mean 'gemma-4-12b'?"*.
- **Virtual models prefer the model last used on a server** (#82). Models unload on engines over
  time, so when a profile resolves to a concrete model on a given server, the router biases toward the
  model that most recently served a request successfully there (a short-lived signal, TTL
  `last_used_model_ttl_s`, default 300s) when that model is still offered by the server — falling back
  to normal pool order when the signal is absent, aged out, or not part of the server's offering. This
  reduces failed/unload surprises without overriding the profile's strategy across servers.
- **A virtual model can carry generation defaults, merged field by field (#992).** A request naming a
  profile resolves each generation parameter in the order **request > profile > answering model row**: a
  value your request sent always wins; a field you left unset takes the profile's `params`; one neither
  names takes the stored default on the row of the model that actually answers it. A profile default is a
  pool-wide override, so the same profile name answers with the same value whichever entry serves it,
  while unset fields still inherit from that entry's row. This reverses #701's earlier "a profile carries
  none" wording. Profile defaults apply on the OpenAI-shaped generation doors only — not Anthropic
  `/v1/messages`, embeddings, images, audio, moderation or realtime. Where defaults live and who may write
  them is `docs/admin-api.md` § *Model generation params* and *Virtual profiles*.
- **A virtual model never widens a private key (#712).** A pool chooses *which models* a request is
  asked for, never *which machines* are allowed to answer: the entries are resolved inside the caller's
  authorization envelope, so a key with `privacy_mode` sees only its own servers serving them and gets
  the 404 below when none of them does. The router does not quietly route a private key onto the
  hardware an entry names. Wanting another account's machines has two honest answers — a credential
  minted without the privacy flag, or an explicit share — and naming a pool is not a third.
- Ids the router cannot resolve at all are a 404 with `code: "model_not_found"`. A **private key**
  (#141) hears the restriction in the same sentence — "this key is restricted to its owner's servers,
  and none of them serves it" — because that is the caller's own fact and the only lever they have
  (#699). Nothing outside the caller's view is asserted: the sentence never says whether anybody
  else's machine hosts the model, because that fact is #206's to withhold.
- A model the router *knows* — it is cached on a server the key is authorized to use — but whose
  only hosts are currently offline / degraded / disabled is a **503** with `code: "model_unavailable"`
  and a `Retry-After` header (the shortest wait across those unavailable servers). The router keeps
  the model in the catalog while its server is down and backs off exponentially instead of pretending
  the model vanished (#32). The sentence then says which of the two shapes the caller's own fleet is
  in, because "retry later" alone could not tell them apart (#699): *"None of the servers this key can
  use is online."* when nothing in their view answers, or *"Other servers this key can use are online
  but do not serve this model."* when live machines exist and simply do not offer it (a private key
  hears "its owner's servers" in both). A keyless caller (#208) gets #32's sentence unchanged: it has
  no account, so there is no view to describe.
- **Capability-aware routing (#64):** a request states what it needs of the model — tool definitions,
  image or audio content, a thinking channel, a JSON-schema constraint, or simply the
  `/v1/embeddings` route, or one of the two structured-decision doors (#913: the need rides in the door
  itself, and they are two flags because a deployment can mount either shape without the other) — and
  the router reads that requirement **from the door the request speaks**
  (`proxy/requirements.py`). The two wires spell the same need differently and one of them cannot
  express it at all: the Messages API has no `response_format`, so a client that wants schema-shaped
  JSON out of it declares a tool and forces `tool_choice`, and requiring structured output *there*
  would exclude every Anthropic model on the fleet (per-door shapes:
  [`docs/anthropic.md`](anthropic.md) §11a). Each candidate is then read against its **effective**
  capability view — the operator's declared tag (`docs/admin-api.md` §model-catalog) over that door's
  probe observation over the engine's own floor (#85). An explicit `false` **excludes** the candidate;
  a key nobody has answered is *unknown* and only ranks it last, so engines that publish nothing about
  any model (oMLX) still serve the request rather than being 404'd. When **every** authorized candidate
  denies a required flag the router refuses with **400** `capability_not_supported`, naming the flag and
  why the request needed it, and no engine is contacted; the request-log row carries no `server_id`,
  because the refusal is the router's decision rather than any server's failure. Against the other
  resolution answers the order is: hosts exist but are unavailable → **503** `model_unavailable`; hosts
  exist but all deny a required capability → **400** `capability_not_supported`; nothing hosts the id →
  **404** `model_not_found`. A `previous_response_id` chain pins the request to the server holding its
  state, so a chain whose server denies the capability is refused rather than sent a request that
  server will reject (§6.8). Nothing is inferred from a model's *name*: `qwen3.5-2b` naming a
  tool-capable architecture says nothing about how this server was launched, which is exactly what the
  overlay exists to record. What a client reads *before* it asks is deliberately a stricter claim than
  this rule when several machines answer one id: that entry promises only what every machine behind it
  offers, so a request the entry under-promises is served by the one that can take it (#800 — the
  listing's rule is §10, and `docs/anthropic.md` §11).
- **Server model availability control (#99):** a server can blocklist, allowlist, or fully disable
  models without unregistering anything (server side: `docs/admin-api.md` §4.4a). A model that its
  server currently blocks is treated as if it did not exist *on that server*: it is absent from
  `GET /v1/models`, cannot be retrieved, is never routed to, and any request for it is a **404**
  with `code: "model_not_found"` — never a 503, even when the hosting server is live. Selections
  survive re-discovery, so a deliberately blocked model is never silently re-enabled.

`POST /v1/moderations` is the one endpoint that does not need a resolvable model. If the
body names a model the router can resolve, it is routed normally. Otherwise the router routes
on the **endpoint** instead: every authorized live server that speaks the OpenAI wire becomes a
candidate, ordered by the same scoring as a model request, and the body's own `model` value is
forwarded untouched. Servers that answer "no such route" are routed around, and that walk goes to
the end of the candidate list rather than stopping at two (#233, §5). The request-log row
keeps the `model` the client sent — a name this router could not resolve is still what was
requested — and records the endpoint path as the requested name only when the body carried no
model at all; neither case records a resolved model or a server.

---

## 5. When the engine does not have the endpoint

This is the common real-world case: an engine advertises a model in `/v1/models` but does not
implement `/v1/audio/speech`, or implements `/v1/responses` but not retrieve. The router
classifies the engine's answer before it reaches the client.

| Engine answer | Router behaviour |
|---|---|
| `503` + `Retry-After` | Model is cold (§6.9). Forwarded verbatim, not counted against the server. (Distinct from a router-generated `503` + `Retry-After` with `code: model_unavailable`, which means the model's only authorized servers are unavailable — see §4 / #32.) |
| `404` / `405` / `406` / `501` on a proxied endpoint | **Capability gap.** Try the next candidate server, and keep going until one answers or the candidate list is empty (#233). Logged as `unsupported_endpoint` on that server's attempt row, **not** counted in the server's health verdict — `_record_failure(..., count_error=False)` skips the failure update that routing's demotion reads (`proxy/router.py:431-435, 1196`) — and **no pin** is created: a server that cannot do speech is still a fine server for chat, and pinning a key to the server that just 404'd would send every follow-up there too. The attempt row is still a non-success row in the ledger, but analytics counts it as that server's **`unsupported`** figure and never in **`errors`** or the error rate (#234) — the Dashboard, Servers and Analytics pages all show that column beside the fault count, so "has no speech route" is visible as its own fact instead of looking like a broken engine. That row also carries **`gap_reason`**, saying why the router asked that host at all: `never_tried` (this is the first attempt on that server for that path), `route_answered` (its last answer on that path was not a gap, so the route existed and has gone away again), `forgotten_version` (a re-derived engine verdict reported a different engine family or version, so the route table may have moved), `forgotten_refresh` (a forced re-probe found the same engine, so the memory went because it was asked to), `forgotten_reset` (the server row was deleted and its memory went with it), or `known` (the answer arrived while this attempt was already in flight). A candidate whose gap is already remembered is skipped before its slot is grabbed, so it spends no queue time, no round trip and **no attempt row** — which is why a gap row is nearly always a discovery, and why null means the row predates #234 rather than "never tried". The memory behind it is described below. |
| The request needs a capability every authorized candidate answers **`false`** | **The router's own refusal** (§4): **400** `capability_not_supported`, raised *before* any candidate is contacted — no engine is asked, no server's error rate moves, no pin is created, and the log row has no `server_id`. Distinct from the row below it: an engine's 4xx is its answer to a request it accepted, this is the router declining a request it can already see will fail (#64). |
| Any other `4xx` (`400`, `409`, `413`, `422`, `429`, …) | The engine's real answer to this request. Forwarded verbatim. Latency is sampled, but **no success or failure verdict** is recorded and **no pin** is created: a rejected request says nothing about the server's health, and counting it as a success would make a server that refuses half its traffic look healthier than one that serves it. |
| `5xx` (other than cold) or a transport failure | Fail over to the next candidate, counted as an error. At most one retry per §7. |
| `200` whose JSON body is a top-level `error` object | **The engine lied about having the route** — LM Studio's shim answers this way, measured live on an LM Studio engine (#231) and on a `gpu-box/llama-3-8b` request in #323. Two behaviours, and the difference is what the router can do about it. On `POST /v1/messages/count_tokens` it means what `404` means on the row above: the walk moves on, the attempt row keeps the engine's real `200` under `unsupported_error_body`, and §10's estimate answers if nobody can count — relaying that body would hand the client an object with no `input_tokens` to read. On **any other route** the body still rides out (§7), but when the caller **named the machine** (`<server>/<model>`, the one case prevention cannot cover because that caller chose the host rather than asking for whatever can serve it) the row is also written as `unsupported_error_body` with `count_error=False` and the gap is remembered (#233), so neither this caller nor any other is offered that route on that machine again until a re-probe drops the memory (#340, the maintainer's option 3 on #323). A caller who named **no** machine is still booked as served and nothing is remembered: a transient error body in a 200 must not take a working route away from every caller, and excluding a host whose route is *proven* absent is eligibility's job (#327/#330, later in this section). Neither row counts in `errors` or the error rate — analytics counts it as that server's `unsupported` figure (#234). A streamed answer is never read this way: the bytes are already on their way to the client, and buffering them to look for a shape is what the router's response-size rule (#266) exists to prevent. |
| `2xx` / `3xx` | Success: metrics, request log, pin refresh. The one exception is the row above. |

### What the router forwards from an upstream response

The body is a pass-through — JSON, SSE frames, audio and image bytes are relayed as they arrived.
The headers are not (§7's rule applies to the body only), because none of them describe the model's
answer and the router cannot tell an engine's legitimate header from one an upstream invented. On a
tunnel the upstream is the agent, so anyone holding a tunnel token could otherwise answer another
user's request with headers the caller reads as the router's — including a `Set-Cookie` named
`lr_session`, the router's own session cookie (#267).

| Relay | Headers |
|---|---|
| **Forwarded** | `content-type` (what the bytes are) and `retry-after` (§6.9's cold-model answer, forwarded verbatim). That is the whole allow-list, in `proxy/router.py`'s `_FORWARD_RESPONSE_HEADERS`. |
| **Dropped** | Everything else, upstream-generated headers included: `set-cookie`, `location`, `refresh`, `access-control-allow-origin`, `content-disposition`, `www-authenticate`, plus the hop-by-hop set and `server`, `date`, `content-length`, `transfer-encoding`, `content-encoding`. |

Anything the caller needs on the response is generated by the router itself — `x-accel-buffering: no`
on a stream, `content-length`, and the `Retry-After` on a router-generated refusal. An allow-list is
also what keeps a hop-by-hop header the tunnel's `HOP_BY_HOP` set misses from slipping through, which
a deny-list of names could not.

**The outbound leg drops credentials too (#950).** What the router sends upstream is the caller's
headers minus a deny-list (`proxy/router.py`'s `_DROP_REQUEST_HEADERS`): the hop-by-hop set,
`host`, `content-length`, `accept-encoding` (the router sets `identity` so the relay stays byte-for-byte),
the caller's own credential under either name (`authorization`, `x-api-key`, #163), and **`cookie`**.
That last one is the router's own exposure: `lr_session` is set with `path="/"`, so a browser signed
into the panel sends it on same-origin `/v1` traffic as well, and it used to ride to the engine — to a
third-party provider, or to whoever runs a tunneled server's agent, either of which can replay it
against `/admin`. On the tunnel the frame is filtered as well (`tunnel/protocol.filter_headers`), and
the agent repeats the rule on its leg to the local engine, so no single door owns the boundary.

### What a reasoning engine's answer looks like

`reasoning_content` is not a field this router reads, writes, or knows the name of. It reaches a caller
only because the answer body is relayed as it arrived: an engine that separates its thinking from its
answer puts the thinking there, on the OpenAI door, and the same channel on the Messages door arrives as
`thinking` content blocks and `thinking_delta` stream events ([`docs/anthropic.md`](anthropic.md) §5, §6).

The shape a caller meets first is a 200 whose `content` is **`null`** with `finish_reason: "length"`
(#427). That is the engine having spent the whole `max_tokens` budget producing reasoning tokens, so no
answer tokens were produced and `length` names what ran out. Nothing was dropped or rewritten on the way
through: the usage block still counts the tokens, the request is booked as served and not as a failure,
and the `null` is the engine's own field rather than a truncation. The same request with room left
answers `content: "…"` with `finish_reason: "stop"`; raising `max_tokens`, or turning thinking off on the
engine, is what changes it. Both cases reach the router identically, which is why the pair is worth
measuring before suspecting the thing standing in front of the engine.

It is not a size limit either. §3's request-body cap and this section's `response_too_large` ceiling both
**refuse** an oversized body instead of trimming an answer, so a `null` in the middle of a served 200 is
not what either of them produces.

### Which thinking levels a model takes — `reasoning_levels` (#1031)

An OpenAI-shaped `GET /v1/models` entry and an OpenAI-shaped retrieve body carry one more key:

```json
{"id": "box-d/gemma-4B-it", "object": "model", "owned_by": "box-d", "created": 1766300000,
 "capabilities": {"reasoning": true}, "context_length": 8192, "architecture": null,
 "reasoning_levels": {"levels": ["low", "medium", "high"], "off": true, "default": "medium",
                      "rejected": ["minimal"]}}
```

It is the router's own answer, not the engine's: #501 reads the menu from the engine's `/props`
`chat_template_caps`, #502 stores it per model row with an operator's declaration outranking that read,
and until now only `GET /admin/api/v1/models` showed it. A client therefore had to hardcode an effort
vocabulary or guess one, and `reasoning_effort` is never checked against the menu on the way through (§3),
so the guess ended as the engine's 400 naming the level its template rejects.

`levels` is in the engine's own spellings and order, lowest → highest, with the off-spelling removed;
`off` says whether `reasoning_effort: "none"` is evidenced on **every** host serving the id; `default` is
the level every host that spoke names, or `null` when they name different ones; `rejected` is what any
host's template raises on. An id several machines answer for — a bare id, or a virtual profile's pool —
reports the menu every host accepts, which is the rule the admin snippet picker already uses (#503):
routing does not ask the caller which machine answers, so a menu naming a level one host rejects is a
refusal this router advertised. `null` means nobody has said — an unprobed engine, or one host in the set
that has not answered — and is kept distinct from `"levels": []`, which is an engine that said "this
template takes none". Press *Refresh models* to ask an engine again.

Nothing else changes: `reasoning_effort` is still forwarded as the caller wrote it, and the router still
does not rewrite, reject or default it. The key is absent from the Anthropic shape (§10), where the
thinking knob is `thinking` with a budget rather than an effort name.

If every candidate reports a capability gap, the client gets:

```json
{"error": {"message": "No authorized server implements /v1/audio/speech for model 'gpu-box/tts'",
           "type": "invalid_request_error", "param": null, "code": "endpoint_not_supported"}}
```

When it is a **stored verdict** rather than a live request that ruled the candidates out (#327, the
matrix in §4 and `docs/admin-api.md` §4.4e), the same 404 names the servers it excluded and says how to
re-ask the engine — the verdict is stored on those servers, and a machine that stops taking this route
with no explanation reads as a bug rather than as a probe finding:

```json
{"error": {"message": "No authorized server implements /v1/embeddings for model 'gpu-box/bge'. The route probe found no such route on gpu-box; press Refresh models on a server to ask its engine again (#197).",
           "type": "invalid_request_error", "param": null, "code": "endpoint_not_supported"}}
```

A host ruled out by the **shipped support matrix** was never asked about this route, and #330 gives that
verdict the same candidacy authority as an engine's own answer, so the message says which of the two it
was rather than implying the engine refused. The remedy is identical — *Refresh models* ignores the table
and asks — which is why both clauses end on that action:

```json
{"error": {"message": "No authorized server implements /v1/embeddings. the shipped support matrix (#329) says no such route for strata-host, which is this router's knowledge of those engines' family and version rather than an answer from them; press Refresh models on a server to ask its engine again (#197).",
           "type": "invalid_request_error", "param": null, "code": "endpoint_not_supported"}}
```

A fleet with both kinds gets both clauses in one message.

That exclusion happens while the candidates are being chosen, before any slot is taken, so a model load or
a warm-up probe is never paid for a route a trusted verdict has already ruled out (#103's guard is what
would otherwise spend it). It also costs nothing else: #311 left such a host in the candidate set and passed
it over only when an answer would cost engine time, so a resident model on a host with no such route was still
dispatched and still returned that engine's own `404`. #327 makes the verdict decide candidacy instead, on
the maintainer's rule that a request should go to a server that supports the surface.

Which verdicts count as trusted is **#330**'s answer (maintainer, 2026-11-04: *"the point of the
compatibility matrix is the aid routing and queuing so requests are only dispatched to what can handle
it"*): `origin-answer` and `known-by-version` both rule a host out, a `native-read` inference rules out
nothing (#317's tier rule, kept — it may cancel a probe and rank a candidate, but it is a fact about this
machine's models and not about a route), and a source this build does not name proves nothing (#66). The
authority is read from `route_matrix_sources`, never from the verdict word alone.

Three limits hold it to what a probe is allowed to decide: the verdict must be `unsupported` rather than
`unmeasured`, the origin's `404` must agree with its control path (#310), and a route that has since
answered on a real request stops excluding anything (#233's memory outranks the stored verdict, and it
outranks a shipped claim too — a table that is simply wrong about a build costs that host one answered
request, not a refresh it has to notice). Whether the battery carried the server's engine key is **not**
one of them (#319, maintainer's answer of 2026-11-04): the engine the router reaches without a key is the
engine it routes to, so an agreeing `404` pair from an unkeyed battery says as much about that surface as a
keyed one. `route_matrix_authenticated` still reports which battery asked, since that is what makes a route
hidden behind an auth layer diagnosable. A shipped claim's equivalent discipline is its band: exact
version, measured host, quoted date, and nothing settled for a build the fleet has not seen (#329).

The one exemption is a caller that **names the machine**: `gpu-box/llama-3-8b` asks for that host, not for
a host that supports the surface, so the request is sent there and the engine answers the client itself —
byte-for-byte the exchange #327 replaced. A bare id is not a named machine, and neither is the router's own
sticky pin (`pin_ttl_s`) or a virtual model's pool pin: those are this router's bookkeeping and its
owner's choice, not the caller's request. A turn carrying `previous_response_id` is the one hard route that
is not narrowed (§6.8): the conversation state it continues exists only on the machine that produced that
id, so sending the turn elsewhere would strand the chain — and in practice that host answers the Responses
route already, since it served the turn that created the id.

A capability the *model* cannot do is answered differently from a route the *engine* does not
implement, because the two facts come from different places and the second is discovered only by
trying (§4, #64):

```json
{"error": {"message": "The model 'gpu-box/tts' cannot serve this request: no authorized server supports tools (the request sends tool definitions)",
           "type": "invalid_request_error", "param": "model", "code": "capability_not_supported"}}
```

That refusal requires someone to have said `false` — a declared tag, or a door's probe observation. A
silent engine is *unknown*, not denied, so it stays eligible and ranked last: the way to make a model
findable or unfindable on purpose is `PATCH /admin/api/v1/model-capabilities/{row_id}`.

Retrieve-style calls (`GET`/`DELETE /v1/responses/{id}`, `GET /v1/models/{model}`) are the
exception: there a 404 is a legitimate answer — that response or model does not exist — so it
is answered directly instead of being failed over.

Retries follow two rules, split by what the engine answered (#233) rather than by which endpoint the
client called:

- **A route-absent answer** (`404` / `405` / `406` / `501` on a proxied endpoint) is an engine saying "I
  don't mount that route": one round trip, no compute, nothing streamed. The walk keeps going down the
  candidate list until a server answers or the list is exhausted. Before this rule the two-attempt cap
  ended the search after two such engines, so a speech-capable server ranked third was never tried and
  the client was told nobody implements the route.
- **A genuine fault** — a transport failure, or `5xx` before any byte is streamed — costs a connection
  timeout or GPU work already spent, so it keeps first candidate + one failover and stops there
  (`_MAX_ATTEMPTS`, `proxy/router.py:102-107`). With the fleet down, walking every server on every
  client request turns one outage into a retry storm; that is what this cap is for, and it is why a
  `404` does not share it.

Retries still happen only before any bytes are streamed, so widening the route-absent walk cannot
double-serve a response. Each attempt keeps its own request-log row, so the Requests page shows which
servers were tried and why they were refused.

A server's "no such route" answer is also remembered in memory for that `(server, route)` pair
(`proxy/route_gaps.py`), so later requests skip its slot instead of paying for the same round trip.
Nothing ages it out (#233, maintainer's decision 2026-10-30, which replaced a 15-minute timeout): an
entry stands until something says the engine's route table may have moved. It is dropped when the engine
verdict is re-derived and the engine **family or version changed** (`forgotten_version`), when a forced
re-probe re-derives the verdict and finds the same engine (`forgotten_refresh` — *Refresh models* on the
Servers page, `POST /admin/api/v1/servers/{id}/discover`, or a tunnel agent reconnecting to an engine
that reports the same version), when the server row is deleted, or when that path answers with anything
other than a gap. An ordinary health cycle never re-fingerprints a known engine, so a steady server keeps
its answers and keeps not asking — but an accepted **edit** to that server's row now does (#328): the save
runs the same forced re-probe *Refresh models* runs whenever the engine could answer differently (its URL,
its key, its concurrency, its availability set, its nested gate, or switching it back on), so the saved
verdict and these gap entries move together rather than one of them going stale. It is never written to disk, so a restart forgets everything.
Declaring a route gap yourself, and keeping the observation across restarts, is **#248**'s scope; the
router cannot declare a route gap today, because the capability overlay (#64) describes request shapes
rather than mounted routes, and **#254** records what to watch for now that nothing ages out on a clock —
an engine can mount a route behind a build flag without its version string moving, and then only an
operator's refresh notices.

**The durable version of that fact is a probe finding, not a memory (#197).** Discovery's fingerprint
cycle asks each routed surface once with an inference-free pair — an `OPTIONS` reply and a `POST` that
names a model the engine has already loaded and asks for no generation, an empty body when nothing is
resident (#310) — and stores the answer per server as its **route matrix**:
`supported`, `unsupported` or `unmeasured` for `/v1/completions`, `/v1/responses`, `/v1/embeddings`,
`/v1/images/generations`, the three `/v1/audio` routes, `/v1/moderations` and `/v1/messages/count_tokens`,
each with the signals that reached it. It is stored as one row per server and route (#332), which is what
lets a verdict carry its own source (#329) and lets one request read the whole candidate set in a single
query. `unmeasured` is what an engine that was not asked, or a probe that could not decide, reports — never
a refusal. Part of that matrix can be answered **without asking** (#329): the router ships what each engine
family mounts at each version it has measured on a real machine, applies it the moment the engine is
fingerprinted as that family and version, and dials only the rest. A shipped verdict reports its source as
`known-by-version` rather than `origin-answer`, so nothing downstream has to trust a sentence on the card
to tell the two apart. **Eligibility** reads the matrix (#327): a candidate whose stored verdict for the
path the client is asking for is `unsupported` is not a candidate at all, so the request goes to a server
that mounts the route rather than being dispatched onto one that cannot answer it. It reads both sources
(**#330**, maintainer's answer of 2026-11-04): the origin's own reply and the shipped table carry the same
candidacy authority, because that is the point of carrying the table, and a `native-read` inference is the
one verdict routing ignores (#317's tier rule, kept). Dispatch itself no longer consults it — #311's
pass-over inside the candidate walk is gone, because a host the verdict rules out never reaches the walk —
and the only request that still reaches such a host is one that names that machine. Everything else still
runs on the in-process memory below, which stays the authority for what an engine refused on a real request
and outranks any stored verdict, including a shipped one.

Because a remembered gap is skipped before the candidate's slot is taken, that candidate logs
**nothing** — so a gap row in the ledger is an attempt that learned something new, and the row says
which kind (#234, `RequestLog.gap_reason`, shown beside the error class on the Requests page):
`never_tried`, `route_answered`, `forgotten_version`, `forgotten_refresh`, `forgotten_reset`, `known`.
#327 changed what feeds that memory rather than how it works: a host whose stored verdict already says
`unsupported` is excluded before dispatch, so a gap row is now written by an engine the battery could not
decide, or on a surface the battery has no row for — never by re-asking a chat-only host whose `404` pair
the probe already agreed.
The router also drops a gap the moment the engine answers that route with anything else — a served 2xx,
a 4xx rejection, a cold-model `503` — and remembers *that* instead, because those answers say the route
*is* mounted; a `5xx` or a transport failure says nothing about the route, so it leaves the memory
alone. A restart drops the memory and the reasons for having dropped it, so the first gap after a restart
reads `never_tried` — a new process has no history to explain. The realtime surface (§8) shares the memory:
a turn is sent on `/v1/chat/completions`, the same route the HTTP door uses (#163), so a host that has
refused one has refused the other.

---

## 6. Responses API state

`previous_response_id` routes to the server that produced the response, overriding scoring and load
balancing **while that server can take the turn** (§6.8). The router records `response_id → (server,
key, model)` only — it never stores the response body — so retrieve, cancel, and delete work against
the engine that owns the chain. A turn the owning server cannot serve at all continues elsewhere when
its own body carries the conversation; see the last bullet below (#355).

- A chain is honored only when the follow-up names the **same model** — bare (`gpt-4`) or
  server-qualified to the owning server (`server/gpt-4`). A follow-up that requests a
  **different model**, or names a different server, is treated as a fresh request for that
  model: the router respects the client's model choice and drops `previous_response_id`
  instead of overriding the model back to the chain's.
- Records expire after `BUNCHA_AI_RESPONSE_STATE_TTL_S` (default 3600 s); an expired chain is
  a 400 with `code: "previous_response_id_not_found"`.
- Records are key-scoped. Another key asking for the same id gets 404 `response_not_found`,
  because confirming that an id exists under someone else's key would leak it.
- `DELETE /v1/responses/{id}` drops the router's record as well, closing the chain.
- When this door fails at a chain it holds, it writes a request-log row (#670). The 503
  `sticky_target_unavailable`, the 500 `server_misconfigured` (#247, the chain's server has an engine
  key this router cannot read) and the 502 `upstream_error` each write one null-server refusal row
  (the ledger's #133 shape, `docs/routing.md` §10) with `model_requested` set to the route template —
  `/v1/responses/{response_id}` — and `model_resolved` to the chain's model, so a machine that dies
  mid-conversation appears in the Analytics outage windows and errors-by-class table instead of failing
  every follow-up read in silence. `null server_id` is not an oversight: per-server views exclude
  refusal rows on purpose, so the failure of a route that never routed anything cannot move a machine's
  error rate. The machine is named twice over instead — in the `relay_transport_failure` log line
  (§7's `upstream_error` entry) and, since #752's ruling, on the row's own `relay_server_id`: the
  per-server **Failed chain reads** column counts that column, so the machine reports a route-level
  failure without it becoming an attempt and moving the rate that measures what it answered
  (`docs/routing.md` §10, `docs/admin-api.md` §4.4f). Two refusals at this door write no row, and
  that is a boundary rather than an omission: the 404 `response_not_found` is an answer about an id the caller does not have, not the
  router failing at a chain it holds — the same rule as `model_not_found`, and this is the one refusal
  here a caller can produce without limit by asking for ids at random — and the 413 `request_too_large`
  is the request-side ceiling, which records nothing on any door (§7).
- If the owning server cannot serve the turn at all — offline, switched off, its owner's account
  parked, or the chain's model blocked on that server since (#99) — what happens depends on what
  **this request's body** carries (#355). A body that resends its own history is a conversation
  another machine can replay, so the turn continues on one that hosts the model, cold, chosen by the
  ordinary routing rules; the id is not forwarded, because the new server never produced it, and the
  next turn of the chain records there. A body carrying only a new turn plus the id has nothing to
  replay, so it keeps the hard route: 503 `sticky_target_unavailable`, or 404 `model_not_found` when
  the model is the thing blocked there. Sticky routing never serves around the availability control
  either way — a re-homed turn resolves candidates under that same rule. `chain_rehome_enabled`
  (default on) puts the hard route back for both shapes.

Retrieving a model (`GET /v1/models/{model}`) is answered from the router's own catalog,
which is what discovery read from the engine's `/v1/models`. It works for every advertised
model even when the engine implements no retrieve route, and it costs no queue slot or
upstream round-trip. The three advertised keys — `capabilities`, `context_length`,
`architecture` — are the listing's own values, computed by the same helpers, so asking about
one id on either read gives one answer (#800).

---

## 7. Errors

Every router-generated error uses the OpenAI envelope, so OpenAI SDKs parse it without
knowing the router exists. Upstream errors are forwarded unchanged, so an engine's own error
code reaches the client. (This section describes the OpenAI door; the Messages door renders
the same conditions in the Anthropic envelope — §10.)

| `code` | Status | Meaning |
|---|---|---|
| `missing_key` | 401 | No credential at all: neither an `Authorization: Bearer` header nor `x-api-key`. A realtime socket that opens without a key is denied with the same code (`auth/keys.py`, `proxy/realtime.py`). Unchanged by #208 unless `allow_anonymous_access` is on: then a keyless **HTTP** request is admitted as an anonymous caller, while the socket still answers this code. |
| `invalid_api_key` | 401 | The key is unknown, revoked, disabled, or retired by a password change that required all clients to log in again (#288 — mint a new key, a script cannot re-authenticate itself). Also a key whose **account is deactivated** (#292): the account still signs in to the admin panel and still manages what it owns, so this is the one place that fact reaches an inference client. A socket already upgraded when the key is revoked later is closed with this code, because the key is re-checked on the turn (`auth/keys.py:98`, `proxy/realtime.py:187,291`). |
| `ip_not_allowed` | 403 | The source address is outside `ip_allowlist`. An empty list allows every address; a configured list fails closed, including an address it cannot resolve (`auth/keys.py:104-109`). |
| `owner_disabled` | 403 | The requested model is hosted only on servers whose **owning account is deactivated** (#292). Deliberately **not** a 503 and deliberately **no** `Retry-After`: an account's state is not load, and retrying cannot change it — only an administrator can reactivate the account. The message does not name the owning account, because a grantee may not read somebody else's username from an inference error (#206); the Servers page says it to that owner and to an admin. A model with at least one genuinely retryable host still answers `model_unavailable` below. |
| `endpoint_not_supported` | 404 | Path outside the API surface, or no authorized server implements it. When a stored route verdict (#197, #329) is what ruled the candidates out rather than a live request, the message names those servers and says **which source ruled each one out** — the route probe, or the support matrix shipped with this router (#327, #330) — and that *Refresh models* re-asks the engine. The verdict is stored, so an operator needs the fix rather than a guess. Nothing was paid for: no slot, no warm-up probe, no model load, and no engine round trip at all. |
| `model_not_found` | 404 | No authorized server hosts that model — or its host blocks it under the #99 availability control (§4), or a sticky chain's model was blocked after the chain was created. A private key's version of this sentence names its own restriction, because for that credential the restriction *is* the reason (#699, §4). |
| `model_unavailable` | 503 | Model is cached on a server the key may use, but that server is currently offline / degraded / disabled (#32) or inside its dispatch-path engine trip (#556/#1111); `Retry-After` gives the next retry time (the offline backoff or remaining trip). The sentence adds which of the two the caller's own fleet is in — nothing in their view is online, or their live machines simply do not offer this model (#699, §4) — and says nothing about a machine the caller may not use; a tripped host is named in the refusal row's `admission_note` as `<server_id>:tripped`. |
| `capability_not_supported` | 400 | Every authorized server answers `false` for a capability this request needs (#64, §4). `param` is `model`, the message names the capability and why the request needed it, and no engine was contacted — an engine's own opaque "unsupported task type" never tells the client which capability it lacked. |
| `model_warming` | 503 | The warm gate (#103) refuses a request aimed at a model that is cold or mid-swap on the only server that can serve it. `Retry-After` says when to retry, and the refusal is recorded with the warming model even when the client named a virtual model (`proxy/router.py:1289-1299`). The refusal row is a null-server row (#133) and carries no load window; when the gate did touch the engine before refusing, the attempt it made leaves its own `warm_probe_failed` row carrying `warm_gate_ms` — the seconds spent on the load (#211) — unless its caller had already hung up during that wait, which is recorded as `499 client_cancelled` on that machine instead (#361). |
| `model_load_failed` | 503 | A machine spent real time **failing to load** this model — a warm-up probe that ran long and failed, or a load the engine reported as `loading` whose wait (`warm_wait_timeout_s`) ran out — and is skipped while that failure is remembered for `warm_cooldown_s` (#312). A load is the expensive failure in this fleet, so the requests queued behind a doomed attempt are refused rather than each paying for another one; the skip happens before the slot, so this costs no queue time, no warm-up probe and no engine round trip, and leaves no attempt row. `Retry-After` is the rest of that window, which is why this is a different code from `model_warming`: a wait that can end, not a load in progress. Which machines is the operator's log line (`model_load_failed_all_candidates`), not this message — #206 withholds a foreign shared server's load state. The memory ends early when the engine reports the model resident, a request is served, a probe answers, or the server is rediscovered after an outage. |
| `model_swap_cooldown` | 503 | The router declined to **make a single-model machine swap** in order to serve this request (#333). Two per-machine guards: a model this router evicted within `model_swap_cooldown_s` is not loaded back onto that machine (the ping-pong shape — two callers alternating between two models pay a load every turn and neither ever gets a warm answer), and no machine may make more than `model_swap_cooldown_max_swaps` router-caused swaps per `model_swap_cooldown_window_s`. Both bind only where a load requires eviction, so an idle engine bringing up its first model and a host that really holds several models pay nothing. Like #312's load-failure skip the candidate is passed over **before its slot**: no queue time, no warm-up probe, no engine round trip, no attempt row, and the walk moves to the next machine. `Retry-After` is the rest of the hold — the moment the oldest swap leaves the window for the rate guard — so this is a different code from `model_warming`, which promises a load that is happening. Neither guard may starve a caller: the ping-pong hold gives way to a waiter on that machine for that model that has already waited as long as the hold still has to run, and the rate cap gives way once the machine has served nothing for a whole window. Which machines, and which guard, is the operator's fact (`model_swap_cooldown_all_candidates`), not this message (#206). A third swap rule (#400's quiet period, §6) is **not** in this code: it queues on the machine rather than passing it over, so its cost appears as `queue_wait_ms`. |
| `server_misconfigured` | 500 | A candidate's stored engine API key cannot be decrypted with any key this router accepts (#247) — so no engine was reached and the request cannot succeed until the config is fixed. The message names the server and the remedy (re-enter that server's engine key, or restore the previous `BUNCHA_AI_ENGINE_SECRET` in `BUNCHA_AI_ENGINE_SECRET_PREVIOUS`). There is deliberately **no** `Retry-After`: this is not load and not a cold model, and retrying cannot help. The attempt is recorded against that server as `error_class="decrypt_failed"`. |
| `request_too_large` | 413 | Body over the ceiling that applies to this caller: `max_request_body_bytes`, or the tighter `anonymous_max_request_body_bytes` for a request with no credential (#208). The message names which one. Refused before routing, so no slot is taken and no engine is dialled. It **does** write a request-log row — `413`, `error_class="request_too_large"`, `server_id` NULL, `model_requested` the route the caller addressed (#751). That is a deliberate exception to this ledger's 4xx silence: the cap is the router's own memory protection firing, not the caller being wrong about the fleet, which is what `model_not_found` and `response_not_found` are and why they still write nothing. `queue_full` is the precedent — a router-side protection with one row per refusal — and the answer-side ceiling beside this one has written its row since #266 shipped. #338 is the reason the exception stops at the caps rather than covering every 4xx class. |
| `response_too_large` | 502 | The engine's answer is over `max_response_body_bytes`, so the router refuses it instead of holding it (#266, §3). Never a truncated body, and never a failover: the generation is already paid for and there is nothing left to relay, so the walk stops and the attempt row names that server. At the Messages door it renders as `500 api_error` with the same message, because that wire's vocabulary has no 502 slot (§10). On a realtime turn it arrives as an `error` event (§8). |
| `previous_response_id_not_found` | 400 | Chain expired, never recorded, owned by another key, or the caller has no credential at all (#208: a keyless request records no chain and may not continue one). |
| `response_not_found` | 404 | Unknown (or another key's) `response_id`. A keyless caller is refused every id (#208) — it owns none, and an id with no owner must not become readable by whoever guesses it. Writes no request-log row, and that is the boundary rather than an oversight: see §6's last bullet (#670). |
| `sticky_target_unavailable` | 503 | The server that owns the response chain cannot take the turn — offline, switched off, or its owner's account parked (#292) — **and** this request has nothing to replay elsewhere (#355). A body that resends its own conversation continues on another machine that hosts the model instead of being refused, so this code now means "this chain cannot move", not "the chain's box is gone". Nothing was held open and no engine was reached, so the remedy is real: bring that server back, or send the history the holder no longer can. |
| `queue_full` | 503 | The fleet-wide queue is at `queue_global_depth`, or this caller's credential already holds `queue_per_key_depth` waiters (#342). The per-server cap that used to be a third reason is **retired** (SPEC-R1, #393 comment 14939): once one queue feeds the machines, one box's line depth says nothing about the request. This is admission pressure, not a failure. **Which bound refused decides whether there is a `Retry-After` at all** (#642). The fleet's line carries #362's floored estimate of when a slot may open, not a constant: the waiters ahead of this caller at that bound times that server's recent mean served time, clamped to `[1, queue_wait_timeout_s]` — a hint longer than the router's own queue patience would only tell the client to give up. A busy slot with nothing queued ahead, or a machine with no served request yet, answers `1`, which is the floor the old hardcoded value always answered; nothing is invented for a server the router has not measured (#66). A refusal raised by the caller's **own** share carries **no `Retry-After`**: that caller is not behind a drain — the work ahead of it empties whether or not it waits — so the number it used to receive pointed the #338 discipline ("sleep the hint you were given") at a clock that is not the one blocking it, while the remedy is that key's `waiting_bound` exception. The Messages door relays the header unchanged where one is sent (#312), and a realtime turn gets the same absence. With more than one candidate the walk does **not** stop here (#314): a full queue cost nothing — no slot, no wait — so the request tries the next candidate, and only when every candidate that could have taken it is full does the caller get this 503, whose `Retry-After` is the soonest of those candidates' **measured** estimates — since #548 a candidate the router has never measured is excluded from that `min` rather than voting with its 1-second floor, so the number comes from a machine that has served something, and the floor is published only when no candidate was measured at all (#66 stands: an unmeasured value is not guessed) — **when the fleet bound answered somewhere on the walk** and no header at all when every candidate declined this key's own share (#642), with the message saying that every candidate was full rather than blaming one machine the caller may not be able to see (#206). The refusal row records which bound spoke as `queue_bound` (§4's ledger notes, and `docs/routing.md` §10), because the code cannot: one class covers both rules by ruling (#393 comment 13464). **The sentence says which line is full** (#535 ¶2, maintainer's ruling of 2026-12-13): the fleet bound answers that **the router's** queue is full, and the per-key bound answers that it is **this key's** line — a caller told a *server's* queue is full goes looking for a machine that never refused it, which is the misreading ¶1 rejects for the verdict itself. |
| `queue_timeout` | 504 | A waiter still queued after `queue_wait_timeout_s` gives up. The same code covers both waits, plain and family-affinity-held (`routing/scheduler.py`). **Since #805 it carries `Retry-After`** — the same projection #362 publishes at a fleet-depth `queue_full`: the waiters still in the fleet line once this caller has left it, times that machine's recent mean served time, clamped to `[1, queue_wait_timeout_s]`. This is the longest wait this door hands out, and until #805 it was the only one that sent the caller away with nothing to act on, which is what #730 measured: one client retried six times across 29 minutes and paid the identical wait six times, because the router's answer was a refusal with no number in it. Nobody is moved in the queue for a retry's sake (SPEC-Q1's single order stands); the ruling chose visibility over queue-jumping. **No header when nothing was measured to project from** — a machine with no served sample yet, or a caller that was the whole line — for the reason #642 gives at the per-key refusal: `Retry-After: 1` at the end of a five-minute wait is the instruction #338's storm followed. The Messages door relays it as it relays every other header (#312), a realtime turn gets the same number as `error.retry_after` (§8), and `499 client_cancelled` — the wait that ended because the caller left — carries none, because there is nobody left to hear it. |
| `upstream_timeout` | 504 | The request reached its engine, and the engine had not **begun** its answer when the router's own window ran out — `tunnel_head_timeout_s` on a tunneled server, the wait for the status line and headers, and since #613 the same on a directly dialled server for `upstream_read_timeout` before the first byte of its response. One class because one fact: an engine that was reached and had not begun says nothing about whether the machine is unwell, whichever transport carried the ask, and the same llama.cpp host now reaches the same verdict whichever mode dialled it. It is 504 rather than 502 because a wait ran out, which is what this API's 504 already means, and the code is the same word the ledger writes in `error_class`, so the client, the request log and the Analytics errors-by-class table name one condition the same way. Where the expired window rides on the failure it is named **on that request**'s message — the setting is runtime-editable, and a refusal that quoted its current value could quote a number the request was never held to; a direct read timeout carries no window, so its message names the knob and no number, an unnamed window being honest where a wrong one would not be. Four wordings, two per mode: each names the knob that applies to the request it refuses — a longer `upstream_read_timeout` is not "raise the tunnel head timeout" — and within a mode a non-streamed request is answered in one piece, so the wait ending says the answer did not fit inside it, and the remedies are `stream: true` or a longer window, while a streamed request's head rides with its first token, so silence there says the engine took the request and produced nothing. The attempt is recorded (status 0, `error_class` `upstream_timeout`) and charged to neither the server's error rate nor its fault columns: an engine still composing an answer it cannot send in pieces says nothing about whether that machine is unwell, and a wedge is still caught by the health probe and the tunnel keepalive. A machine nobody could reach at all, and an answer that began and then stopped, stay the 502 `upstream_error` below (#432, #613). On a realtime turn the same refusal arrives as an `error` event, and always with the streamed wording: a turn streams, so its head rides with its first delta and silence there can only mean the engine took the turn and produced nothing (§8, #615). |
| `request_timeout` | 504 | This request's **own** patience (`request_timeout_s`, `3600` by default) ran out and the router ended the wait (#616 option A, maintainer's ruling of 2026-12-13). It is the ceiling over the whole of a request's life — its queue wait and every engine attempt it was given, plus #104's pause between them — and it exists because those halves were unbounded relative to each other: `queue_wait_timeout_s` is 600 s and `tunnel_head_timeout_s` is 300 s **per attempt**, so one request that waited, timed out once, paused and timed out again was held about twenty minutes with nothing in the build bounding the sum. Same ruling the queue's ceiling already follows, one level up: **the client owns its own timeout**, so this is the deliberately absurd backstop for a wait that will never end, not a patience a caller is expected to reach. Three things distinguish it from `upstream_timeout` above, and the distinction is the whole reason it is a separate code. It is the **router** that ended the wait, not a machine's window, so a refusal naming `upstream_timeout` would blame an engine that was still working — #613 ruled that code to be the engine's own wait, reached and silent, which this is not. The message quotes **this request's** ceiling, read when its clock was taken rather than off the live setting (#432's rule for a figure a caller is told). And it carries **no `Retry-After`**: a retry joins the fleet line at the back and pays that wait fresh (SPEC-Q1's single order), so after a wait of this length the honest absence beats a number that invites #338's arithmetic — #642's rule for a hint that is not the clock holding you. It bounds **waiting**, never an answer: a request whose engine begins generating just inside the ceiling finishes, because the clamp sits on the wait for a response head and nowhere after it (cutting a stream mid-answer is #432's structural half, explicitly out of this ruling, and its usage accounting is why). The ledger records whichever decision was made: a null-server refusal row (`server_id` NULL, #133) where the walk had a candidate left and no time for it, and an attempt row naming the machine with `status` 0 and `error_class` `request_timeout` where an engine really was asked and spent the time — charged to neither the error rate nor the fault columns, for #432's reason. The Messages door renders it as that wire's 500 `api_error` (§10's status-driven mapping). Since **#877** (maintainer's ruling of 2026-12-17) **both** doors take it: once per HTTP request, and once per realtime turn, where the same 504 body arrives as the `error` event's error object and the socket stays open for the next turn (§8). |
| `server_offline` | 503 | The server went offline or degraded *while the request was queued*, or was **switched off** while it waited (#406: a disable releases the callers parked on the machine rather than draining them), so a waiter never dispatches into an engine that is gone or unusable. Only the waiter whose `allowed` set holds no other live machine gets this code; the rest stay queued and are awarded elsewhere (`SchedulerRegistry.release_unreachable`, `SchedulerRegistry.cut_server`). |
| `db_pool_exhausted` | 503 | The router could not get a database connection within `pool_timeout` of its own pool (#395). This is the router at capacity, so it answers the way a full queue does — `rate_limit_error` with `Retry-After` — rather than the 500 an unhandled pool timeout used to produce, which a client cannot tell from a crash. `Retry-After` is `queue_full`'s floor of 1 s, not a drain estimate: the router has not measured a queue in front of its pool, and #66's rule is that it invents nothing it has not measured. **Since #454 the condition is capacity rather than arithmetic.** Before it, a request task cancelled while its write waited behind a SQLite lock cost the pool a connection *for the life of the process*: the cancelled driver await invalidated the connection, #175's teardown guard then cut the close off before it could hand anything back, and nothing else ever returns an invalidated record — neither the garbage collector nor time, only `engine.dispose()`. With #395 sizing 20 + 20 against a measured plateau of 35 live connections, five such cancellations turned this refusal into a leak nobody sized for, arriving at a load the fleet was not producing. The teardown now hands any slot it is still holding back under its own deadline and logs `db_stranded_connection_returned` with the pool's status beside it, so a count above zero is a thing to read rather than a thing to guess at. The admin API answers the same condition with `{"detail": "…"}`; the Messages door relays it as its own 529. |
| `client_cancelled` | 499 | The client disconnected, in one of three phases. **Queued** (#169): nothing was delivered and nothing was dialled, so the requestlog records a null-server refusal row with no engine attempt (`routing/scheduler.py`). **In the warm gate's wait** (#361): the slot was granted and the gate was still waiting out `warm_probe_timeout_s` for the model to become resident, so the attempt keeps its `server_id` and its real `warm_gate_ms` — the admission capacity that caller cost — but the class is the caller's, not the engine's. **Dispatched** (#322): the router was already holding a slot and the engine was already working, so it closes that connection — which is what tells a tunnel server's agent to abort its in-flight engine call — returns the slot before anything is recorded, and stops the candidate walk rather than trying another machine. The row keeps its `server_id` and its real `latency_ms`, because the engine really was held, and `client_cancelled` is out of the fault aggregates so a caller's own timeout never reads as an engine failure (#321). `cancel_queued_on_disconnect` and `cancel_inflight_on_disconnect` are separate kill switches over the two phases they watch; the gate's wait is watched by neither — #360 asked whether it should be and was closed as superseded on 2026-11-18 (comment 13440), because the warm-up belongs to the machine, not to the request — and the disconnect is read there once, when the wait ends, only to classify the row. `client_disconnect_poll_s` sets the cadence the two watched phases share. |
| `upstream_error` | 502 | Every candidate failed at the transport level: none could be reached, or a reached engine's link gave up — including an answer that had begun and then stopped inside the read window. The 502 body carries this same word in `code`, not only in `type` (#554): a client switching on the documented column has something to switch on. The message names **which kind** of transport failure it was — the engine could not be reached, its answer stopped within the router's upstream read window, the router had no upstream connection free — and it quotes nothing the transport itself said (#613). One kind no longer lives here on the candidate walk: a reached engine that never began its answer is the wait above, `upstream_timeout`, and not this fault (#613). That is deliberate: the sentence used to interpolate the failure, which made one code hold three different refusals, including `Upstream request failed: ` with nothing after the colon (`httpx.ReadTimeout` has an empty message) and a tunnel failure naming a server id the caller has no business seeing. No window figure is quoted, because a transport failure does not carry the window it expired on — the refusal that does is `upstream_timeout` above. A realtime turn reports the same condition as an `error` event with the same message. The sentence the transport did say — with the tunnel's server id in it, which is the point of not saying it — is logged for the operator, naming the machine and the exception: as `dispatch_transport_failure` where a candidate walk failed, and as `relay_transport_failure` where the single-target Responses state route of §6 could not reach the server that owns the chain. That log line is where the transport's own words survive, because this envelope's `raise … from exc` reaches a handler that renders a response without logging it (#650). What each door adds to the ledger differs: a candidate walk writes an attempt row per machine (`transport_error`, or the engine-patience class `upstream_timeout` where the walk proves the wait ran out before the first byte — #613 — status 0), and the single-target Responses state route of §6 writes a null-server refusal row with this code and the caller's 502, because it has no walk to attribute an attempt to and, before #670, no row at all. |
| `stream_error` | 502 | An upstream stream that failed after the response had begun, so there is no status line left to change. On a realtime turn the session ends the turn with an `error` frame and `response.failed`, and **stays open and usable** for the next one (§8, `proxy/realtime.py`); on a relayed `/v1/chat/completions` or Messages stream the same code arrives as the terminal `data:` error frame the relay writes for a stream that died mid-flight (`proxy/wire.py`), and the attempt row records the class. Both doors read the one sentence `proxy/errors.py::stream_failure_message` returns, so the relay and the turn cannot drift apart, and it names the **kind** of mid-stream failure — the engine stopped answering inside the router's read window, or the connection to it failed — quoting nothing the transport said, for the reason `upstream_error` above gives: the tunnel's own text is `tunnel body failed for server 12: …`, an internal id and the agent's wording on a caller-facing surface (#206, #289, #613). A failure taken **before** the answer gets no part of this code: the engine-patience wait has its own class and wording above (#432, #613) and everything else takes `upstream_error`'s wording, which is why no `stream_error` message claims the engine could not be reached: by the time a stream can die mid-flight, it had begun. And what the caller is not told, the operator keeps — the router logs `engine_stream_died` naming the server, the model and the exception, and a log line is operator-facing, which is the surface #206 does not constrain (#650). |
| `rate_limit_exceeded` | 429 | Per-key cap reached (`rate_limit_per_key_per_min`, default `0` = no cap); `Retry-After` gives the seconds to wait. |
| `rate_limit_exceeded_unauth_ip` | 429 | A source address exceeded the cap on **unauthenticated** traffic — requests with no key, or a key that still needs a database lookup (`rate_limit_per_ip_unauth_per_min`, on by default). Charged before the lookup and refunded when a key turns out valid; a credential already in the key cache is never charged, so a key-holder is not capped for their address (#212). |
| `rate_limit_exceeded_ip` | 429 | A source address exceeded the cap on **authenticated** traffic (`rate_limit_per_ip_per_min`, default `0` = off). Checked after the per-key cap, so a legitimate client normally sees `rate_limit_exceeded` instead. |

**A refusal records why nothing could serve it (#341).** Nothing above changes: the envelope, the
code and the headers are what the client gets, and a refusal never names a machine it withheld. What
is new is what the router keeps on that row — bounded `server_id:reason` pairs listing the hosts
admission ruled out and the rule that took each one out, so `model_unavailable` no longer leaves the
operator guessing whether a machine was switched off, blocked the model, or never advertised it. The
column, its vocabulary and where to read it are documented in the admin guide's Analytics section
(`/analytics/requests`, `/analytics/refusals`); it is an operator's record, not part of this door's
answer.

In a streaming response, a mid-stream upstream failure is delivered as a terminal SSE `error`
event rather than a status code, because the status line has already been sent. A realtime turn
reports the same condition as `stream_error` above, for the same reason.

**A transport failure always gives its slot back (#264).** Every failure the router reports from an
upstream — a connect error, a timeout, a tunneled server whose agent answers with an `error` frame,
a tunneled body that dies mid-stream — reaches the dispatch loop's one failure branch, which charges
the attempt back before anything else. That matters more than the status code: a failure that skipped
the branch left the server holding a slot that nothing else ever released, so the row kept reading
`routable` at its full `max_concurrent` while it answered nothing, and the only way back was editing
the server (rebuilding its queue) or restarting the router — a reconnect was not enough, because
recovery clears the failure count and not the active count. The tunnel transport now raises httpx's
own error types for the same reason the direct transport does, and the loop releases the slot on any
raise that escapes an attempt rather than only on the ones it recognises.

Servers registered with **single-model mode** (#98, admin guide §4.4b) run one model at a
time: a request for a different model waits in that server's admission queue until the model
being served has fully drained, then freed slots follow the usual request-order priority.
Waiting is normal queue admission — `503 queue_full` at queue capacity, `504 queue_timeout`
after `queue_wait_timeout_s` — and scoring prefers other eligible servers while one is busy.

**One ceiling bounds a request's whole wait, queue and attempts together (#616).** The queue's ceiling
is `queue_wait_timeout_s` (`600`) and the wait for an engine's answer head is `tunnel_head_timeout_s`
(`300`) **per attempt**; those two windows never knew about each other, so the sum was free — wait, time
out once, pause, wait again — and one request could be held for about twenty minutes while the walk was
still entitled to more. `request_timeout_s` (`3600`, runtime) is the ceiling over the sum, and a request
that spends it is answered `504 request_timeout`: the router ended the wait, so no machine is blamed and
no `Retry-After` is sent, because a retry pays the line fresh. The same ruling as `queue_wait_timeout_s`
one level up — the client owns its own patience, and the router's number is the backstop for a wait that
will never end. It shortens nothing that is allowed: while any of the ceiling remains the candidate walk
runs as it always did, and an answer an engine has already begun is never cut off. Both doors take it
(#877, maintainer's ruling of 2026-12-17): once per HTTP request, and once per realtime `response.create`.
Per turn rather than per socket, so a conversation may run for hours while each of its turns is bounded the
way a request is, and there is no session-level timeout to discover. §7's row states the
refusal's contract; `docs/routing.md` §6 is where the two clocks are described in request order.

**A request is not parked behind waiters when another candidate could start it now (#314).** The
candidate walk is ordered by whether a machine can *begin* the request this instant: a slot it may
take, nobody already queued ahead of it, no warm-up probe in flight for that model (#103), and the
stored load state reading `ready` — the same fact the warm tier and #122's pin gate trust, kept current
between health cycles by the warm guard's own observations (#227 rule 4). Candidates that can start now
keep their relative order, and the ones that can only queue keep theirs behind it, so the pin, a
profile's strategy and the score ranking still decide between comparable machines. A busy candidate
stays in the walk rather than being dropped: when every machine that could start fails, the request
queues where it would have queued today. A machine whose model the router has not proven resident is
not "startable", so a cold idle server never takes a request away from a warm busy one — the alternative
to a short queue would be paying a model load, and a load dwarfs generation. This is #122's rule for
pins ("not worth the pin when idle candidates sit behind it") applied to every candidate, and it is
step one toward the single dispatch queue (#315), where what a machine can serve decides what a waiting
request is handed to.

The visible consequence for a virtual model is that a pool entry's position is now a *preference*
rather than a hard commitment while that machine cannot start: a `custom` pool listing a busy server
first sends the request to the idle second entry, and `fastest`/`preferred_order` lose their first choice to an
idle peer for the duration of the busy one's queue. The order still decides between machines that are
comparable on this axis, and a request that must wait still waits on the machine the strategy chose.

**What a pin is costing its client is measured, not acted on (#352).** A connection pin keeps one conversation's
requests for one model going back to the server that served them, so that engine's prompt cache stays
warm (#868 moved the pin off the credential onto the conversation; the flip window below stayed on the
credential on purpose); §6.4 has always treated it as a preference, and #122 and #314 above already drop or demote it
when that server cannot usefully take the request. What nothing measured was *why* the client lost its
turn: whether the requests queued on that machine actually outrank this one (§6.1's ranks), or whether
the client is merely late while the machine is full. The router now asks that at each dispatch and
records the answer on the row — `flip_verdict` with `displaced` (outranked there, another server this
key may use could start it now, and its flip window is clear), `cooldown` (the same situation inside
the per-(key, model) flip window `pin_flip_cooldown_s`), `load` (moved off the pin for capacity with
nobody outranking it), `no_alt` (the pinned machine could not start it and no peer could either — a
fact about capacity, not priority: the verdict comes before the outranking is read, so a caller with
nobody ahead of it and a caller behind three `high` requests both land here, #672), and `chain` (a
`previous_response_id` turn, where the reply's state lives on that engine and a flip is not an option
— #355 asks whether that constraint should stay absolute) — beside `flip_pinned_server_id`, the
machine the pin pointed at, and `flip_cost_ms`, what rebuilding this client's prompt there would cost
at #165's prefill rate. `no_alt`'s two callers are separated by the fourth column rather than by a
second verdict name: `flip_outranking` is how many waiters on the pinned machine outranked this request
when the verdict was weighed (#673), so `no_alt` + `0` is a caller who is merely late and `no_alt` + `3`
is one being starved with nowhere to move, `load` always reads `0`, and a `chain` row or a row from
before the column reads `null` because there the count was never taken. Naming it on the row rather
than renaming the verdict is the maintainer's ruling of 2026-12-14: a new enum value would have left
every `no_alt` row already written carrying the conflated meaning for as long as it stays in a window,
and would still have yielded no number to read. `pin_flip_shadow_enabled` is on by default and costs a read of counters the
admission gate already trusts: **no verdict moves, delays or reorders a request**, so a fleet with the
shadow on routes exactly as the same fleet with it off, and the columns stay `null` when it is off
rather than claiming nothing was displaced (#66). The wait a flip would remove is that row's own
`queue_wait_ms`, so the two halves of the trade sit on one row; `GET /admin/api/v1/analytics/flips`
prices them together per (key, model, pinned server) and reports how often the window refused to move
the same client twice, which is the evidence for choosing the window — and for ever spending a
client's cache deliberately. The shadow's own log line is written at `info` only when the verdict
weighed something — a peer that could start the request, or waiters that outrank the caller — and
`no_alt` with nobody outranking goes to `debug` (#672): on the live fleet that single case was 130 of
the container's last 500 log lines, and the row carries every verdict either way.

Each refusal row records the request's own transport (#215): `streamed = 1` when the refusal was
answered on a streaming request, SSE or a realtime turn, so a refusal family that only fires on
the streaming path stays visible to a `streamed = 1` ledger query instead of collapsing into the
plain-HTTP half.
When the warm gate (#103) carries such an engine through a model load, that wait is recorded per attempt
as `warm_gate_ms` (#211) — milliseconds between the slot grant and dispatch, which is excluded from
`latency_ms`, so `queue_wait_ms + warm_gate_ms + latency_ms` is what the client waited. The slot is held
across the whole window, so this is also the capacity a swap occupies while everyone else waits. It is
`null` when no gate ran on the attempt and `0` when the model was already resident.
A load that *failed* is then remembered for `warm_cooldown_s` (#312): the two ways the router learns
that are a warm-up probe that spent real time and failed, and a wait out of a load the engine reported
as `loading` — and `warm_wait_timeout_s` is 120 s because a real load is longer than the queue wait.
While that window is open the candidate is passed over before its slot: no queue time, no warm-up
probe, no engine round trip, no attempt row, because a load that cannot happen must not be attempted
by every request queued behind the first one. When nothing else answers, the caller gets
`503 model_load_failed` with `Retry-After` set to the rest of the window (§7) rather than "warming,
retry shortly". An instant swap-signature refusal is deliberately *not* remembered (#181): the engine
is mid-swap, not broken. The memory ends early whenever something says the engine's state has moved —
it reports the model resident, a request is served, a probe answers, or the server's learned warmth is
invalidated.
The fourth cooldown is a different axis (#333): the three above all bound an engine that is *failing*,
and none of them bounds how often the router deliberately makes a single-model machine **swap**, which
on this fleet costs more than the generation it serves. Two per-machine guards decide that — a model
this router evicted within `model_swap_cooldown_s` is not loaded back onto that machine, and no machine
may make more than `model_swap_cooldown_max_swaps` router-caused swaps per
`model_swap_cooldown_window_s` — with a swap counted only where a load actually pushed something out,
so an engine bringing up its first model and a host that really holds several models pay nothing. A
candidate either guard passes over is skipped in #312's shape (before the slot, nothing paid, no
attempt row) and the walk moves on; when nothing else answers the caller gets `503 model_swap_cooldown`
carrying the rest of the hold as `Retry-After` (§7). Neither guard may become a refusal that starves a
real caller: the ping-pong hold gives way to a waiter on that machine for that model which has already
waited as long as the hold still has to run (read through #314's backlog reader), and the rate cap gives
way once the machine has served nothing for a whole window. `warm_guard_enabled: false` switches this
off with the rest of the gate — that switch means "route exactly as before #103", which is not a
sentence that includes a new refusal class.
The fifth rule about a swap does not refuse one (#400, bounded by #478). A model this machine has served
is not pushed out for a different model until it has served nothing for `model_lease_idle_release_s`
(`60`), so the resident model gets the window in which the next request it could have served warm would have
arrived — and that window stops renewing at `model_lease_s` (`180`), so a model that has been loaded for its
lease is handed over to the next model with traffic waiting for it even while its own traffic is still
arriving. A caller it holds is **queued on that machine** like any other busy-server wait: it pays
`queue_wait_ms`, it is answered `504 queue_timeout` only if it waits past `queue_wait_timeout_s`, and it
is never answered `503 model_swap_cooldown` for this reason. The hold releases early on the same
starvation floor the two guards above use, its idle window restarts every time the resident model serves
while its lease does not, and `model_lease_idle_release_s: 0` switches it off with `warm_guard_enabled`.
`model_swap_cooldown_max_swaps`'s default moved from `4` to `12` on #400: the quiet period was what
protected a resident model's cache then, so the cap is the backstop for pathological churn rather than the
line of defence.
The same probe runs in a fourth shape, on the **router's own initiative** (#334, `prewarm_enabled`,
off by default): on a cadence (`prewarm_interval_s`) it looks for a single-model machine that is doing
nothing else — nothing in flight, nothing queued, no warm-up running, no load cooling off — and asks it
to load the model the fleet actually served most inside `prewarm_window_s`. Nothing a client waits for
is involved: the machine is entered with a non-blocking slot grab only, so a pre-warm never queues, and
if no slot is free at that instant it simply declines. It is declined whenever the target has a waiter
anywhere (that is `model_warming`'s reactive path, not a pre-warm), whenever the machine's resident
model is pinned, wanted by a waiter, or itself in this pass's demand ranking, and whenever #333's
cooldown would refuse the same swap, and since #400 whenever the machine's resident model is inside its
quiet period — a pre-warm is exactly the eviction that rule exists to delay, and a background job has no
reason to jump a queue the router is already holding real requests in. The load is also **priced**
before it is paid for: the median
`warm_gate_ms` this exact server-and-model pair measured on real served loads inside the window,
skipped when that history is empty or above `prewarm_max_warm_ms` — an unknown cost is not a cheap one.
A pass warms at most a few machines, and never a model this router already believes is resident, so a
fleet with many idle engines fills over several cadences instead of putting every machine into a cold
load at once. Conversation data (#165) is not consulted, so a pre-warm cannot favour one client over
another. The attempt writes its own ledger row (`error_class="prewarm_load"`, `router_work`), excluded
from every traffic aggregate; `prewarm_enabled: true` and `warm_guard_enabled: false` together do
nothing, because the load *is* the gate's probe.
A request whose **client disconnects while it is still queued** is cancelled at once (#169):
the queue slot frees for connected waiters and the requestlog records `499 client_cancelled`
(null-server refusal row, no engine attempt). Since **#322** the same watch continues **over the
dispatched attempt**: a non-streaming request races `client_disconnect_poll_s` polling against the
two awaits that can be long — waiting for the engine's response head, and reading its answer — and
on a confirmed disconnect the router closes that connection (`resp.aclose()` then `client.aclose()`;
a tunnel server receives the `cancel` frame with the close, and what the engine then does with its
generation is the engine's business), gives the slot straight back, and stops the walk: no second
attempt, no fault attempt consumed, no health or error-rate movement, no `Retry-After`. The row reads
`499 client_cancelled` too, but attributed to the server that was working and carrying the attempt's
real duration, which is the capacity that caller cost (#321 measured 93 % of one machine's engine
time going to clients who had already timed out). A **streaming** response needs none of this: the web
server cancels the response task when its client goes, and that task's `finally` closes the upstream
and returns the slot exactly as it does today. `cancel_queued_on_disconnect` and
`cancel_inflight_on_disconnect` (both default on) are separate kill switches, one per phase;
`client_disconnect_poll_s` sets how often either phase checks its client. Neither switch covers the
**warm gate's wait** (#361): on a single-model server a granted slot can spend up to
`warm_probe_timeout_s` warming before the engine is asked, and that wait runs to its bound — the
router reads the disconnect once when it ends, so the row says `499 client_cancelled` on that machine
with its `warm_gate_ms` rather than charging the engine a `502 warm_probe_failed`. Whether that wait should end early is not an open question: #360 asked it and was closed as
superseded on 2026-11-18, because the warm-up belongs to the machine, not to the request.

What sustained saturation actually looks like on **servers shared with nobody but their owner**
(live read for #135,
soak B4 across two owner-only single-model machines): waiter queues pin near capacity and queued
requests **wait rather than error** — across the overload phase queues held at ~20/~10 slots with
**zero 504s** while family-affinity waits ran 21–30.5 s under `family_affinity_max_wait_s = 30` — and
a server shared only with its owner, under load, stays listed and routable to that owner
throughout. Run logs on #156.

---

## 8. Realtime sessions — `GET /v1/realtime` (WebSocket) (#100)

The fleet speaks OpenAI *HTTP*; no engine implements OpenAI's bidirectional Realtime *audio*
wire, so a wire-for-wire Realtime proxy would have nothing to proxy to. The realtime path is a
**router-native turn protocol**: one WebSocket carrying JSON events, mapping realtime semantics
— a persistent authenticated session, request → continuously streamed response turns — onto
the same machinery the HTTP streaming path uses: eligibility and pin routing, scoring, per-server
queue admission, failover before the first byte, EWMA metrics, and the RequestLog. Event names
mirror OpenAI's Realtime API where the semantics match one-to-one. Text turns only; audio,
tool-call deltas, and server-side conversation state are out (each turn carries its own history,
exactly like the HTTP chat path).

**Connecting.** `ws(s)://<router>/v1/realtime?model=<id>` — the model is required at the
handshake; an optional subprotocol `realtime.v1.lr` is echoed when offered. Auth is a client
key: `Authorization: Bearer sk-lr-…` on the upgrade request, or `?access_token=sk-lr-…` for
browsers that cannot set headers. The router strips that parameter from its own access log as soon
as it reads it (#269), but the URL also lives in the browser's history and in any proxy in front of
the router — so send the header whenever the client can. The key's IP allow list and rate cap apply.
Keyless sessions are refused even when `allow_anonymous_access` is on (#208): one keyless session
would hold a server slot for minutes, so the socket is the one door that switch deliberately leaves
closed.

Every rejection lands **before** the upgrade completes, as an HTTP denial response carrying the
usual §7 error envelope: 401 `missing_key` / `invalid_api_key`, 403 `ip_not_allowed`,
400 (no `model` param), 404 `model_not_found` (unknown *or blocked* under #99), 503
`model_unavailable` + `Retry-After`, 429 `realtime_session_limit_exceeded` /
`realtime_session_limit_exceeded_ip` (#270, see **Bounds** below). A session that cannot exist fails
the handshake cleanly; no socket opens only to hang.

**Bounds (#270).** Two things used to accumulate without a bound, and neither is a request the §7
limits could see.

- `realtime_max_sessions_per_key` (default **8**, runtime-editable) caps how many sockets one key
  holds open at once; `realtime_max_sessions_per_ip` is the per-address variant, **off by default**
  for the #212 reason that one address is often a whole office behind one exit. A socket past the cap
  is refused before `accept()` with 429 and the codes above — `rate_limit_error`, so the dashboard's
  error histogram still reads normally, but a code of its own because the remedy is different: close a
  session, don't wait. There is deliberately **no `Retry-After`**, since a slot frees when a session
  closes rather than when a clock refills. The per-key request cap does not cover this: it charges one
  token per handshake, so a key capped at 4 requests/minute could still open 4 sessions a minute
  forever (#106's pass opened 400 idle sessions with no refusal). An idle socket has no idle timeout
  of its own: the caps are what make the accumulation finite, and a timer would cut a client's paused
  conversation.
- `realtime_max_queued_events` (default **32**, runtime-editable) caps what one session may bank while
  its turn is running. Turns serialize, so frames sent during a turn wait — and each waiting one is a
  later engine request that takes a queue slot and is billed to that key. The socket's own flow
  control bounds the *bytes* of what waits (30 MB of unread frames cost +1 MB) but never the count, so
  the router now reads the socket continuously into a bounded backlog: a frame past the limit is
  answered with an `error` event (`code: realtime_queue_full`, type `rate_limit_error`) and **dropped**,
  while the events already accepted still run in order. A client that floods itself is told, rather
  than having turns it never asked for queued and run later. Generous by design: a stated bound, not a
  throttle. Both bounds apply to the session opened after the edit, and both are counted per router
  process.

**Events** (JSON text frames; every frame carries a `type`):

| Direction | Event | Shape / meaning |
|---|---|---|
| → client | `session.created` | `{session: {id, model, protocol}}` immediately after accept. |
| client → | `session.update` | `{model?, session?: {temperature, max_tokens, …}}` — session-scoped defaults. A model switch is validated immediately; a bad one answers `error` and keeps the old model. |
| client → | `response.create` | `{input: "<text>" \| messages: […], model?, temperature?, …}` — start one turn. Any field other than `type`/`input`/`messages`/`model` rides into the chat payload as a sampling override, beating the session defaults. |
| → client | `response.created` | `{response: {id, model, server, server_id}}` — the turn started; names the engine model and the server actually serving it. |
| → client | `response.output_text.delta` | `{response_id, delta}` — one streamed chunk. |
| → client | `response.output_text.done` | `{response_id, text}` — the full accumulated answer. |
| → client | `response.completed` | `{response: {id, status: "completed", model, server, usage}}` — `usage` is `{input_tokens, output_tokens}` (Realtime names), or `null` when the engine reported none. |
| → client | `error` | `{error: {message, type, param, code, retry_after?}}` — the §7 error object as an event. |
| → client | `response.failed` | `{response: {id, status: "failed"}}` — closes a turn that already sent `response.created`. |

**Turn semantics.**

- Turns serialize per session: a `response.create` sent while a turn is streaming is read after
  it finishes. Idle sessions hold **no** queue slot; a turn holds one slot on its server for its
  duration, exactly like an HTTP streaming request, so it participates in the §6.2 admission
  accounting (active/queued counters, `queue_wait_ms` in the RequestLog). A realtime turn never
  passes the warm gate, so its rows carry `warm_gate_ms = null` (#211).
- Failure before the first delta behaves like HTTP routing: engine 5xx / transport error →
  next candidate, then `error` `upstream_error`; a head wait that ran out — a tunnel head timeout, or
  since #613 a direct server's read window closing before its response began — ends the walk with
  `error` `upstream_timeout` and the streamed wording of §7, charged to no machine (#432, #615, #613); an
  engine 4xx is relayed as its own error
  object; an engine advertising the model without a chat route gives `endpoint_not_supported`
  (a capability gap, not a health fault). The turn consults and writes the same route-gap memory as
  the HTTP door (#233, #234): a server that has already refused `/v1/chat/completions` is skipped
  before its slot, so a second turn on the same session never pays for that round trip, and the gap
  row that the first refusal produced carries its `gap_reason` (§5). A cold model (engine 503 + `Retry-After`) answers an
  `error` event carrying `retry_after`.
- A turn whose answer the router may not hold is refused the same way as on HTTP (§3, #266): the one
  place realtime reads a body into memory is an engine that ignores `stream`, and over
  `max_response_body_bytes` the turn ends with `error` (`response_too_large`) — no delta, no
  `completed` — plus `response.failed` if the turn had already been announced. A rejected 4xx whose
  error body is itself over the cap cannot be relayed verbatim, so the refusal replaces it before
  `response.created`. Either way the session goes on serving turns.
- **One turn, one ceiling (#877).** Each `response.create` takes the §6 ceiling (`request_timeout_s`) as its
  own absolute deadline when the turn begins, and it bounds that turn's queue wait and every wait for an
  engine's head together — the same sum, the same clock, and the same `request_timeout` code as at the HTTP
  door, delivered as `error` because a socket has no status line. (The residency hold is not one of the
  terms: that gate is an act of the HTTP walk, so a turn's sum is the queue and the head waits.) What it
  does not bound is the session: there is no per-connection deadline, no part of a conversation inherits
  another turn's ceiling, and a turn refused this way leaves the socket open for the next one. The row the
  refusal writes follows #616's rule unchanged — `server_id` NULL where the walk had a candidate and no time
  for it, an uncharged attempt row naming the machine where an engine really was asked. An answer that has
  begun is never cut short: the clamp is on the wait for a head, as it is on HTTP.
- Failure after the first delta never swaps servers over delivered output: the turn closes with
  `error` (`stream_error`) + `response.failed`, the slot is released, and the session stays
  usable — for the next turn or a `session.update` to a different model.
- A key revoked mid-session ends the session at its next turn: `error` `invalid_api_key`, then
  close code 1008. Bad client frames (invalid JSON, unknown `type`, a frame over
  `max_request_body_bytes`) get an `error` event and the session lives.

```python
import asyncio, json
from websockets.asyncio.client import connect

async def main():
    uri = "ws://localhost:8000/v1/realtime?model=llm-chat/qwen"
    async with connect(uri, additional_headers={"Authorization": "Bearer sk-lr-…"}) as ws:
        print(json.loads(await ws.recv()))                      # session.created
        await ws.send(json.dumps({"type": "response.create", "input": "hi"}))
        while True:
            ev = json.loads(await ws.recv())
            if ev["type"] == "response.output_text.delta":
                print(ev["delta"], end="", flush=True)
            elif ev["type"] in ("response.completed", "response.failed", "error"):
                print("\n", ev["type"]); break

asyncio.run(main())
```

---

## 9. CORS and browser clients

The router emits **no CORS headers** (`Access-Control-Allow-*`) on any surface, for any
origin: cross-origin browser JS cannot read responses from `/v1`, the admin API, or the SSR
pages. Preflights get the nearest honest answer the routing already provides — `OPTIONS` to a
`/v1` path, supported or not (e.g. `/v1/chat/completions`), falls into the §2 catch-all and is
answered `404 endpoint_not_supported`; `OPTIONS` to an admin path is a plain
`405 Method Not Allowed`. Because browsers preflight every cross-origin request that carries an
`Authorization` header, browser-based API clients are blocked by construction, and the message
for a *supported* path should be read as "this method/path combination is not offered", not as
"the endpoint does not exist".

This is the deliberate default and it mirrors OpenAI's own posture (their API likewise refuses
browser calls and points developers at server-side clients): client keys are bearer secrets, and
embedding one in page JavaScript makes it public. Server-to-server traffic — SDKs, apps, curl —
never touches CORS and is unaffected. The admin UI does not need CORS either: it is same-origin
SSR, and its defenses are independent of CORS — `HttpOnly` + `SameSite=Lax` session cookies
(`Secure` behind TLS) plus a double-submit CSRF cookie block cross-site writes. One boundary to
know: the §8 realtime WebSocket is reachable from a browser directly (WS handshakes skip
preflight), so the same rule applies there — the key belongs server-side.

If a deployment ever genuinely needs a browser client, open this up on purpose:
`BUNCHA_AI_CORS_ALLOW_ORIGINS` (#118; env or `.env`, a JSON list of explicit origins in the
same shape as `BUNCHA_AI_IP_ALLOWLIST`, e.g. `'["https://app.example.com"]'`). A non-empty
list mounts a `CORSMiddleware` when the app is built, granting exactly those origins — never a
wildcard — for `GET`/`POST`/`PUT`/`PATCH`/`DELETE` with the `Authorization`, `Content-Type`,
and `X-Priority` request headers, and never with credentials (cookies stay same-origin; `/v1`
auth is the bearer key). Preflights from granted origins succeed outright — even for paths the
deployment would answer 404 on the real request, which stays an honest 404, now readable —
while preflights from any other origin are rejected `400` by the middleware itself. An empty
or unset list mounts no middleware at all: an unconfigured deployment behaves exactly as
above, and that remains the default. The setting is boot-only (middleware is assembled with
the app): change it in the environment and restart, not on the Settings page.

---

## 10. Anthropic Messages door — `POST /v1/messages` (#163)

The router speaks **two client wires on the same `/v1` origin**. Everything in §1 above is
OpenAI-shaped; `POST /v1/messages` and `POST /v1/messages/count_tokens` speak Anthropic's
Messages API. v1 is **same-protocol pass-through**: an Anthropic client reaches only servers that
speak that wire, bodies (including SSE streams) relay unchanged, and the router never translates
between wires. The only edits are routing's own: the request's `model` is rewritten to the concrete id
the pool picked when that differs from the name the client asked for, and a JSON answer's `model` is
re-rendered to the name the client sent ("Model names" below); an engine's own status and body relay as
they arrived. Cross-protocol translation is a separate, open decision. The full design record is
[`docs/anthropic.md`](anthropic.md); acceptance tests are `tests/test_anthropic_passthrough.py`.

**Which models are visible.** Candidates at this door are protocol-filtered (#192): only servers whose
protocol set includes `anthropic`, and that set is decided by asking the engine rather than guessing its
family. The discovery probe battery looks for a same-origin `/v1/messages`. LM Studio, llama.cpp, Ollama,
vLLM and OpenAI-compatible gateways all gained Anthropic compatibility at different versions and behind
different deployment flags, so a fingerprinted family name cannot say whether *this* deployment answers the
route — the battery asks the origin itself (`proxy/protocols.py:10-19`). Nothing pins the answer (#239):
`protocols` is not editable on any surface, so a server whose replies stay undecidable (an auth-gated
Messages route, one lone signal) is simply not a candidate at this door until a re-probe decides —
`POST /admin/api/v1/servers/{id}/refresh`, or the next fingerprint cycle. Such a server still routes
OpenAI `/v1` traffic, since that is the surface discovery validated. A model that exists only on servers
without a probed `anthropic` answer is *invisible* here and answers 404 exactly like a genuinely unknown
model; the same model routes normally at the OpenAI door.

**Auth.** The same client keys work on both doors: `Authorization: Bearer sk-lr-…` or,
Anthropic-SDK style, `x-api-key: sk-lr-…` — Bearer keeps precedence when both are present, so
Claude Code works with zero client-side reconfiguration. Client credentials never reach engine
hosts; the router injects each engine's own credential in that wire's shape (Anthropic engines
get both `x-api-key` and `Authorization`). `anthropic-version` and `anthropic-beta` ride
through to the engine untouched; query strings are not routed.

**Model names.** Concrete ids and `username/profile` virtual models all resolve as in §4. On
this door the JSON answer echoes the model name **as asked** — a profile named
`claude-sonnet-4-5-20250929` lets Claude Code type Claude-style names with zero renaming,
while the engine only ever sees the concrete pool id (RequestLog records both, #33; alias
recipe: [`docs/anthropic.md`](anthropic.md) §10). Stream events relay untouched; the OpenAI
door keeps echoing the resolved concrete id.

**Listing.** `GET /v1/models` answers in Anthropic shape (`{"data":[{"type":"model","id":…}]}`,
sorted by id, concrete ids only — profiles excluded, Anthropic-eligible servers only) when the
request carries an `anthropic-version` header; without it the shipped OpenAI listing is
byte-identical. That header selects the **door**, not merely the shape (#192 comment 5017's gap 2,
closed by #64): `GET /v1/models/{model}` retrieve renders the same shape *and* applies the same
candidacy, so a model hosted only on OpenAI-only engines is not retrievable here either — it answers
404 `not_found_error`, exactly as it is invisible in the listing — and a virtual model, which this
listing deliberately omits, is not retrievable on this door at all.

Every entry in **both** shapes carries `capabilities`, `context_length` and `architecture`, read for the
door being served (#64, #800): the operator's declared tag over that door's probe observation over the
engine's floor. `context_length` is the effective window — an operator's declared context length
(`PATCH /admin/api/v1/model-capabilities/{row_id}`, #1071) over the engine-published value, with null
meaning unknown rather than zero. `architecture` is the engine's own modality object (`input_modalities` /
`output_modalities`) repeated from the engine's catalog entry, so the listing answers the modality
question retrieve has always answered. A qualified id reports its own server's values; a profile's
pooled entry, or a bare id asked of retrieve, reports what **every** host offers: a capability is claimed
only when every host that answered claims it and denied when any host denies it, a modality is listed
only when every member published it (`[]` when they share none), and the window is the **smallest**
across hosts, because routing does not narrow by context (#573 ruled that the router never estimates
whether a request fits a machine, so the number is a fact about the hardware and never a route) and
advertising a larger one is a lie. #64
shipped those first two as a union — "whatever routing would do" — and #800 reversed it on the principle
that a shared id must not advertise a feature some of its machines lack; the window was always the
smallest, which is the pattern the reversal follows. The listing is therefore stricter than the hot
path, which still reads candidates one at a time: an image sent to a pool whose entry does not list
`image` is routed to the member that can read it, and what the entry no longer claims is that outcome.
`{}` and `null` mean "nobody has said", never "cannot". On this door a
fingerprinted server answers `embedding: false` however its engine's own floor claims — a wire rule,
because the Messages API has no embeddings endpoint — so an Anthropic client is not promised an
embedding it could not get; an operator's `declared` tag still outranks it (declared > door > floor)
without making such a request serveable here. Per-door capability shapes:
[`docs/anthropic.md`](anthropic.md) §11a.

**`count_tokens`.** Routed like generation — same candidate resolution, warm gate, and failover
(its probe rides the `/v1/messages` route, so a count never loads a JIT model). If no eligible
engine implements the route, the router answers a heuristic
`{"input_tokens": N, "estimated": true}` instead of failing. `max_tokens` is not required; only
`model` and `messages` are. That fallback keys on an engine answering *no such route* — 404, 405, 406
or 501, **and on this route only** a 200 whose JSON body is a top-level `error` object (#231), and it is
also the answer when the route *verdict* rules every host out (#327): a battery that proved this door
absent makes its host a non-candidate, and the estimate is taken instead of the named 404 the exclusion
answers everywhere else, so the context-budget UI still gets a number and nothing is dialled for it. LM
Studio's shim is that second case: it mounts the path and replies
`200 {"error": "Unexpected endpoint or method. (POST /v1/messages/count_tokens)"}`, so treating it as
a served count would leave the client with a body carrying no `input_tokens` and the ledger with a
token-less 200 credited to that server. The router therefore fails over, remembers the gap (#233), and
answers the estimate when nothing can count. The attempt row is logged at the engine's real status 200
with `error_class = unsupported_error_body`, so the Requests page shows that the engine lied rather
than that the router failed, and the row is not counted against the server's health verdict like any
other route gap (§5) — nor in its `errors` column, which is faults; it lands in `unsupported`
beside it (#234). The estimate's own row is a `200` with every token column NULL (#66) and
`error_class = router_estimate` (#617): a client made that request, was answered, and waited, so it is
traffic, while no engine answered it, so it is in no served count, no latency mean, and no machine's error
column. No other route reads the shape: engine bodies ride byte-for-byte, error bodies
included. Design record: [`docs/anthropic.md`](anthropic.md) §9.

**Errors.** Router-generated errors render in the envelope of the door they happened at. The
§7 OpenAI table above describes the OpenAI door unchanged; at the Messages door the same
conditions answer the Anthropic shape `{"type":"error","error":{"type":…,"message":…}}`: 400
`invalid_request_error`, 401 `authentication_error`, 403 `permission_error`, 404
`not_found_error`, 413 `request_too_large`, 429 `rate_limit_error`, and the router's "wait for
capacity" 503s (`model_unavailable`, `model_warming`, `model_load_failed` #312) read as 529
`overloaded_error` with `Retry-After` preserved. The router's own 500s (`server_misconfigured`,
#247) read as `500
api_error` with no `Retry-After`, since retrying a configuration fault cannot help.
Engine-served errors bypass this on both doors: the engine's own
status and body relay byte-verbatim.
