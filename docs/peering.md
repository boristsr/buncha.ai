# Peering — two routers, one federation (#1177 stage 1)

Peering is a **relationship between two routers**. This document says what stage 1 builds, what it
deliberately does not build, and the rules that decide it. It is the current state; the intent behind
it is #129, and the ticket that ships it is #1177.

## 1. What stage 1 is, and what it is not

Stage 1 is **identity, the handshake, and the catalog**, and all three are built. After them, a
verified peer's models arrive on this router through an ordinary direct-mode server (§4.1), and an
operator can see who the other box provably is. A peer that has not handshaked has no server row at
all, so it routes nothing.

A federated model is reachable **only by its full id** (`<handle>/<model>`), never by a bare one
(#1186's ruling, §4.2). Federation is **one hop deep**: a peer's catalog holds what that router hosts,
never what it relays from a third one, so a model on this router's wire is somebody's machine that
this router's operator agreed to federate (§4.3).

Three things are **not** in stage 1, each in its own ticket:

| Not here | Ticket | Why it is separate |
|---|---|---|
| NAT traversal | #1178 | A peer must be reachable at a plain HTTPS URL today. Hole-punching, relay and a discovery channel are a different problem from deciding who a peer is. |
| Scheduling honesty | #1179 | A remote router's queue, its timeouts, and attribution of a request across two ledgers. A peer is scheduled like any server until that lands, so a slow peer hurts a local request. |
| Routing a bare id to a peer | #1179 | #1186 ruled that a request naming `llama-3` gets a local machine, not someone else's fleet. Widening that needs a peer queue this router can schedule honestly. |

A peer is **not** a tunnel. The tunnel agent (#41's protocol) is this router talking to *its own*
machine behind NAT; a peer is this router talking to *someone else's* router across the public
internet, and it is HTTPS-only for exactly that reason.

## 2. Identity: a key, not a UUID

#129 §2.1's ruling is that **an instance UUID is not an identity**. Anything can claim to be instance
`X`. A claim that is never proved makes "one physical box is one peer" unenforceable, and lets a second
handle shadow the first — the same class of failure #677 closed for account names.

Identity is therefore an **ed25519 keypair**:

- minted once, at boot, into `instanceidentity` (one row);
- the **private half** stored in #247's envelope, the same encryption as every other stored credential;
- the **public half** in the clear, because it is public and an operator must be able to read the
  fingerprint their peer verified without decrypting anything — that read is
  `GET /admin/api/v1/peering/identity` (#1193), which answers the instance id, the public key, the
  fingerprint, and when the box became itself;
- the instance **UUID is whatever that key signs** — a label the key vouches for, not the identity
  itself.

The row is not a `Setting`, for #839's reason: `reset_runtime_settings()` deletes every setting, and a
router that lost its identity mid-life would silently become a *new* peer to everyone who had already
verified it.

### 2.1 What a signature covers

```
buncha-ai/peer-challenge/1|<instance_id>|<nonce>
```

The instance id is **inside** the signed bytes, not beside them. A signature over a bare nonce proves
possession of a key but not which instance that key belongs to, so a peer could replay an answer it
watched another give. The version is inside the message rather than in a header so a peer speaking an
older shape cannot be read as having proved something under the newer one.

The same key also signs a **read** (#1190):

```
buncha-ai/peer-catalog/1|<instance_id>|<unix_seconds>
```

A timestamp rather than a nonce, because a catalog pull is a poll: the health cycle asks every
`health_check_interval_s` and there is no round trip in which to hand out a nonce. The accepted skew is
120 seconds, which is a replay bound rather than a clock requirement — what a captured request buys an
outsider is two minutes of a model list the verified peer was entitled to read anyway.

### 2.2 Revoking an identity

Rotate the key. Nothing deletes the identity row: a missing row mints a fresh identity on the next
boot, which every peer would read as this box becoming someone else. A rotation is only visible to a
peer when that peer handshakes again — which is why it is a peering action and not a Settings toggle.

**This is a rule for a lever that does not exist yet.** No route and no page rotates the identity key
(#1195 decides what a rotation does to the instance id before anything is built), so `/peers` prints the
fingerprint read-only and says plainly that it is fixed. A page with a rotate button beside a credential
that does nothing would be the worse failure: an operator would believe a wrong trust had been undone
when the key, and every peer's record of it, is unchanged.

### 2.3 The key is in the rotation census

`GET /admin/api/v1/engine-keys` reports which encryption secrets stored rows are still under, and an
operator retires a secret because that page says nothing is left on it. The identity key is therefore
counted in the census, in the pending count, and moved by the drain, alongside a server's engine key
and a notification token (#325's argument, applied to a third kind of credential). **The public half
never moves**: a peer that verified this instance keeps its record of that key across an *encryption*
rotation, and only an *identity* rotation changes what a peer holds.

## 3. The peer row

`peer` is one row per remote router this one federates with, owned by the account that invited it.

| Column | What it means |
|---|---|
| `handle` | The namespace root of every federated model id from that peer: `<handle>/<model>`. A slug, unique among live peers in both the byte-exact and the case-folded form (#677). |
| `base_url` | Where their router answers. `https` only. |
| `state` | `invited` → `pending` → `active`, or `paused`. The first three belong to the handshake. An operator chooses `paused`, `active`, and — as the undo of a pause on a peer that has never proved a key — `invited`. `active` is accepted only where `remote_instance_id` and `verified_at` are both set, so a peer that never proved a key comes back out of a pause as the state it was in, never into the state the catalog trusts (#1204). Only a proved peer moves between `paused` and `active`. |
| `peering_code_hash` | The code their side dials in with, stored only as its SHA-256 (#325's precedent). Shown once, 7-day window. |
| `remote_code_enc` | The code **their** router minted for us, in #247's envelope. Our dial has to put it on the wire, so it is encrypted rather than hashed — the same reason a server's engine key is. Never echoed back. |
| `remote_instance_id`, `remote_public_key`, `verified_at` | What their side proved, and when. Empty while nothing is proved. |
| `challenge_nonce`, `challenge_issued_at` | The freshness anchor we issued them, and when. In the row rather than in one worker's memory, because #1176 means their answer may reach any worker. Spent when it verifies. |
| `last_error` | Why the last handshake stopped, in the words the refusal used. The other router's failure is otherwise invisible on our screen. |
| `deleted_at` | A tombstone. The handle becomes reusable; the row stays for attribution (§16.8). |

Two database rules, not conventions:

- **one live peer per handle** (`ix_peer_handle_active`, plus the folded expression index #1015's
  pattern) — the index is the backstop under a concurrent create, and the route answers `409` first;
- **one live peer per verified remote instance** (`ix_peer_instance_active`) — this is "one physical box
  is one peer" (§129 §2.1). `NULL` is distinct to a unique index, so open invites coexist while no two
  verified peers may be the same box.

## 4. The handle is a claim on a shared namespace

`<server>/<model>` and `<username>/<profile>` share one prefix, and `proxy/eligibility.py` resolves a
prefix as a **server first** and a profile owner second (#207). A peer handle therefore passes the same
check a server registration passes:

- a live server's name outbids it;
- a live account's username outbids it, in the folded form (#677);
- another live peer's handle outbids it.

A peer named `edwards` would otherwise sit in front of account `edwards`'s profile ids.

The check runs **both ways** (#1177 part 3). A server registration, a rename, a name
`free_server_name` invents, and a new account name all refuse a handle a live peer holds — so the
window between inviting a peer and verifying it cannot be filled by somebody else's machine.
`admin/name_checks.py::peer_handle_taken` is the third holder beside a server name and a username,
and it folds case the way #677 ruled.

## 4.1 The catalog: one server row per verified peer

Routing speaks in server rows, so a verified peer gets one (`peering/catalog.py`): a plain `direct`
server named after the handle and pointed at the peer's own HTTPS address, marked with
`Server.peer_id` as the row kind that is a relationship rather than a machine.

| Field | Value | Why |
|---|---|---|
| `name` | the peer's handle | The namespace root of every federated id, so it is never editable. `Peer.handle` owns the name; the server row holds a copy. |
| `connect_mode`, `engine_url` | `direct` at `Peer.base_url` | The ordinary paths do the catalog work: the health cycle probes through the same transport as any engine, and `proxy.discovery` writes the `ServerModel` rows from that answer. It asks the **catalog door** (§4.3) rather than `GET /v1/models`. |
| `allow_nested_router` | on | #139 refuses a server whose engine fingerprints as another buncha.ai, because an *accidental* nesting stacks queues and doubles health checks. A peer is the deliberate case, and the namespacing that made #139 refuse is here the feature. |
| `max_concurrent` | `0` (unlimited, #697) | This router cannot know a remote fleet's admission shape; inventing a cap would throttle another organisation's capacity on a guess. |
| `residency_enabled` | off | #439's hold defends a prefix on this machine's economics. A remote router does its own residency, and a hold here defends nothing measurable. |
| `share_scope` | `owner` | Federated capacity is someone else's hardware, so the account that invited the peer decides who may ask for it. |
| `single_model_mode` | off | #255 infers the flag from engine families, and a buncha.ai peer is not one of them, so nothing writes it from a probe. |

Because the peer's router namespaces its own ids, a federated id is **two prefixes deep** for a
buncha.ai peer: their `box-a/llama-3` arrives here as `<handle>/box-a/llama-3`.

**Lifecycle.** The handshake creates the row switched on, in the same commit as the proof — there is no
window in which a peer is `active` with nothing to route. Pausing the peer switches the row off and cuts
its queue the way a disable does (#406); resuming puts it back; re-pointing the peer moves the address;
deleting the peer tombstones the row through the ordinary server path (§16.8), so request history keeps
its attribution while the handle is released for reuse. A peer verified before this commit shipped is
repaired at boot by `open_missing_catalogs()`, which sweeps **every verified peer** regardless of state
— a paused one gets its row switched off, because opening a catalog is not the same act as putting a
relationship back in rotation — and logs a name collision rather than refusing to start. Resuming a
verified peer that still has no row creates it, since a running router does not re-run that sweep.

Verification switches on a row it **creates**, never one that already exists: `enabled` is the peer's
state and the card's availability switch (#33), and a paused peer is refused at both doors — the
challenge it answers (§8) and the dial route an operator clicks (§9) — so a party holding the peering
code cannot put a paused or switched-off federation back into rotation on its own (#141).

**What the Servers card owns, and does not.** The card keeps its ordinary controls — availability,
sharing, and the engine-key field, which is where a peer's operator pastes the **client key that the
peer's router accepts**. It refuses three edits, because the peer row owns those facts: a rename (the
name is the handle), a re-point (the address is `Peer.base_url`), and a delete (a lone tombstone would
leave an `active` peer with no catalog, and the boot sweep would bring the row back). Each answers
`409` naming the peer's own door (`PATCH` or `DELETE /admin/api/v1/peers/{id}`), which the **Peers
page** (§9, #1203) offers as buttons on that peer's card — so the refusal names where the act does
belong, not only where it is refused.

**The card says it before refusing (#1205).** Those `409`s were the only way to discover the boundary:
`/servers` is where an operator goes to stop a machine, and a peer's row offered a Name box, an Engine
URL box and a Delete button that all refused. A row carrying `Server.peer_id` is now marked **federated
peer** at the head of the card — a link to `/peers`, the page that owns the relationship — and the
three refused controls are absent: Name and Engine URL render read-only, each with the sentence naming
who owns that value, and the action row says a federation is removed on `/peers` instead of offering a
delete. Availability, the label, sharing, concurrency and the engine key stay live, because those
writes do apply.

The guards remain the enforcement, unchanged: a hand-crafted `POST /admin/api/v1/servers/{id}` still
answers `409` on those three fields, and `POST /servers/{id}/roll-name` — the no-JavaScript rename that
would roll any generated-looking name, including a handle like `run-otter` — now refuses a peer's row
with the same sentence as the other two doors. Hiding a control is presentation; the door is the rule.

The two address guards (#284, #289) visit a peer's row like any other direct row: an SSRF rule
governs every dial, and federation is not an exemption.

## 4.2 A federated model is asked for by its full id

`#1186` ruled, verbatim: *"Route only the full id for now, but that may change in future."* In
`proxy/eligibility.py`, a server with `Server.peer_id` set is a candidate **only** for a request that
named its `<handle>/` prefix. A bare `llama-3` therefore keeps meaning "a local box that has it", and
a request that reaches another organisation's machines is a request that asked to.

Two consequences worth stating: a virtual pool cannot federate implicitly, because a profile's members
are resolved through the same clause; and a caller refused on a bare id gets the ordinary `404` with the
peer exclusion on its admission note as `peer_unnamed` (#341), so "nothing has this model" and "the peer
that has it was not named" are distinguishable. Widening the bare-id case is #1179's decision, not a
default.

## 4.3 The catalog door: what a router hosts, not what it relays

`GET /peering/v1/catalog` answers a verified peer with the models this router **hosts**. It exists
because #1177 scope item 6 rules that federation depth is 1, and the obvious source for a peer's
catalog broke that on the first commit that shipped a peer row: `GET /v1/models` lists what its caller
may request, and on a router that includes what it federates from somewhere else. A pulling A would
store B's `c-box/mistral`, present it as `b-handle/c-box/mistral`, and A's users would spend C's
capacity through two queues neither operator agreed to.

The door answers the hosted half only:

* **Own machines.** The set is the inviting account's **own** hosted capacity: this router's admission
  envelope (`authorized_servers`, sharing hours and an active owner included), then narrowed to
  `Server.peer_id IS NULL` so what this router federates is not handed on, **and** to
  `Server.owner_id` equal to the peer's inviter (#1196). That second narrowing is consent, not
  tidiness: `authorized_servers` is a read rule and includes machines another owner set
  `share_scope == all`, so answering a peer from the raw envelope would route someone else's hardware
  for an outside router under a handle its owner never controlled — #141's rule that no surface widens
  who may use another account's object, applied to an outbound federation. An account that wants its
  machine federated invites the peer itself; borrowing a machine is not a licence to export it.
* **No pools.** A virtual profile is a routing construct whose members this router chooses; handing it
  to a peer would advertise an id whose machines the peer cannot see and whose queue the peer could
  steer.
* **The listing shape stays OpenAI's**, with `context_length`, `capabilities`, `architecture` and
  `reasoning_levels` filled from the stored rows, so the pulling side parses it with the code it
  already has and does not re-probe a box it has no engine to probe. `catalog_format:
  "peer-catalog/1"` says which shape the body is.

Who is answered is decided in `peering/catalog.py::hosted_catalog`, and every refusal there becomes an
HTTP status in `peering/routes.py` and nothing else:

| Answer | When |
|---|---|
| `200` | A live peer whose handshake proved this instance id, and whose signature matches its recorded key inside the 120-second window (§2.1). |
| `401` | No headers, an instance id this router has never verified, a stale timestamp, or a bad signature. All four answer the **same sentence** (`catalog.CATALOG_UNAUTHENTICATED`), so the door cannot be used to enumerate who is peered: a caller that probes an instance id with a stale stamp learns nothing it did not already guess (§7's rule for an unknown code, applied to a read). Which of the three failed is the log's `peer_catalog_refused` reason, not the body — an operator debugging their own peer's clock still gets the answer, and a stranger does not. |
| `409` | This router's operator has **paused** the peer. The caller is the peer itself, so it is told the relationship is closed rather than debugging a signature. |
| `503` | This router has no identity row to sign with, which means its database predates the boot pass that mints one. |

The pulling side reads the door for any row with `Server.peer_id`, and **fails closed** when the
door does not answer (#1191's ruling): the verdict tombstones every model row the peer already
holds — ids ingested before the door existed were read from that router's `/v1/models` and may have
been depth-2 — and holds the row degraded with the cause `peer_catalog_refused` naming the door, not
the probe count. There is no fallback to `GET /v1/models`, because the only easier answer is the
wrong one — a peer behind the release that added the door federates nothing until it is upgraded, and
`discovery_peer_catalog_refused` in the log says so with that remedy. Recovery is the ordinary path:
the first cycle the door answers re-ingests, and a tombstoned row that reappears is live again (#88).
A router with no identity row refuses before dialling at all (`discovery_peer_identity_missing`),
rather than reading a peer's answer as if it were its own.

The two halves of a pause are **not** symmetric, which one router cannot show: pausing *our* peer row
switches our pseudo-server off and takes the federated ids off `GET /v1/models`, but it does not close
*their* door — an operator-forced `POST /admin/api/v1/servers/{id}/refresh` still reads that catalog,
because the `409` above belongs to the router whose own operator paused. The door closes when the other
side pauses, and then the pulling side fails closed with `discovery_peer_catalog_refused` rather than
falling back. `tests/test_peering_live_federation.py` measures both halves, on two routers that are each
other's peers over TLS, together with §8's fingerprint cross-check and the depth-1 rule above.

A peer base URL is an outbound address this router will dial, so it is judged by the same guard a
direct-mode engine URL is (#284), not by a looser rule for a friendlier object:

- the scheme must be `https` (#1177 is direct peering; #1178's NAT traversal is not attempted);
- the SSRF tiers apply, including the always-blocked metadata range;
- a URL carries no stored credentials (#275);
- a trailing `/` is not part of the address.

`allow_private_engine_urls` governs private ranges here too: a peer on a LAN address is allowed when
that setting is on, and refused when it is off.

## 6. Who may change what

Ownership is enforced owner-or-admin (#141), with the narrowing rule applied to the writes that matter:

| Action | Owner | Administrator |
|---|---|---|
| List, read | own peers | every peer |
| Rename the label | yes | yes |
| Pause | yes | **yes** — pausing narrows |
| Resume | yes — and only for a peer whose identity is verified | **no** — resuming widens (#141) |
| Undo a pause on a never-verified peer (`state: invited`) | yes — it re-opens the handshake, it does not complete one (#1204) | **no** — resuming widens (#141) |
| Re-point `base_url` | yes | **no** — it decides where someone's traffic goes |
| Mint or rotate the peering code | yes | **no** — #822: no surface mints a credential as another account |
| Paste the code their router minted | yes | **no** — it decides who this router trusts |
| Start a handshake | yes | **no** — it decides what identity this router shows them |
| Delete | yes | yes |
| The peer's server row: its client key, sharing, availability | as any server of theirs | as any server of theirs |
| The peer's server row: rename, re-point, delete | **no** — `409`, the peer row owns those three (§4.1) | **no** — same |

A foreign peer and a missing peer answer the same `404`, so an id walk cannot learn which peers exist on
another account.

`state` carries one further rule: `active` is the handshake's state (§3), so a `PATCH` that sets it on a
peer with no `verified_at` answers `400` and leaves the row where it was. An unverified peer stays
`invited` or `paused` until someone runs the handshake — no edit can put it into the state the catalog
trusts. A paused invite is therefore not a dead end, which it was before #1204: the handshake is refused
while paused (`409`, §7) and `active` is refused without a proof, so the only exit was `DELETE`, taking
the invite with it. `state: invited` is that exit — the row returns to the state the pause took it from,
owner-only, and the handshake can run again once the other side is up.

## 7. The peering code

Shown once, stored only as its hash, and valid for 7 days (`PEERING_CODE_TTL`). Two operators on two
machines are the slow path here — one usually pastes the code the day the other sent it — and a code
that never expires is a credential sitting in a drawer.

Rotating mints a fresh window and **overwrites the old hash**, so a paste of a superseded code cannot
complete a handshake later. Deleting a peer destroys **both** codes — ours, and the one their router
minted for us — along with any outstanding nonce: a tombstoned relationship must not still be dialable in
either direction.

The code **their** router minted for us is kept differently, in #247's envelope rather than as a hash:
ours is only ever compared, theirs has to go on the wire (§8). It is never echoed back either way, and it
joins the rotation census of §2.3 for the same reason the identity key does.

**An invite secret, not a wire credential.** Our own `/v1` refuses this code: the proxy door resolves a
bearer against `clientkey`, and the peering code has no row there, so a peer presenting `peer-…` is
answered `401 invalid_api_key`. What the peer's router presents at our door instead is the **federation
key** (#1199's ruling of 2026-12-29): `POST /admin/api/v1/peers/{id}/federation-key` — owner only, and
only for an `active` peer — creates the synthetic tenant account `peer_<handle>` at the first mint and
reuses it after, mints an ordinary client key under it at the `medium` queue rung (the `anonymous` rung
is ruled out for peers entirely), and shows the value once, exactly the way the peering code is shown.
The mint is a deliberate out-of-band act: the handshake never mints, so a handshake from the other side
cannot create a credential here (#141, #822).

The tenant owns **no servers** — `authorized_servers` is a read envelope keyed on ownership, and a tenant
with a server row would be a federation holding capacity nobody granted it. What it holds is a grant: the
pseudo-server is `share_scope=specific`, and the mint anchors the `ServerUser` row #129 §3 names, so the
federated ids resolve end to end for the peer's router (#1198), while this router's own models reach the
peer only where their owners have shared them with the tenant like any other account. The credential
follows the federation: pausing deactivates the tenant and evicts its cached principals, so the key
answers `401` while the federation is dark and resume reopens it (#406's rule applied to the account);
deleting a peer runs the one account cascade, revoking the key and tombstoning the account so the tenant
name frees for a re-invite — the same tombstone rule this section applies to both codes.

Outbound, nothing changed: what puts a dial credential on the wire is still the *other* router's client
key, pasted onto our pseudo-server's engine-key field (§4.1) or stored with
`POST /admin/api/v1/peers/{id}/remote-code`. Federation reads **both ways** now: this router routes a
peer's models, and a peer's router may present a credential at this router's `/v1` for whatever the
grants allow. §8's *either side may start the exchange* still means either side may handshake — the
federation key is minted by an operator, never by the exchange.

## 8. The handshake

**Two roles, one row.** Each router keeps its own row about the same relationship. The router that sent
the invite holds the code the other dials in with (`peering_code_hash`) and answers the door. The router
that was invited holds the code the other minted for it (`remote_code_enc`) and makes the call. Either
side may start the exchange, and both do the same three things: present a code, get a nonce, sign it.

**The door a peer dials.**

```
POST /peering/v1/challenge   {code}
  → {nonce, instance_id, public_key, fingerprint, expires_at}    peer moves invited → pending

POST /peering/v1/handshake   {code, instance_id, public_key, nonce, signature}
  → {instance_id, public_key, fingerprint, signature, verified}  peer moves pending → active
```

No admin bearer, no session cookie, no client key: the peering code is the credential, and the two
operators exchange it out of band. It is deliberately **not** under `/admin/api/v1`, because an agent
holding an admin token could then complete a handshake as whoever holds that token — #822's objection in a
different shape. Nothing on this door reads or writes beyond the one peer row its code belongs to, and it
routes no inference.

**What the exchange guarantees.**

- An unknown, expired or tombstoned code answers the same `401`, so the door does not map which codes were
  ever issued. A *paused* peer answers `409`: the party holding the code is the peer itself, and it needs
  to know its operator stopped federating.
- The nonce is 32 random bytes, lives in the peer row, and is worth **15 minutes** (`CHALLENGE_TTL`). One
  outstanding per peer — a new challenge replaces the old, so an aged answer cannot pass.
- The signature covers `buncha-ai/peer-challenge/1|<their instance id>|<our nonce>` (§2.1). Everything is
  checked before anything is written: a peer whose signature does not match its published key leaves the
  row exactly as it was, and `last_error` says why.
- A verified answer records `remote_instance_id`, `remote_public_key` and `verified_at`, moves the peer to
  `active`, **opens its pseudo-server** (§4.1), and **spends the nonce** — a re-handshake after an identity
  rotation has to start from a fresh challenge.
- A handle this router cannot claim — a live server already answers to it — answers `409` and leaves the
  peer unverified: `verified` means the peer has a namespace, and the operator has to delete or rename the
  machine holding the name before handshaking again.
- Two live peers cannot claim one verified instance. The route answers `409` naming the other handle; the
  unique index is the backstop under a concurrent handshake.
- The reply carries this router's signature over the same nonce, so both directions are proved in one round
  trip and neither side has to call twice to be trusted.

**Trust on first use.** Nothing here knows the other router's key beforehand, which is why the fingerprint
appears on both halves of the exchange: it is the value two operators read aloud to each other to confirm
they are looking at the same box. Each reads their own side from `GET /admin/api/v1/peering/identity`
(#1193) and the other side's from their peer's row — before that route the fingerprint of *this* router
was reported on no surface here, so the comparison had one half. On the console both halves are on one
page: `/peers` prints this router's instance id and fingerprint under **This router's identity** and the
peer's on its card (#1206), and the page takes the first from the same helper the route answers from, so
the two surfaces cannot show two strings for one identity. A fingerprint confirmed wrongly is undone by
rotating the key (§2.2) — which is not built yet (#1195), so until it is, this key cannot be changed and
the comparison is the only protection there is.

**Starting it from this side** is `POST /admin/api/v1/peers/{peer_id}/handshake`, owner-only. It needs the
code that router minted for us, pasted with `POST /admin/api/v1/peers/{peer_id}/remote-code` and stored in
#247's envelope, never echoed back. The dial re-runs the address guard rather than trusting the value
saved at the invite (#284: a DNS answer may have changed since). A failed dial changes no state — an
unreachable peer is still `invited` — it writes `last_error` and answers `502`, or `400` when the address
is the thing being refused.

**No throttle on this door, and why.** The code is 24 random bytes and the nonce 32, so guessing one is not
a budget a caller can spend. The work a request costs is one hash comparison and one ed25519 verify, both
microseconds: no key derivation, no engine call, no queue. The surfaces that do carry a guard (#244, #290)
are the ones where a wrong answer is cheap to try and the work behind it is argon2.

## 9. Routes

`GET /admin/api/v1/peers`, `POST /admin/api/v1/peers`, `GET /admin/api/v1/peers/{peer_id}`,
`PATCH /admin/api/v1/peers/{peer_id}`, `POST /admin/api/v1/peers/{peer_id}/rotate-code`,
`POST /admin/api/v1/peers/{peer_id}/remote-code`, `POST /admin/api/v1/peers/{peer_id}/handshake`,
`DELETE /admin/api/v1/peers/{peer_id}` — that surface is under the admin bearer or session auth, and
`docs/admin-api.md` §5 lists it with the rest. The same eight calls, plus `GET /admin/api/v1/peering/identity`,
exist as **nine MCP tools** (#1201), so an agent with one admin token runs the whole flow including the
read of its own fingerprint; the code still appears only in the create and rotate answers, and the tool
descriptions carry #141's asymmetry so an agent reads which permission it lacks before it dials.

`GET /admin/api/v1/peering/identity` (#1193) is on its own prefix because it is a fact about this box
rather than about a peer row: one identity per router (§2), readable by any signed-in account, since the
three values it answers are already sent to every router that completes a handshake here. It sits apart
from `/peers/{peer_id}` for the mechanical reason too — a literal under that prefix would meet the id
parser.

The same relationship is managed on the **`/peers` page** (#1203): one read and seven writes, posted to
`/peers` and `/peers/{peer_id}[/state|/rotate-code|/remote-code|/handshake|/delete]`. The door's single
`PATCH` becomes two posts here — `/peers/{id}` for the label and address, `/peers/{id}/state` for pause
and resume — so a card has one button per act rather than a form that sends three fields. It is not a
second implementation: both doors call the same functions in `admin/peering.py` (`invite_peer`,
`edit_peer`, `rotate_code`, `accept_remote_code`, `begin_handshake`, `revoke_peer`), so a card cannot
offer a write its own route refuses and the two surfaces cannot tell two stories about the same row —
the rule #660 and #755 set for every other page. The page renders §6's asymmetry rather than
re-deciding it: an administrator looking at somebody else's peer sees its state, its fingerprint and its
owner, and is offered only Pause and *Remove peer*. Pause is on every card, verified or not, because
holding an invite whose other side is down is a thing an operator does (§6); a paused card of their own
offers Resume when the identity is proved and *Return to invited* when it is not (#1204). One read is not a
card: **This router's identity** prints this box's instance id, key fingerprint and the moment it was
minted, from `own_identity` — the same helper `GET /admin/api/v1/peering/identity` answers from — because
§8's cross-check needs both fingerprints on screens and this is the page an operator is already reading
them on (#1206). It carries no control: rotation is not built (#1195). The page is gated on a signed-in
session like every other page, and a suspended account is refused all seven writes, as
`require_active_account` refuses them on the door.

`POST /peering/v1/challenge` and `POST /peering/v1/handshake` are the door the other side dials (§8): no
bearer, gated by the peering code alone. `GET /peering/v1/catalog` (§4.3) is the same door's read half:
no bearer and no code, gated instead by the caller's instance signature, because a catalog is pulled on
every health cycle while a peering code is spent on one handshake and expires (#1190). All three carry a
credential the handler reads itself, so `tests/route_census.py` classes them as credential doors rather
than as routes that may answer a stranger — each of them answers `401` to one.

`PeerOut` answers two questions together: what this side **asked for** (handle, address, state) and what
the other side has **proven** (instance id, public key, fingerprint, `verified_at`). A peer with nothing
proved is not an error state — it is an invite waiting — so both halves are always present and the
second is simply empty.

The credential fields answer in the negative: `peering_code_present` and `peering_code_expires_at` for the
code we issued, `remote_code_present` for the code they issued us. `challenge_pending` says a nonce is
outstanding, which is the answer to "did their router call me back?" without reading a log, and
`last_error` is the sentence the last handshake stopped on.

## 10. What comes next

- **#1178** — NAT traversal: a peer that is not reachable at a plain HTTPS URL.
- **A credential a peer presents at our `/v1`** — shipped in **#1199**, in stage 1 per the 2026-12-29
  ruling (this section once listed it under #1179; the ticket's scope item 5 won): minted on demand and
  out of band under the peer's tenant account, at the `medium` rung (§7), with #1198's end-to-end tests
  landing alongside. What remains of the inbound half is #1179's queue work below — a credential is not
  scheduling honesty, and the two were only ever bundled by the stage question.
- **#1179** — stage 2: capacity honesty for a remote queue, stacked timeouts so a peer's wait does not
  eat this router's queue budget, attribution of a request across two ledgers, and whether a bare model
  id may reach a peer (§4.2).
