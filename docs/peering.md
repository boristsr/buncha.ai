# Peering — two routers, one federation (#1177 stage 1)

Peering is a **relationship between two routers**. This document says what stage 1 builds, what it
deliberately does not build, and the rules that decide it. It is the current state; the intent behind
it is #129, and the ticket that ships it is #1177.

## 1. What stage 1 is, and what it is not

Stage 1 is **identity, the handshake, and the catalog**. After it, a remote router's models appear on
this one as if they came from an ordinary direct-mode server, and an operator can see who the other
box provably is.

Three things are **not** in stage 1, each in its own ticket:

| Not here | Ticket | Why it is separate |
|---|---|---|
| NAT traversal | #1178 | A peer must be reachable at a plain HTTPS URL today. Hole-punching, relay and a discovery channel are a different problem from deciding who a peer is. |
| Scheduling honesty | #1179 | A remote router's queue, its timeouts, and attribution of a request across two ledgers. A peer is scheduled like any server until that lands, so a slow peer hurts a local request. |
| Traffic routing decisions | #1179 | Nothing in this stage changes which server a request goes to beyond the fact that the peer's models are now in the catalog. |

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
  fingerprint their peer verified without decrypting anything;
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

### 2.2 Revoking an identity

Rotate the key. Nothing deletes the identity row: a missing row mints a fresh identity on the next
boot, which every peer would read as this box becoming someone else. A rotation is only visible to a
peer when that peer handshakes again — which is why it is a peering action and not a Settings toggle.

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
| `state` | `invited` → `pending` → `active`, or `paused`. The first three belong to the handshake; an operator chooses only `paused` and `active`. |
| `peering_code_hash` | The code their side dials in with, stored only as its SHA-256 (#325's precedent). Shown once, 7-day window. |
| `remote_instance_id`, `remote_public_key`, `verified_at` | What their side proved, and when. Empty while nothing is proved. |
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

## 5. The address rules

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
| Resume | yes | **no** — resuming widens (#141) |
| Re-point `base_url` | yes | **no** — it decides where someone's traffic goes |
| Mint or rotate the peering code | yes | **no** — #822: no surface mints a credential as another account |
| Delete | yes | yes |

A foreign peer and a missing peer answer the same `404`, so an id walk cannot learn which peers exist on
another account.

## 7. The peering code

Shown once, stored only as its hash, and valid for 7 days (`PEERING_CODE_TTL`). Two operators on two
machines are the slow path here — one usually pastes the code the day the other sent it — and a code
that never expires is a credential sitting in a drawer.

Rotating mints a fresh window and **overwrites the old hash**, so a paste of a superseded code cannot
complete a handshake later. Deleting a peer destroys the hash: a tombstoned relationship must not still
be dialable.

## 8. Routes

`GET /admin/api/v1/peers`, `POST /admin/api/v1/peers`, `GET /admin/api/v1/peers/{peer_id}`,
`PATCH /admin/api/v1/peers/{peer_id}`, `POST /admin/api/v1/peers/{peer_id}/rotate-code`,
`DELETE /admin/api/v1/peers/{peer_id}` — the whole surface is under the admin bearer or session auth,
and `docs/admin-api.md` §5 lists it with the rest.

`PeerOut` answers two questions together: what this side **asked for** (handle, address, state) and what
the other side has **proven** (instance id, public key, fingerprint, `verified_at`). A peer with nothing
proved is not an error state — it is an invite waiting — so both halves are always present and the
second is simply empty.

## 9. What comes next

- **#1178** — NAT traversal: a peer that is not reachable at a plain HTTPS URL.
- **#1179** — stage 2: capacity honesty for a remote queue, stacked timeouts so a peer's wait does not
  eat this router's queue budget, attribution of a request across two ledgers, and the catalog's
  tenant account and pseudo-server lifecycle.
