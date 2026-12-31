"""SQLModel tables for the full §9 data model."""
from __future__ import annotations

import enum
from datetime import UTC, datetime

from sqlalchemy import Column, Index, Text, column, func, text
from sqlmodel import Field, SQLModel


def utcnow() -> datetime:
    """Timezone-aware UTC. SQLModel's UTCDateTime stores naive UTC in SQLite and
    returns tz-aware values on read, so all comparisons stay consistent."""
    return datetime.now(UTC)


# --------------------------------------------------------------------------- enums
class KeyPriority(str, enum.Enum):
    """Queue priorities, the two halves of the combined dispatch rank (§6.1).

    `anonymous` (#208) is the keyless tier, modelled instead of a bare constant past the rank table.
    It is not an entitlement and no write path can mint it: the REST key schema and the admin key form
    both refuse it, no page lists it, and the `x-priority` header cannot ask for it — a credentialed
    client sending it gets `medium` like any unrecognised value. It exists so the rank table is total
    over the model, which is what makes a key row whose priority was set by editing the database
    directly degrade to the keyless tier at admission rather than fail to load.
    """

    low = "low"
    medium = "medium"
    high = "high"
    anonymous = "anonymous"


class ConnectMode(str, enum.Enum):
    tunnel = "tunnel"
    direct = "direct"


class PeerState(str, enum.Enum):
    """How far a federation with another router has got (#1177 stage 1).

    ``invited`` — this side wrote the row and minted a peering code; the other router has not
    proven itself, so nothing about its catalog is trusted yet.
    ``pending`` — a handshake is under way: the challenge was issued, its signature has not been
    verified. Separated from ``invited`` because an operator asking "did their router call me back?"
    needs a third answer, not a guess between "no" and "halfway".
    ``active`` — identity verified and the peer's catalog is being kept.
    ``paused`` — an operator stopped federating with it without deleting the row, its peering code
    or the key it proved. Same shape as a disabled server (#33): a cause the operator can undo.
    """

    invited = "invited"
    pending = "pending"
    active = "active"
    paused = "paused"


class ServerStatus(str, enum.Enum):
    offline = "offline"
    online = "online"
    degraded = "degraded"


class NodeType(str, enum.Enum):
    fast = "fast"
    slow = "slow"
    auto = "auto"


class ShareScope(str, enum.Enum):
    owner = "owner"
    specific = "specific"
    all = "all"


class ModelStatus(str, enum.Enum):
    ready = "ready"
    loading = "loading"
    unloaded = "unloaded"


class ServerModelSource(str, enum.Enum):
    """Where a model row came from (#523).

    ``advertised`` — the engine listed this id on ``GET /v1/models``, which is how every row this router
    wrote before #523 was made. ``inferred`` — the engine refused that route, and a **detected engine
    family** named the id somewhere else (its own native endpoint, or the one entry that family ships).

    The distinction is not bookkeeping: an inferred row is this router's claim about someone's machine,
    and it is the only kind of catalog entry that can be wrong about an engine that was simply
    misconfigured. Storing it is what lets the server card say so, and what lets an operator who finds a
    model they never advertised trace which cycle wrote it.
    """

    advertised = "advertised"
    inferred = "inferred"


class ModelAccessMode(str, enum.Enum):
    """Per-server model availability modes (#99).

    Controls which of a server's discovered models are advertised to clients and routable,
    WITHOUT removing the server or its models from the engine:

    - ``blocklist`` — every model available EXCEPT the selected ones. The default; with an
      empty selection this is exactly the pre-#99 behaviour (all models available).
    - ``allowlist`` — ONLY the selected models are available.
    - ``disabled`` — no model from this server is available (the server stays registered and
      discovered but serves nothing until models are re-enabled).

    The selection lives on the **server** (bare engine ids in ``Server.model_selection_json``),
    so a re-discovery can never silently re-enable a deliberately blocked model.
    """

    blocklist = "blocklist"
    allowlist = "allowlist"
    disabled = "disabled"


class EngineType(str, enum.Enum):
    """Inference-engine families the router can fingerprint from an endpoint's shape.

    Stored on ``Server.engine_type`` as the plain string value (not the enum member name) so
    ``llama.cpp`` keeps its canonical spelling. Discovery uses this to pick which engine-specific
    endpoints to probe for context length and capabilities (#84, #85).
    """

    vllm = "vllm"
    ollama = "ollama"
    llama_cpp = "llama.cpp"
    lmstudio = "lmstudio"
    strata = "strata"
    omlx = "omlx"
    # Audio engines that speak one OpenAI audio door and nothing else (#523). Both were found by
    # registering real machines: Kokoro-FastAPI behind `POST /v1/audio/speech`, and a Parakeet ONNX
    # ASR shim behind `POST /v1/audio/transcriptions`. They are families rather than the `openai`
    # floor because each says something the floor cannot: which surfaces it mounts, and (for the
    # shim) which models it holds — the shim never answers `GET /v1/models` at all.
    kokoro = "kokoro"
    parakeet = "parakeet"
    # #1032: a gateway fronting several single-model machines behind one endpoint. A family rather
    # than the `openai` floor because it says something the floor cannot read: the effort levels each
    # model takes, forwarded on its own listing entry because reading a listing costs no model load.
    llama_swap = "llama-swap"
    openai = "openai"
    # #139: the endpoint is not an engine at all but another buncha.ai instance (a
    # misconfigured engine_url, or an intentional nesting). Unsupported to route through;
    # discovery refuses such a server unless Server.allow_nested_router explicitly allows it.
    llm_router = "llm_router"
    unknown = "unknown"


class VirtualStrategy(str, enum.Enum):
    any = "any"
    # #988: the strategy formerly named `best`; the pool order is the owner's preferred order.
    preferred_order = "preferred_order"
    fastest = "fastest"
    custom = "custom"
    # #1033: the temporary `best` write alias #988 added for the migration window is gone. The one
    # live deployment migrated its profiles to `preferred_order` (its config export reads five of
    # them, zero `best`), so accepting the old spelling would only hide a client that never updated.


# --------------------------------------------------------------------------- tables
class User(SQLModel, table=True):
    __tablename__ = "user"
    # Active-scoped uniqueness (§6.5): usernames are unique among live accounts only.
    # Tombstoned rows (deleted_at set) are excluded from the index, so a deleted account's
    # name is reusable; disabled-but-not-deleted accounts still reserve theirs.
    __table_args__ = (
        Index(
            "ix_user_username_active", "username", unique=True,
            sqlite_where=text("deleted_at IS NULL"),
        ),
        # #1015: case-folded uniqueness among live accounts. The byte-exact index above backstops
        # only exact duplicates; this expression index makes the database refuse `Alice` beside `alice`,
        # covering concurrent signups, a second worker and a hand-edited row.
        Index(
            "ix_user_username_fold_active", func.lower(column("username")), unique=True,
            sqlite_where=text("deleted_at IS NULL"),
        ),
        # Email is unique among live accounts too (§10.4 signup). NULL emails are excluded, so
        # existing accounts without an email never collide with each other.
        Index(
            "ix_user_email_active", "email", unique=True,
            sqlite_where=text("deleted_at IS NULL AND email IS NOT NULL"),
        ),
    )
    id: int | None = Field(default=None, primary_key=True)
    username: str  # unique among active rows via ix_user_username_active
    email: str | None = None
    password_hash: str = Field(repr=False)
    is_admin: bool = False
    is_active: bool = True
    # #353: the account's own UI language, chosen on the Profile page. Nullable in the #66 sense:
    # "no choice yet" is a different state from "chose English", and the former follows the operator's
    # `ui_locale` default while the latter overrides it. Values are validated on the write against
    # `i18n.SUPPORTED_LOCALES`; a row naming a locale a later release dropped falls back at render
    # rather than breaking the page.
    locale: str | None = None
    created_at: datetime = Field(default_factory=utcnow)
    # #276: set when this account's password changes, or when it is reactivated after a
    # deactivation. A session cookie stamped earlier than this is refused even though its
    # signature is valid — the credential rotation is the recovery step, so the cookie an
    # attacker copied before it must stop working. Nullable: an account that never rotated a
    # password has no stamp, and no old cookie to refuse.
    sessions_invalidated_at: datetime | None = None
    # #288: the bearer half of a password change, and deliberately opt-in. Set only when the
    # change was made with "require all clients to login again" ticked, because an inference key
    # or an agent's admin token is a credential that was handed to somebody else and killing it
    # on routine password hygiene breaks working clients. A token or key whose `created_at` is
    # earlier than this is refused: the row survives, so per-key statistics (#168) and
    # `RequestLog.key_id` attribution stay intact. Nullable, like #276's column.
    credentials_invalidated_at: datetime | None = None
    # The leaderboard opt-out. Every other usage figure in this product is scoped to the reader — an
    # account reads its own, an admin reads everyone's, and #206 masks the accounts in between — so a
    # leaderboard is the first surface that ranks accounts against each other *by name*, on a page
    # anyone signed in can reach. This column is the account's own answer to that, and opting out is
    # whole-account: the user row, the servers it owns and its keys leave the boards together, because
    # a server board that still names an opted-out owner's machine answers the question the flag was
    # asked to avoid. Deliberately not `ClientKey.privacy_mode` (#141): that is the routing rule about
    # a key's identity in flight, this is about a report about an account. Visible by default — an
    # opt-in board would ship empty and read as broken.
    hide_from_leaderboard: bool = False
    # Soft-delete tombstone (§16.8): set instead of hard-deleting so request history
    # keeps its user attribution. Anonymized on delete (username/email/password wiped).
    deleted_at: datetime | None = Field(default=None, index=True)


class ClientKey(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="user.id", index=True)
    name: str
    key_hash: str = Field(unique=True, index=True, repr=False)
    key_prefix: str  # first chars for display only
    priority: KeyPriority = KeyPriority.medium
    privacy_mode: bool = False
    # #342's per-key lift. `NULL` means this key queues under the router's own bound
    # (`queue_per_key_depth`); a number is the exception the admin named for this credential, and `0` is
    # the extreme form of it — this key's line is unbounded. The convention every other queue knob follows
    # (#407) is what makes `0` mean "off" here too, so one column carries both a tighter and a looser
    # exception without a second flag. Nullable rather than defaulted: a key minted before this column
    # inherits the router-wide number, which is the answer it already had.
    waiting_bound: int | None = Field(default=None)
    created_at: datetime = Field(default_factory=utcnow)
    revoked_at: datetime | None = None


# #277: why a server is out of rotation because a **policy** turned it off rather than a person.
# Two values, one per guard (#277's switch, #289's moved address), and the sentence a card prints for
# each lives in `templates/servers.html` beside the badge. The column exists so that lifting the policy
# can put back exactly the machines the
# policy stopped: `enabled` alone cannot tell "the operator's switch turned this off" from "its owner
# turned it off", and #194 says re-enabling is the owner's decision, so a blanket re-enable on the way
# back would spend other people's machines on their behalf. Nullable on #66's rule — a row written
# before this column carries no guard verdict, which is the same as "nobody turned it off".
GUARD_PRIVATE_ENGINE_URLS = "private_engine_urls"

# #289: the second reason a policy takes a row out of rotation — the engine **address moved**.
# The column above answers "the switch went off and this URL is in the private tier", which is a
# decision about policy that gets undone when the switch goes back on. This value answers a different
# fact: the host stored in `engine_url` still says the same thing, but what it resolves to *today* is
# somewhere the guard has never permitted — a link-local or cloud-metadata address, a multicast or
# unspecified one, or the private tier while the switch is off. DNS is the thing that changed, not the
# settings row, so nothing gets to undo this on its own: #277's release pass puts back exactly the rows
# its own switch stopped (`disabled_by_guard == private_engine_urls`), and sweeping a moved-address row
# back in because somebody turned a switch on would put a metadata endpoint back in rotation. The row
# comes back the way every other row does — its owner re-enables it, which clears the marker (#194).
# Same rule as above: routing reads `enabled` and ignores this column, which is a cause.
GUARD_ENGINE_ADDRESS = "engine_address"


class Server(SQLModel, table=True):
    # Active-scoped uniqueness (§6.5): server names are unique among live servers only,
    # globally across owners so the `server/model` namespace prefix stays unambiguous.
    # Tombstoned servers keep their friendly name for analytics but are excluded here, so a
    # name becomes reusable once every copy of it has been deleted.
    __table_args__ = (
        Index(
            "ix_server_name_active", "name", unique=True,
            sqlite_where=text("deleted_at IS NULL"),
        ),
    )
    id: int | None = Field(default=None, primary_key=True)
    owner_id: int = Field(foreign_key="user.id", index=True)
    name: str
    # Human-readable label (#207 option 2): free text — deliberately NOT a slug, NOT unique, and
    # NOT an addressing key. `name` above stays the only thing routing, sharing and attribution
    # resolve on (`<server>/<model>` public ids, the bare-id prefix match, `name_checks`), so this
    # column is decoration: it never enters id resolution, uniqueness, or any privacy rule keyed on
    # identity. None means "no label" and every surface falls back to the slug — no default is
    # invented, because an operator leaving it blank must keep reading the name they registered.
    display_name: str | None = None
    # Set only on a peer's **pseudo-server** (#1177 stage 1, part 3): the server row a verified peer's
    # catalog is ingested into, named after the peer's handle and pointed at the peer's own HTTPS
    # address. It is read wherever a relationship must not be treated as a machine — the queue is
    # another router's, the handle is not this row's editable name, and a federated candidate is only
    # offered to a caller that named the prefix (#1186's ruling). A marker column rather than a lookup
    # on `name`, because a peer handle becomes reusable once its peer is tombstoned
    # (`docs/peering.md` §4): a live server named like a dead peer is an ordinary box. Nothing writes it
    # until the catalog commit; the column and the namespace guard land together so a handle cannot be
    # claimed by a peer before there is a place to record the claim.
    peer_id: int | None = Field(default=None, foreign_key="peer.id", index=True)
    connect_mode: ConnectMode = ConnectMode.tunnel
    engine_url: str
    tunnel_token_hash: str | None = Field(default=None, unique=True, index=True, repr=False)
    engine_api_key_enc: str | None = Field(default=None, repr=False)
    # Plain HTTP to a public engine (#284): the SSRF guard's verdict, stored because the guard has
    # already resolved the address at save time and a page render must not pay for DNS to answer a
    # badge. True only for a `direct` row whose scheme is not `https` and whose host resolved outside
    # the private/loopback tier. Both exclusions are deliberate: a `tunnel` row's `engine_url` is what
    # the agent dials on the engine's own machine, so the scheme there describes nothing the router
    # sends (#283), and an engine on loopback or the LAN is the normal self-hosted shape — the router
    # terminates TLS for its own clients. Warning state only, never a routing rule or a refusal, and
    # not an input field: it is recomputed by every save that re-validates `engine_url`. Rows written
    # before this column existed are backfilled for literal public addresses; a host given as a name
    # carries False until its next save, because only DNS can classify it.
    insecure_transport: bool = False
    # #1037: True when the save/health-cycle resolution of this direct row's host answered with a
    # public-tier address. Public-tier direct rows re-resolve at connect time (per connection, not
    # per request) and refuse the dial if DNS has moved into the private/loopback/metadata tiers;
    # already-private rows keep #289's no-lookup-on-dispatch rule and stay False.
    engine_address_public: bool = False
    status: ServerStatus = ServerStatus.offline
    # Engine fingerprint (#87): which inference engine family this endpoint runs, detected from
    # the shape of its model/version endpoints. Drives which engine-specific probes discovery uses
    # to read context length and capabilities (#84, #85). None until the first successful probe.
    engine_type: str | None = None
    engine_version: str | None = None
    engine_detected_at: datetime | None = None
    # Wire protocols this server answers (#192): which client-facing API dialects the engine
    # behind engine_url actually speaks — "openai" (the /v1 surface discovery validated) and
    # "anthropic" (the Messages API mounted same-origin, probed without inference; claimed by
    # LM Studio, llama.cpp, Ollama, vLLM and other deployments that route /v1/messages).
    # A plain JSON string list, written **only** by discovery's fingerprint cycle — there is no
    # admin pin (#239), so a forced refresh cannot overwrite a setting nobody can re-set.
    # Empty means *never protocol-probed*: reads report it as unknown (#239), while routing treats
    # it as OpenAI-only — the pre-#192 behaviour, so existing rows need no data migration. An
    # explicit `["openai"]` is a different fact: a probe ran and found no second dialect.
    protocols_json: str = Field(default="[]", sa_column=Column(Text, nullable=False, server_default="[]"))
    # The capability matrix's route dimension (#197) lives in :class:`RouteVerdict`, one row per
    # (server, route) rather than one JSON document here (#332, answering #308). The same ownership rule
    # as the column above (#239) and the same vocabulary: discovery's fingerprint cycle is the only
    # writer through `proxy.route_matrix.store_matrix`, there is no pin, and *no rows* means *never
    # probed* rather than "nothing supported". Routing reads it in exactly one place (#327): eligibility
    # drops a host that has proven the requested surface absent, batched for the whole candidate set once
    # per request. See that class for why rows replaced the blob.
    # Manual on/off switch (#33): independent of health. A disabled server is never a routing
    # candidate even while its tunnel is connected or a probe reports it online.
    enabled: bool = True
    # #277, #289: which policy took this server out of rotation, or None when a person did. Set by
    # `admin.engine_policy.reconcile_engine_urls` when `allow_private_engine_urls` goes off and the
    # stored `engine_url` no longer passes the guard, and by `enforce_engine_addresses` when the
    # health cycle resolves that host somewhere the guard forbids. Cleared when the switch lifts and
    # the URL passes again, and by any enable the owner performs themselves — never by the address
    # pass, which has no release (#194). Not a second on/off switch: routing reads `enabled` and
    # ignores this column, which is a cause, not a state.
    disabled_by_guard: str | None = None
    # The sentence the guard that took this row out produced, kept so the card and the API can name
    # **which** address the guard saw (#289: "resolves to a blocked address (169.254.169.254)"). The
    # marker says who did it; without this the card could only say a guard did it and send the owner to
    # work out what to re-point. Cleared with the marker, never read by routing, and never a second
    # source of truth about the address: it is a record of the verdict the pass made at the moment it
    # moved the row, not a live lookup — a page render must not pay for DNS, which is #284's rule for
    # `insecure_transport`, and an answer that drifts between renders would describe the resolver
    # rather than the decision. Nullable on #66's rule: rows written before #277 have no guard verdict
    # either, and #277's rows have only the marker.
    guard_reason: str | None = None
    # Offline backoff (#32): consecutive failed health probes since the last success, and the
    # wall-clock time before which the router will next retry the server. Drives the exponential
    # Retry-After returned for requests to models cached on this server while it is unavailable.
    backoff_attempt: int = 0
    backoff_until: datetime | None = None
    node_type: NodeType = NodeType.auto
    max_concurrent: int = 1  # router-side admission cap (§6.2). Default 1 (#145): self-hosted
    # single-model engines thrash with >1 request in flight, so
    # the safe value is the accidental one on every create path (SSR form, ServerCreate, MCP).
    # Fully editable per server. **0 means unlimited** (#697): the router stops counting against
    # this row and admits whatever the engine answers for; a provider's own limit (deepseek's 2500
    # is the example the rule came from) stays the engine's fact and is not emulated here.
    # Single-model mode (#98): some engines keep only ONE model resident — which families do is
    # derived in `proxy/single_model.py`, and oMLX is not one of them (#440). Interleaving
    # different models across this server's slots makes the engine unload a model mid-request.
    # When True, concurrent requests on this
    # server may only target the same model — a request for another model queues until
    # the current model's requests have all drained, then admission follows the router's
    # request-order priority (routing/scheduler.py).
    single_model_mode: bool = False
    # Who owns the `single_model_mode` value above (#255). Inference runs on fingerprint cycles
    # only — the first successful one, and a forced refresh — and it only ever turns the flag
    # ON, never off. `single_model_human_set_at` is stamped by every surface where naming the
    # value is a decision: a create payload that explicitly carries the field, a PATCH or form
    # save that *changes* it (an echoed field is not an edit — #243's round-trip precedent), a
    # config document that names it. While that marker is set, inference never touches the flag.
    # `single_model_inferred_at` is when inference last ran, and `single_model_evidence` is the
    # plain sentence explaining the verdict ("on: LM Studio reports one model resident") — an
    # inferred behaviour nobody can see is indistinguishable from a bug (#255 review).
    single_model_human_set_at: datetime | None = None
    single_model_inferred_at: datetime | None = None
    single_model_evidence: str | None = None
    # Conversation residency enforcement (#439): the acting half of #165's residency rule, which
    # Phase 2b left as a shadow. Where True *and* `conv_residency_enabled` is on, a conversation at
    # or above `conv_residency_floor_chars` keeps this server's (server, model) pair while it is in
    # flight, for `conv_residency_grace_s` afterwards, and until it has owned the pair for
    # `conv_residency_window_s` in one run; an arriving request from a *different* conversation waits
    # before it may take a slot — never while holding one, and never past
    # `conv_residency_hold_cap_s`, which is the starvation floor. #441 is what bounded those three,
    # and #446 is what made the run a yield: once it is spent the pair is no longer defended for that
    # conversation even while its turn still runs, so a waiting conversation takes the slot ahead of
    # the owner's next turn. The "afterwards" is the one residency figure that asks who is waiting
    # (#714): this server's own owner keeps a finished claim for `conv_residency_owner_grace_s` against
    # an arrival from another account, which is #570's donor clause on the recomputation side.
    # Per-server rather than global because the economics are per-machine and measured so (#438):
    # one box in this fleet retained no prefix at all, so a hold there defends nothing and only
    # added waiting; another retains a prefix and loses it under contention, where the same hold is
    # worth ~16.6 s a turn. Default False: nothing about this build changes a running deployment.
    residency_enabled: bool = False
    # Stream-and-reassemble lever (#434, rulings 23210 / 23215): where on, a caller that asked for a
    # *non-streamed* completion is sent upstream as `stream: true` and the router reassembles the answer
    # into one JSON body, so the caller's wait stops depending on whether this engine starts its response
    # before its answer exists (#432 measured the same 18 s of engine work as 0.9 ms or 18.2 s of silence).
    # Three-valued rather than a plain bool because the ruling's default is not one number:
    # `None` means "the engine family's statement decides" — on for families a probe has measured, off for
    # families nobody has — and True/False are the operator's override **in either direction**. The family
    # statement is `EngineAdapter.stream_to_upstream_default` beside the probe that earned it;
    # `proxy/stream_upstream.py` is the one place the two are read together.
    stream_to_upstream: bool | None = None
    # Nested-router override (#139): discovery refuses a server whose engine endpoint
    # fingerprints as another buncha.ai (nested queues/timeouts, doubled health checks,
    # `server/model` ids inside model ids). False = refused (models tombstoned, server held
    # degraded); True = an explicit operator opt-in to route through the nesting anyway.
    allow_nested_router: bool = False
    share_scope: ShareScope = ShareScope.owner
    # #693: WHEN that scope is in force, as a weekly schedule of UTC windows ("shared 09:00-17:00 Mon-Fri").
    # `[]` — the default, and what every server that has never had a window holds — means **no schedule**:
    # shared whenever `share_scope` allows, exactly as it was before this column. The owner states the
    # windows in their own clock and the router stores UTC (ruling 24662 ¶1); the shape, the read rules, and
    # why an empty blob cannot mean "never" are `share_windows`'s, not this row's. Kept as JSON beside
    # `model_selection_json` rather than as child rows for the same reason: it is one small document the
    # owner replaces whole, it round-trips through the config document whole (#693 ¶4), and no query needs
    # to ask the database about a single window.
    share_windows_json: str = Field(default="[]", sa_column=Column(Text))
    # Per-server model availability control (#99): which models on this server are advertised
    # and routable — blocklist (all except selected — default), allowlist (only selected),
    # disabled (none). The selection holds the *bare* engine ids as advertised by this server;
    # it lives here rather than on ServerModel rows so re-discovery cannot re-enable a blocked
    # model and can pre-select models the engine has not advertised (yet).
    model_access_mode: ModelAccessMode = ModelAccessMode.blocklist
    model_selection_json: str = Field(default="[]", sa_column=Column(Text))
    created_at: datetime = Field(default_factory=utcnow)
    last_seen_at: datetime | None = None
    # #978: the owner's "I have seen the administrator's changes to this machine" stamp. Set by
    # `POST /servers/{id}/edits/dismiss`, and read as a cutoff: a card shows the newest recorded edit
    # only when that edit is later than this. A stamp deletes nothing — `serveredit` rows are audit and
    # stay readable on the trail page, over REST, and after a tombstone (#168) — and a *new* foreign
    # edit is later than the stamp, so the alert returns by itself. A dismiss is not a mute.
    #
    # One column rather than a seen-row per viewer because there is exactly one viewer: the card's line
    # is built from `s.owner_id == user.id` (`admin/web.py::_render_servers`), so a grantee never sees
    # it and an administrator's own card carries nothing. Same shape as `User.sessions_invalidated_at`,
    # which is the same "everything before this instant is stale" fact.
    edits_acknowledged_at: datetime | None = None
    # Soft-delete tombstone (§16.8): keep the row + ServerMetrics so request/metric
    # history stays attributed. Secrets (tunnel token, upstream key) and the engine URL
    # are wiped on tombstone; the friendly name is kept.
    deleted_at: datetime | None = Field(default=None, index=True)


class Peer(SQLModel, table=True):
    """Another router this one federates models with (#1177 stage 1).

    A peer is a relationship, not a machine. This row is the only place both halves of it live: the
    **handle** that namespaces every federated model id (``<handle>/<model>``), the identity the other
    side proved, and — from the handshake commit onward — the pseudo-server its catalog is ingested
    into. The tenant account its traffic arrives under joins at the first federation-key mint
    (#1199), not at the handshake: the ruling of 2026-12-29 puts the mint on demand, out of band.

    The handle is owned *here*, and mirrored into the pseudo-server's ``Server.name``. That mirroring
    is why a peer's pseudo-server name is never editable: two spellings of one namespace root would
    resolve differently on the wire, and #129 §2.1's recommended storage is one owner per name rather
    than two rows hoping to agree. The database enforces the collision with the fleet: creating the
    pseudo-server puts the handle into ``server``'s active-name index, so a live server that already
    answers to that name refuses the peer the same way it refuses a duplicate registration.

    Identity is **stored, not asserted**. #129 §2.1 refuses a bare UUID claim — anyone can say they are
    instance ``X`` — so what lands here is the public key a signed challenge was verified against, and
    the instance id that signature covered. "One physical box is one peer" is then a database rule: the
    partial unique index below refuses a second live row on the same verified instance, however many
    handles someone points at it.

    Stage 1 writes rows in ``invited`` state only: the peering code exists so the other side has
    something to dial in with, and nothing here is trusted until its handshake lands.
    """

    __tablename__ = "peer"
    __table_args__ = (
        # The same active-scoped pair #1015 rules for account names (#677): the folded index refuses a
        # second live case variant under a concurrent create, and the byte-exact one backstops it. A
        # tombstoned handle is released, exactly as a deleted server releases its name.
        Index(
            "ix_peer_handle_active", "handle", unique=True,
            sqlite_where=text("deleted_at IS NULL"),
        ),
        Index(
            "ix_peer_handle_fold_active", func.lower(column("handle")), unique=True,
            sqlite_where=text("deleted_at IS NULL"),
        ),
        # One verified remote instance per live peer (#129 §2.1). Unverified rows carry NULL, which a
        # unique index treats as distinct, so N invites can be open at once while no two of them may
        # finish as the same box.
        Index(
            "ix_peer_instance_active", "remote_instance_id", unique=True,
            sqlite_where=text("deleted_at IS NULL AND remote_instance_id IS NOT NULL"),
        ),
    )
    id: int | None = Field(default=None, primary_key=True)
    # The account that owns this peering. Every peer has an owner because the handle it reserves is a
    # claim on the shared prefix namespace, and #141's owner-or-admin rule is what decides who may
    # change it; the remote side gets its own synthetic tenant account at the first federation-key
    # mint (#1199, #129 §3), which is a *different* account and deliberately not this one.
    owner_id: int = Field(foreign_key="user.id", index=True)
    # The synthetic tenant account the peer's traffic arrives under (#1199): `peer_<handle>`, owning
    # no servers, created at the **first federation-key mint** rather than at the handshake — the
    # ruling of 2026-12-29 (#1199 comment 39489) puts the mint on demand and out of band, so a peer
    # that has handshook but never been given a key has no tenant row yet. NULL therefore means
    # "no credential minted", which is every peer's state until an operator runs
    # `POST /admin/api/v1/peers/{id}/federation-key`. The federation key itself is an ordinary
    # `clientkey` row under this account, and the tenant reaches the peer's models through
    # `share_scope=specific` grants on the pseudo-server — the ownership keying #129 §3 names and
    # `proxy/eligibility.py` already reads, so no routing code changes.
    tenant_user_id: int | None = Field(default=None, foreign_key="user.id", index=True)
    handle: str
    # Free-text label (#207's precedent): decoration beside the handle, never an addressing key.
    display_name: str | None = None
    # The peer's own public base URL, validated at save by the same SSRF guard a direct-mode server
    # passes (#284) and restricted to `https` (#1177: direct HTTPS only, no NAT traversal — #1178).
    base_url: str
    state: PeerState = PeerState.invited
    # SHA-256 of the peering code, shown once at create and never re-readable (#325's precedent: a
    # credential that is hashed cannot leak through a page or an export). Rotating replaces the hash.
    peering_code_hash: str | None = Field(default=None, unique=True, index=True, repr=False)
    peering_code_expires_at: datetime | None = None
    # The code *their* router minted for us, in #247's envelope rather than hashed. Hashing is right for
    # a credential this router only checks — ours — and wrong for one it has to put on the wire, which is
    # the same reason a server's engine key is encrypted and not digested. It joins the rotation census
    # beside the identity key for that reason (#325's rule that the census covers every secret held).
    remote_code_enc: str | None = Field(default=None, repr=False)
    # The three columns the handshake fills. Empty means "not verified": no catalog, no pseudo-server,
    # and no traffic, so a half-finished peering cannot route.
    remote_instance_id: str | None = None
    # The peer's ed25519 public key, base64. Public by nature, so it is stored in the clear: showing
    # an operator which key their signature verified against must not need a decryption.
    remote_public_key: str | None = None
    verified_at: datetime | None = None
    # The freshness anchor this router issued to that peer, and when (#1177 stage 1, part 2). Stored
    # rather than kept in process memory because a peer's answer may reach any worker (#1176): a nonce
    # held in one worker's dict is a refusal for a peer whose router was answered by another. Cleared
    # when the answer verifies, so a nonce is spent and a re-handshake needs a fresh challenge.
    challenge_nonce: str | None = Field(default=None, repr=False)
    challenge_issued_at: datetime | None = None
    # Why the last handshake failed, in the words the refusal used. An operator staring at a peer that
    # has stayed `invited` needs the reason, and their router will not say it on our screen.
    last_error: str | None = None
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime | None = None
    # Tombstone (§16.8's rule): the row stays so a request log can still attribute federated traffic to
    # the peer it came from, and the handle becomes reusable.
    deleted_at: datetime | None = Field(default=None, index=True)


class ServerUser(SQLModel, table=True):
    """share_scope == specific: which users may use a server."""
    server_id: int = Field(foreign_key="server.id", primary_key=True)
    user_id: int = Field(foreign_key="user.id", primary_key=True)


class UserBlacklist(SQLModel, table=True):
    """#691: a user's routing opt-out — one row per exclusion, of one server or of one owner.

    The ruling (ticket #691, comment 23293) shaped the ask in two halves, and this table holds
    both: `server_id` set excludes that one machine "independent of who owns it"; `owner_id` set
    excludes an account's whole fleet, **present and future servers alike** — the row names the
    owner, not a list of machines, so a server alice mints next month is covered by the blacklist
    on alice without anyone remembering to extend it. Exactly one of the two columns is set on a
    row; the partial unique indexes are the race-proof backstop behind the handler's checks
    (#142's pattern), and the handler is what answers `409` instead of letting an `IntegrityError`
    surface.

    Evaluated in `proxy/eligibility.py::authorized_servers` inside the share-scope envelope —
    private key first, then blacklist, so the two compose rather than compete (docs/routing.md
    §4). Nothing else reads this table: it is an eligibility filter, not a sharing grant, and it
    never widens who may serve — only narrows who this one caller will send traffic to.
    """
    __table_args__ = (
        Index(
            "uq_userblacklist_server", "user_id", "server_id", unique=True,
            sqlite_where=text("server_id IS NOT NULL"),
        ),
        Index(
            "uq_userblacklist_owner", "user_id", "owner_id", unique=True,
            sqlite_where=text("owner_id IS NOT NULL"),
        ),
    )
    id: int | None = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="user.id")
    server_id: int | None = Field(default=None, foreign_key="server.id")
    owner_id: int | None = Field(default=None, foreign_key="user.id")


class ServerModel(SQLModel, table=True):
    __table_args__ = (Index("ix_servermodel_server_model", "server_id", "model_id"),)
    id: int | None = Field(default=None, primary_key=True)
    server_id: int = Field(foreign_key="server.id", index=True)
    model_id: str
    meta_json: str = Field(default="{}", sa_column=Column(Text))
    context_length: int | None = None
    # #1071: an operator-declared context window, for engines whose listing publishes none (DeepSeek's
    # API is the measured case). Precedence declared > engine-read > absent, like capability tags (#64);
    # absent stays unknown, never zero, and discovery never writes this column.
    declared_context_length: int | None = None
    # Normalized capability flags read from the engine's native endpoint (#85): a JSON object of
    # {flag: bool} where a present key means the engine reported it and an absent key means
    # "unknown". Engines that expose nothing keep this "{}".
    capabilities_json: str = Field(default="{}", sa_column=Column(Text))
    # The capability overlay (#64): what no engine endpoint can report. Two scopes — the operator's
    # declared tags (`"declared"`, authoritative) and per-door observations (`"protocols"`, keyed by
    # the #192 protocol names). Precedence declared > door > the floor above > absent, and an absent
    # key stays "unknown" rather than "unsupported". Discovery writes only the `"protocols"` scope,
    # and only on an engine-fingerprint cycle (#64); a declared tag survives every health cycle and
    # every probe (the params/cost-column precedent). See `capabilities.py`.
    capability_overlay_json: str = Field(default="{}", sa_column=Column(Text))
    status: ModelStatus = ModelStatus.ready
    # Which side made this row (#523): `advertised` when the engine listed the id on GET /v1/models,
    # `inferred` when it refused that route and a detected engine family named it elsewhere. Discovery
    # writes it on every cycle, so a row follows what the engine most recently said; nothing else has a
    # writer, and no admin surface can set it — an operator corrects a wrong inference by fixing the
    # engine's model list, not by editing the row.
    source: ServerModelSource = ServerModelSource.advertised
    cost_in_per_mtok: float | None = None
    # Price for CACHED prompt tokens (#162), USD/Mtok. cost_in_per_mtok stays the base input
    # price billed against the whole prompt; cached prompt tokens are billed at this lower
    # price instead, so the derived uncached premium is cost_in_per_mtok -
    # cost_cached_in_per_mtok (the OpenAI/vLLM cache-discount shape; Anthropic-style engines
    # report cache reads separately). None means "no cached price known". Like the other cost
    # columns, discovery never rewrites it and it only feeds cost metadata — the tie-breaker
    # score keeps using the base in/out prices, since a cached price is a discount, not a summand.
    cost_cached_in_per_mtok: float | None = None
    cost_out_per_mtok: float | None = None
    # Admin-set generation defaults for this model on this server (#150): a JSON object of
    # top-level request fields the proxy injects into chat completions / completions /
    # responses bodies — but only where the request left the field unset; request values
    # always win. Like the cost columns, discovery never rewrites it, so a stored default
    # survives health-check refreshes.
    params_json: str = Field(default="{}", sa_column=Column(Text))
    # Which thinking levels this model's chat template accepts, with provenance inside the blob (#502):
    # `{"levels": [...], "default": "...", "rejected": [...], "source": "engine-read" | "declared"}`.
    # A list, which is why it is not a capability flag — `capabilities.py` is boolean end to end. Levels
    # are per model on purpose: a Strata box swaps its resident model and rewrites its effort table with
    # the family. Discovery writes `engine-read` on a cycle that learned something and never overwrites a
    # `declared` blob, so an operator's word survives every health cycle (the params/cost precedent); an
    # empty blob means *unknown*, never *none*. See `reasoning.py`.
    reasoning_levels_json: str = Field(default="{}", sa_column=Column(Text))
    # Soft-delete tombstone (#88): a model that vanished from a re-online server is kept (for
    # analytics and its stored context/cost/capabilities) but stops being routed or presented.
    # Set when it disappears; cleared when the engine advertises it again ("may be available later").
    deleted_at: datetime | None = None
    updated_at: datetime = Field(default_factory=utcnow)

    def effective_context_length(self) -> int | None:
        """The context window routing and clients should use: declared > engine-read > absent (#1071)."""
        if self.declared_context_length is not None:
            return self.declared_context_length
        return self.context_length


class RouteVerdict(SQLModel, table=True):
    """The capability matrix's route dimension (#197): one row per (server, routed surface).

    One row instead of one JSON document on the server row (#332, answering #308's storage question).
    Three reasons the table is the right shape, none of them speed — the parse and the indexed read
    measured within 8 µs of each other on this fleet:

    * **A per-route fact needs a per-route row.** #329 gives each verdict its own `source`
      (`origin-answer`, `known-by-version`, and `native-read` as the third name in that vocabulary), and
      #330 decided authority from that source: the origin's word and the shipped table may take a host out
      of candidacy, a native inference may not. A document holds one source for nine routes, so the shape
      could not carry the fact that ticket needed.
    * **A document has a ceiling and the ceiling fails quietly.** Over the old bound the serializer raised,
      discovery logged `discovery_route_matrix_rejected` and wrote nothing, so widening the vocabulary cost
      a machine its whole matrix — and after #330 that is a machine losing its load skips and its candidate
      exclusions. Rows have no ceiling; `MAX_SIGNALS_PER_ROUTE` still bounds evidence per route.
    * **A fleet-wide question needs a joinable table.** "Which of my machines lack `/v1/responses`?" (#327,
      #330) is unanswerable against a blob.

    The document is still the module's shape and the API's payload: `proxy.route_matrix` expands a
    verdict set into rows and reassembles it for readers, so `stored_matrix`, `matrix_view`,
    `matrix_evidence`, `matrix_probed_at`, `matrix_authenticated` and `route_proven_absent` keep their
    signatures and `route_matrix.py` stays the only writer (#239's rule, unchanged). Two facts that used
    to be per-document are per-row now and are reassembled on read: `authenticated` as "any row says
    False → False" (the card's provenance — since #319 dispatch no longer gates on it) and `probed_at`
    as the latest stamp.

    `route` is one of `proxy.route_matrix.ROUTE_NAMES` — the registry is closed, and
    `tests/test_docs_currency.py` guards it — and `verdict` one of `MATRIX_VERDICTS`. Both are plain text
    rather than enums because the vocabulary is #329's and #330's to widen, and a stored value that no
    build knows yet must read as *unknown* rather than fail to load (#66's rule for absent facts).

    The foreign key carries no `ON DELETE` clause, §9's convention for every child of a server: production
    tombstones rather than deletes, and `admin/cascade.py` clears these rows on the tombstone. A hard
    delete of a server row is therefore refused until its verdicts go, which is the point of the rule —
    nothing disappears quietly.
    """
    __tablename__ = "route_verdict"
    # Dispatch's read is "the verdict for this route across these candidate servers" (#332 scope 4), which
    # is this order: route first, so the equality predicate narrows before the `IN`.
    __table_args__ = (Index("ix_route_verdict_route_server", "route", "server_id"),)
    server_id: int = Field(foreign_key="server.id", primary_key=True)
    route: str = Field(primary_key=True)
    verdict: str = Field(sa_column=Column(Text, nullable=False))
    # The signal names that reached this verdict, as a sorted JSON list capped at MAX_SIGNALS_PER_ROUTE:
    # the card's tooltip has to answer "how do you know?" per route (#197 comment 8060's item 4).
    signals_json: str = Field(
        default="[]", sa_column=Column(Text, nullable=False, server_default="[]")
    )
    # When the battery last answered *this route*. Written per row because a row is what a probe answers,
    # and #329 lets one route's verdict come from a shipped table while another comes from the origin —
    # they are decided at different moments. Read as the latest stamp across the server's rows. Values must
    # be aware UTC: SQLModel's `UTCDateTime` refuses a naive datetime rather than guessing which zone it
    # meant, so a shipped-table stamp has to carry `UTC` the same way `utcnow()` does.
    probed_at: datetime | None = None
    # Whether this verdict was probed with the server's stored engine key. Since #319 it is provenance for
    # whoever reads the map — an unkeyed battery says which battery asked, and an engine reached with no
    # credential is the engine the router routes to — not a gate on eligibility's read (#327).
    authenticated: bool = True
    # Who said this (#329): `origin-answer` for a probe reply, which is the only source today.
    source: str = Field(
        default="origin-answer", sa_column=Column(Text, nullable=False, server_default="origin-answer")
    )
    # What one of this route's own callers observed about this surface (#913), as one sentence for the
    # card. Not a verdict and not evidence for one: the only writer is a caller's request that the engine
    # refused in its own words, and `verdict`/`source` keep whatever the battery or the shipped table
    # settled. A row whose only content is a note says `unmeasured`/`native-read`, which is #317's tier
    # rule in stored form — `native-read` sits outside `ROUTING_TRUSTED_SOURCES`, so this column can
    # explain a failure to an operator and cannot take a host out of candidacy. Empty for every row
    # written before #913 and for every route with nothing to report.
    note: str = Field(default="", sa_column=Column(Text, nullable=False, server_default=""))


class ServerEdit(SQLModel, table=True):
    """A change to a server its owner did not make: an administrator's accepted edit, or a write
    the router itself authored (#243, answer D; #255).

    Owners must be able to see that somebody else changed their machine, and when. One row per
    accepted foreign edit — an owner editing their own server writes nothing, because there is
    nobody to tell. The exception is inference (#255): the router turning `single_model_mode` on
    from engine evidence is nobody's edit, but an owner who finds their admission shape changed
    must still read *why*, so inference writes its own row kind with the router named as the
    actor. `changes_json` is a list of plain sentences ("max concurrent 8 to 3"), written
    for the owner rather than for a parser: the record exists to explain an unexpected change.

    `actor_name` is the username **at the time of the edit**, copied rather than joined: an account
    renamed or deleted afterwards must not rewrite history. Nothing here is a secret — no engine URL
    key, no tunnel token, and an engine URL is written as host and path with any `user:password@`
    dropped, because a row written before the guard refused credentials in a URL would otherwise
    publish that password on the edit page and the notification bus (#275) — and the row is never
    pruned, since these rows are rare and small and the whole point is that they outlive the moment
    they were written.
    """

    __tablename__ = "serveredit"
    __table_args__ = (Index("ix_serveredit_server_at", "server_id", "at"),)
    id: int | None = Field(default=None, primary_key=True)
    server_id: int = Field(foreign_key="server.id", index=True)
    # Nullable since #255: a router-authored inference row has no human behind it, and pointing
    # `actor_id` at somebody would attribute the change to a person who did not make it. The row
    # still names its actor plainly — `actor_name` is "the router" for an inference row, and
    # `source` says which kind of row this is.
    actor_id: int | None = Field(default=None, foreign_key="user.id", index=True)
    actor_name: str
    # Not-null with a default, like `serveredit.changes_json`'s intent: a history row that carries no
    # description would be unreadable to the owner it is meant for.
    changes_json: str = Field(default="[]", sa_column=Column(Text, nullable=False))
    # Which surface the write arrived on (#285). Nullable, and NULL means *not recorded*: a row
    # written before this column existed cannot be reconstructed, and inferring one would put words
    # in the ledger that nobody wrote (#66's discipline). Every write from here on supplies it.
    #
    # This is the *surface*, not the verb — `action` already says what happened ("deleted the server
    # (tombstone, #168)"), and the same verb is reachable from several surfaces (revoking the agent
    # credential, deleting a server and forcing a re-probe all exist on both the REST API and the
    # panel). Storing the surface keeps both halves readable; a single field that mixed them would
    # have to drop one.
    source: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    at: datetime = Field(default_factory=utcnow)


# The ledger's vocabulary for `serveredit.source` (#285), plain strings like `AUTH_SOURCE_*` above so
# a new surface can be added without re-typing existing rows. Only the surfaces that actually write a
# trail row are listed here, which is why `cascade` arrived with its writer rather than ahead of it
# (#299). It is the account cascade, and only one of the cascade's two halves writes: #292 removed the
# disable's fleet-wide `enabled = False` write, so a suspension changes no server row and therefore has
# nothing honest to record there — its record is the `accountedit` row and the `account_disabled` event
# (#292). A *deletion* does change every server of the account, tombstoning it, and that used to leave
# the server's own trail silent about the biggest thing that ever happened to it while an administrator
# deleted a single server recorded exactly this tombstone as `rest` or `web`.
#
# `config_restore` is a fourth value rather than a note inside `config_import`'s rows because the two
# say different things about the same document (#286): an ordinary import obeys #243's reduce-only rule
# and skips what it may not write, while a restore declares that it is putting a broken configuration
# back and therefore *does* write across the owner boundary. An owner reading "by a config import"
# beside a raised concurrency cap would conclude the router let an import raise a foreign server, which
# is not the rule and not what happened.
EDIT_SOURCE_REST = "rest"                      # the /admin/api/v1 REST route
EDIT_SOURCE_WEB = "web"                        # the SSR admin panel's form posts
EDIT_SOURCE_CONFIG_IMPORT = "config_import"    # a config document imported through config_io
EDIT_SOURCE_CONFIG_RESTORE = "config_restore"  # a config document imported with ?restore=true (#286)
# Not a surface at all — a *kind* (#255). Inference arrives through no form, route or document:
# discovery's fingerprint cycle wrote the value. It rides this vocabulary rather than a NULL
# `source` because NULL already means "written before anyone recorded which surface" (#285), and
# an inference row is not that. The actor is named "the router", and no human backs the row.
EDIT_SOURCE_INFERENCE = "engine_inference"
# Not a human surface either (#299): the account cascade's tombstone leg. A server that stops because
# its owner's account was erased did not receive an edit through an API, a form or a document, and a
# row naming the acting administrator with `rest` would say the person edited this machine one at a
# time. `announce` is off for these rows — one account-wide notice exists already (#294's
# `account_deleted`), and five servers must not post five alerts for the one act that caused them.
EDIT_SOURCE_CASCADE = "cascade"
# The actor name an inference row carries (#255). It is a sentence fragment, not a username — no
# account can be named this, and a row that read like a person wrote it is the failure the
# nullable `actor_id` exists to prevent.
INFERENCE_ACTOR_NAME = "the router"
EDIT_SOURCES = (
    EDIT_SOURCE_REST,
    EDIT_SOURCE_WEB,
    EDIT_SOURCE_CONFIG_IMPORT,
    EDIT_SOURCE_CONFIG_RESTORE,
    EDIT_SOURCE_INFERENCE,
    EDIT_SOURCE_CASCADE,
)

# How each surface is said to a person reading the trail (#285). Kept beside the constants so the
# notification, the server card and the trail page cannot invent three wordings for one row. An
# unknown or missing value is said as its own name rather than guessed at.
EDIT_SOURCE_LABELS = {
    EDIT_SOURCE_REST: "over the API",
    EDIT_SOURCE_WEB: "from the admin panel",
    EDIT_SOURCE_CONFIG_IMPORT: "by a config import",
    EDIT_SOURCE_CONFIG_RESTORE: "restored from a config document",
    # #255: not a surface, and the wording says so — a reader who sees "from the admin panel"
    # beside a router-authored row goes looking for the person who pressed the button.
    EDIT_SOURCE_INFERENCE: "by engine inference",
    # #299: the account cascade, said as the act rather than a surface — a reader of a tombstoned
    # server's trail should see "by an account deletion" and understand why one row exists per server.
    EDIT_SOURCE_CASCADE: "by an account deletion",
}


def edit_source_label(source: str | None) -> str:
    """The wording for one trail row's surface (#285), never a guess when the row does not say."""
    if not source:
        return "source not recorded"
    return EDIT_SOURCE_LABELS.get(source, source)


# The ledger's own vocabulary for `RequestLog.auth_source` (#208). Plain strings, the same way
# `pin_state`, `model_status` and `error_class` store theirs: the column records which credential a
# request arrived with, and a value must be addable later without re-typing every row.
AUTH_SOURCE_KEY = "key"                # authenticated with a client key
AUTH_SOURCE_ANONYMOUS = "anonymous"    # no credential, admitted under allow_anonymous_access


# The ledger's vocabulary for `RequestLog.error_class` when the reason a request ended is the
# **caller**, not any machine: #169 wrote it for a waiter cancelled in the queue, #322 for an
# attempt abandoned mid-answer. Spelled once here so the queue's refusal, the dispatch abort and
# the analytics views that must not read it as an engine fault cannot drift apart — the same
# discipline that puts `GAP_ERROR_CLASSES` in `proxy/route_gaps.py` (#234).
CLIENT_CANCELLED = "client_cancelled"
# Rows that say "the caller hung up" rather than "this server is failing", so they are out of the
# fault predicate (`monitor/analytics._faults`) for the same reason route gaps are: an operator's
# error column answers "is this machine failing?", and a client closing its socket says nothing
# about a machine. They stay in `_failed` (#125), because the error-class listing, the refusal
# counts and the Requests page must still see that a caller left.
CALLER_GONE_CLASSES = frozenset({CLIENT_CANCELLED})


# The ledger's vocabulary for a row the router wrote about **its own** attempt (#334): an idle-time
# pre-warm asks an engine to load a model for a request that has not arrived, with no client and no
# key behind it. `prewarm_load` is what makes that row readable as what it is — a load the router
# paid for out of its own budget, timed like any other attempt — instead of a served request that
# happened to have no identity.
#
# These rows are out of `_failed` and `_faults` (`monitor/analytics`), and out of every aggregate that
# counts requests, for a reason distinct from the two exclusions above: a caller-gone row really was a
# request that failed, and a gap row really was an attempt that was refused — a pre-warm row is neither.
# It is not a request anyone made, so folding it into "requests per minute" or a server's error column
# would report traffic that no client caused and blame an engine for a load it was asked to do. The row
# still stays in the listing (`recent_requests`), which is the whole point of writing it: a report must
# be able to tell a pre-warm apart from a served cold load on the same machine.
PREWARM_LOAD = "prewarm_load"
ROUTER_OWNED_CLASSES = frozenset({PREWARM_LOAD})


# The ledger's vocabulary for a row that says **the router's patience ran out** (#432). An engine
# answering a non-streaming request in one piece sends nothing at all — not even its status line —
# until the whole completion exists, so a `tunnel_head_timeout_s` expiry on such an engine is the
# window doing its job on a machine that is working, not a machine being ill. #432's ruling is that
# the attempt is still recorded, with its own class so the errors-by-class view keeps its bucket, but
# it is charged neither to the server's error rate nor to the fault columns, for the same reason
# #234's gaps and #322's abandonments are not: an operator's error column answers "is this machine
# failing?", and an engine that is thinking answers nothing about a machine.
#
# A wedge is not invisible because of this: the health probe, `warm_probe_failed` and the keepalive
# all watch the machine itself and are charged as faults. What this class takes out of the fleet's
# error column is the wait, which the machine never caused. It sits beside #234's lesson — ruling a
# row "not the machine's fault" in routing and leaving it in the ledger's fault aggregates is what
# #234 was filed about, so the exclusion ships with the class. One path is still outside this set on
# purpose: a direct-mode read timeout is the same wait measured on a server the router dials itself,
# and which fact that is has no ruling yet (#613).
UPSTREAM_TIMEOUT = "upstream_timeout"
ENGINE_PATIENCE_CLASSES = frozenset({UPSTREAM_TIMEOUT})


# The ledger's vocabulary for a row where **the router answered in an engine's place** (#617): §9's
# heuristic token-count estimate, written when every candidate said it has no count route. It is the
# one row the router writes with `status < 400`, no class and no engine behind it, which made it count
# as *served* under #614's definition — so the digest's `totals.served`, `warm_ready_rate` and
# `pin_hit_rate` denominators held a router-side answer, and the fleet half of a report disagreed with
# its own per-machine half by exactly the estimate count. Giving it a class is the repo's existing
# answer for a row that is neither a success nor a fault (#334's `prewarm_load`, #231's
# `unsupported_error_body`), and it keeps #614's one spelling of *served* intact: `error_class IS NULL`
# now means an engine answered, for every row in the ledger.
#
# Unlike #334's class it is **not** excluded from the traffic aggregates: a client really did make this
# request, really was answered, and really waited, so excluding it would report a request that did not
# happen. What it is out of is the fault columns, for #234's reason — an operator's error column answers
# "is this machine failing?", and a router-side estimate answers nothing about a machine. It stays in
# `_failed`, so the errors-by-class listing and the Requests page show the row and name it as what it is.
ROUTER_ESTIMATE = "router_estimate"
ROUTER_ANSWER_CLASSES = frozenset({ROUTER_ESTIMATE})


# The class §6's depth bounds answer with. Spelled once because two rules share it: the fleet's line at
# `queue_global_depth` and #342's per-credential share at `queue_per_key_depth` both refuse `503` under
# this code, and #393 comment 13464 ruled that a third refusal class would make the ledger's refusal
# histogram lie about what happened. What distinguishes them is `RequestLog.queue_bound` (#642), not
# this string. It is named apart from `proxy/admission.QUEUE_FULL`, which is the *reason* a host was
# excluded on the way to a refusal: same word, two questions, the same discipline that keeps
# `CLIENT_CANCELLED` (the class) and `admission.CANCELLED` (the reason) from sharing a name (#322/#341).
QUEUE_FULL_CLASS = "queue_full"

# Which of those two bounds refused the caller (#642), written on the refusal's own row. The ruling is
# that a hint is only honest on the fleet's line: `fleet` means the line ahead of this caller drains at a
# measurable rate, so #362's `Retry-After` rides the refusal. `per_key` means this credential already
# holds its own share of the line, and no drain frees a share — waiting cannot help a caller refused by
# its own bound, so that refusal carries no hint at all rather than the fleet's number pointed at the
# wrong clock. The row says which spoke because a fleet refusing 90 % on one hammering key reads, in the
# class alone, identical to a fleet at its depth: the first is one credential's exception to lift
# (`ClientKey.waiting_bound`), the second is capacity to add. NULL means this row is not a depth refusal,
# or a router that did not record which bound spoke (#66: absent is not "neither", and the digest says
# so rather than folding the two).
QUEUE_BOUND_FLEET = "fleet"
QUEUE_BOUND_PER_KEY = "per_key"
QUEUE_BOUNDS = frozenset({QUEUE_BOUND_FLEET, QUEUE_BOUND_PER_KEY})


class RequestLog(SQLModel, table=True):
    """One row per admitted or refused attempt: metadata about a request, never its text (#704).

    Every column here is an id, a count, a duration, a status, an enum, or a short router-authored
    code — the ledger says *what happened* to a request, not *what was said*. The rule is wider than
    this table and stated once in `docs/security.md` §5: no table (not `requestlog`, not the
    Responses sticky `response_state`, not the deletion vault) and no structured log line, at any
    level, records prompt or completion text. `tests/test_no_message_content_logging.py` keeps that
    true with a canary on every content path, because a content column anywhere would need a
    retention rule, an access rule, and an erasure path none of these tables has ever needed.
    """
    __table_args__ = (
        Index("ix_requestlog_ts", "ts"),
        Index("ix_requestlog_key_ts", "key_id", "ts"),
        Index("ix_requestlog_server_ts", "server_id", "ts"),
    )
    id: int | None = Field(default=None, primary_key=True)
    ts: datetime = Field(default_factory=utcnow)
    key_id: int | None = Field(default=None, foreign_key="clientkey.id")
    user_id: int | None = Field(default=None, foreign_key="user.id")
    # How the request authenticated (#208): `key` or `anonymous` (see the constants above). NULL is
    # a third answer, "not recorded" — every row written before this column existed — so an old row
    # is never counted as keyless traffic. Without this column a keyless request is indistinguishable
    # from an unattributed one, and a server owner cannot tell "who ran this on my machine" apart from
    # "nobody had a key" (#66's absent-is-not-a-value discipline, applied to an identity).
    auth_source: str | None = None
    server_id: int | None = Field(default=None, foreign_key="server.id")
    # Which machine a *route-level* refusal was about (#752, ruled 2026-12-13). Set only on the
    # Responses-API state door's refusals (`GET`/`DELETE /v1/responses/{id}`, `POST …/cancel`), where
    # the chain names the machine and the failure is that the router could not reach it: the row is
    # then `server_id = NULL` **and** `relay_server_id = <that machine>`.
    #
    # This column exists so a machine can report a fact that is not an attempt. #133 keeps per-server
    # error rates to "rows this machine answered", and #670's refusal rows are not answers — so the
    # rate stays correct and the failure was invisible per-machine, named only by #650's
    # `relay_transport_failure` log line. The probes can pass while this path fails (a reachable wrong
    # port, an engine whose response store is gone, a tunnel agent with a dead upstream), and the
    # ruling's premise is that an operator should see that window on the machine's own row. It is
    # never read by `analytics._failed` or `routing_by_server`: adding a machine to this column moves
    # no error rate, which is exactly why option 2's attempt-shaped row was rejected over it.
    relay_server_id: int | None = Field(default=None, foreign_key="server.id")
    model_requested: str
    model_resolved: str | None = None
    virtual_profile: str | None = None
    status: int
    error_class: str | None = None
    # Why the router asked a server that had no such route (#234 Part 2): see `proxy.route_gaps`'s
    # `GAP_REASONS` — `never_tried`, `route_answered` (its last answer on that path was not a gap),
    # `forgotten_version` (a re-fingerprint reported a different engine family or version),
    # `forgotten_refresh` (a forced re-probe found the same engine), `forgotten_reset`, or `known`.
    # Populated only on a
    # gap-shaped `error_class`, so NULL means either "this attempt is not a route gap" or "written by a
    # router that did not record it" — the two are not distinguishable from the row alone, and neither
    # is a value to invent (#66). A candidate whose gap was remembered is skipped before dispatch and
    # logs no row at all (#233), so a gap row is nearly always a discovery and says which kind. `known`
    # is the remainder: the pair was recorded while this attempt was already in flight, so the dispatch
    # the row describes started before the router knew.
    gap_reason: str | None = None
    # Why there were **no candidates** at all (#341): the exclusions admission made while this request
    # was being routed, as bounded `server_id:reason` pairs — see `proxy/admission`. Written only on an
    # out-of-queue refusal row, and only when something was actually excluded, so NULL means "nothing
    # was ruled out" or "a router that did not record this" (#66: never an empty string, never a `0`).
    # It answers a different question than `gap_reason` above, which says why a host *with* candidates
    # was asked for a route it does not mount (#234); a refusal has no server to attribute either the
    # attempt or the gap to, which is exactly why #133 left these rows mute.
    admission_note: str | None = None
    latency_ms: int | None = None
    ttft_ms: int | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    # Cached input tokens (#66): the portion of the prompt served from a prompt/KV cache, when the
    # engine reports it (OpenAI/vLLM usage.prompt_tokens_details.cached_tokens, or Anthropic-style
    # cache_read_input_tokens). None means "not reported", distinct from a genuine 0.
    cached_tokens: int | None = None
    key_priority: KeyPriority | None = None
    request_priority: KeyPriority | None = None
    streamed: bool = False
    # Routing analytics (§11): the client address, the time spent waiting for a slot, and
    # how the request related to connection pinning / model warmth. These are the raw
    # material for pinning-effectiveness and warm-model reports.
    client_ip: str | None = None
    queue_wait_ms: int | None = None
    # Warm-handoff load window (#211), definition as decided on that ticket:
    # Milliseconds between slot grant and upstream dispatch on this attempt — the warm-handoff load
    # window (#103). Excludes queue wait and engine latency; the three columns are sequential and
    # additive per attempt. `NULL` means no gate ran on this attempt; `0` means the gate ran and the
    # engine was already resident.
    # The slot is held for the whole window, so this is also time the server's concurrency cap was
    # occupied — which is what makes an interruption on a single-model host cost the requests waiting
    # behind it, not only the one that triggered the swap. A failover produces one row per engine
    # attempt, so a request that warmed two servers has two rows carrying two waits, and summing a
    # request's rows is the correct total (#66: NULL stays distinct from a meaningful 0).
    # One row does overlap by construction: `warm_probe_failed` (#103) is the gate's own attempt, and
    # the attempt clock is not restarted for it, so its `latency_ms` spans this same window.
    warm_gate_ms: int | None = None
    # #1102: a router-derived load instrument for machines without the warm gate
    # (`single_model_mode` off). `router_flip` is true when this dispatch followed a different model
    # than the server's previous successful turn, false when it did not, and NULL when the question
    # was not asked (a gated machine, no resolved model, or a non-dispatch row). `router_gate_estimate_ms`
    # is the flip turn's excess TTFT over this pair's in-memory median of non-flip turns — its own
    # column because provenance differs from `warm_gate_ms`, whose meaning stays the gate's measured
    # window (#211, #66). NULL means not computed: not a flip, no clean baseline yet, or no TTFT.
    router_flip: bool | None = None
    router_gate_estimate_ms: int | None = None
    pin_state: str | None = None  # hit | created | renewed | sticky
    # Warmth as read *at the dispatch boundary*, not as the engine's state when the row is written
    # (#211): the gate checks or establishes this verdict, then the request runs. An engine that
    # publishes no native load state (opaque engines — #227 covers the ones that do) answers 2xx to
    # the probe and stays `ready` even while it is still swapping, which B13 measured as `ready` on
    # 100% of dispatched rows while ~5.8 s at p50 of each was still load time. Read together with
    # `warm_gate_ms`, a row saying `ready` with a seconds-long load window is self-explaining.
    model_status: str | None = None  # ready | loading | unloaded
    # Conversation identity (#165 Phase 1, instrument only — never consulted by routing): a stable
    # id for the client conversation this request continues (prefix-block fingerprint, see
    # routing/conversation), its 1-based turn number, how many leading prefix blocks matched prior
    # known history (0 for a brand-new conversation or no match), and the canonicalized chain size
    # in characters — the residency-eligibility signal the #165 scheduling gate reads. NULL means
    # "not computed": instrument off or a non-chat body, never a fabricated 0 (#66 discipline).
    conversation_id: str | None = None
    conv_turn_no: int | None = None
    conv_prefix_blocks: int | None = None
    conv_chain_chars: int | None = None
    # What a caller-supplied `previous_response_id` said about *this* row's identity (#514, from
    # #476's ruling that a supplied parent is evidence, not only a route). The parent is read as a
    # fact about the conversation, never as a claim: it moves no pin, no residency hold and no
    # candidate, and §6.8's hard route is decided by `routing/sticky.py` without consulting this.
    # `confirmed` — the parent's recorded conversation and this row's fingerprint agree. `resolved`
    # — the body gave the fingerprint nothing to read (a Responses turn carries `input`, not
    # `messages`), so the identity on this row came from the parent. `diverged` — the caller named a
    # parent and a chain the router itself recognised said something else; the inferred identity
    # stands and this verdict is the record of the disagreement, which is what keeps #442 readable
    # when identity is claimed rather than inferred. `unseen` — a parent was named that this caller
    # has no usable record of (unknown,
    # expired, or another key's, which #141 makes unusable: an id is not a credential); the inferred
    # identity stands untouched. NULL means no parent was supplied, never "the parent disagreed".
    conv_parent_verdict: str | None = None
    # Residency scheduling shadow decision (#165 Phase 2b), recorded at dispatch and never acted
    # on: whether this request would have interrupted a conversation worth holding on that engine,
    # how long the protection window would have held it, what re-prefill that protection would have
    # saved, and which conversation it protected. All four are NULL unless `conv_shadow_enabled` is
    # on, so the default state is "not evaluated" rather than a fabricated verdict (#66). Mining
    # them (monitor/thrash.py) is what decides Phase 3's per-server enforce/do-not-enforce call.
    # `shadow_residency_server_id` names the machine those three figures were computed from (#532's Q2
    # ruling, 2026-12-20). The shadow is asked of the machine the candidate walk queued against, which on
    # a dispatch SPEC-Q1's fleet award later moves is not `server_id` — so without it a row can report a
    # hold the shadow would have imposed on a box this request never entered. #381's ¶2 ruling gave a
    # shadow measurement a deciding role behind a knob, and that makes the same ambiguity #532 removed
    # from the acting half worth naming here too. Bare id, no foreign key, NULL where the question was
    # never asked (#206, #66).
    shadow_conv_eligible: bool | None = None
    shadow_hold_ms: int | None = None
    shadow_saved_ms: int | None = None
    shadow_interrupt_id: str | None = None
    shadow_residency_server_id: int | None = None
    # Conversation residency enforcement (#439 Phase 3), recorded when a hold was actually possible
    # to make — `conv_residency_enabled` on and this request's server flagged `residency_enabled`.
    # `residency_wait_ms` is what this caller was held for *before* taking a slot, 0 when residency
    # was consulted and the arrival was allowed straight through (a continuation of the resident, or
    # an unprotected conversation). Spent, not proposed: #441 re-asks the planner in slices, so a pair
    # that frees early releases the caller and the row carries the shorter figure.
    # **Its meaning narrowed on 2026-12-20 (#532's ruling):** it is the **first ask's** wait — the one
    # priced against `residency_asked_server_id` — not the caller's whole residency wait. A request the
    # fleet award moved is asked twice and pays twice; the second term is
    # `residency_reask_wait_ms`, priced against `residency_reask_server_id`, and a report that wants what
    # this caller really waited adds the two. Before this ruling the one column held that sum, so rows
    # written before it are the sum and rows after it are the first term, which is exactly why the sum
    # cannot be read against the pair of machine ids and had to split.
    # `residency_declined_by` names the rule that stopped a hold when one was considered and refused,
    # from the first answer: `resident-below-floor`, `over-capacity`, `grace-elapsed`, `window-elapsed`,
    # `cap-spent`, `price` or `price-in-flight`. The last two are one rule (#466's ruling ¶4: every hold
    # class passes the same price test) with two names, because refusing a claim whose owner has finished and
    # is thinking, and refusing one whose owner is mid-message, are two trades: the first bounds its wait by
    # a configured grace, the second by a turn the router may not cut off. Before #466 the gate only ever
    # asked the first, so `price` at 0 could not tell "nothing was worth refusing" from "the expensive half
    # was never asked" — #466's 71.6 s wait for 8.4 s of credit is the second class, and it is invisible in a
    # ledger that has only the first name. `window-elapsed` is the only slice ending since #664 ruled a run ends at
    # `conv_residency_window_s` **and** `conv_residency_min_replies`, both spent; a row written
    # before that ruling may instead read `turns-elapsed` (#480's reply cap, "8 replies or 60 seconds,
    # whichever first") or `pair-contended` (#446's queue), and both names stay readable so old rows keep
    # their meaning. It also carries
    # the one ending a wait cannot show on its own (#473
    # item 2): `hold-cap-reached`, when this caller waited the whole of `conv_residency_hold_cap_s`
    # and was admitted because it had paid it — measured at 22 such holds in 24 h on the live fleet
    # with no reason written on any of them, which left `scripts/queue_guard.py` inferring the ending
    # from the wait figure. And since #572 one more ending of the same kind, `award-elsewhere`: this
    # caller was held by a machine the fleet award then moved it off, so the wait stopped at the instant
    # another box granted it a slot rather than running to the bound its ask named. Without that value a
    # short cross-machine hold and a hold that defended its box look alike except in the two ids below;
    # with it, 4,562 s of one day's 8,909 hold seconds name themselves as waits that bought nothing. And
    # since #632 a third ending of the same kind, `borrower-cap-spent`: this caller had already been kept
    # out of the machine its own account owns for the whole of `conv_residency_borrower_cap_s` against a
    # **different account's** warm claim, and was admitted because it had paid that ruled total (#570's
    # cap). Kept apart from `hold-cap-reached` because the two answer different questions — that one says
    # the router could not price the wait and stopped counting at its ceiling, this one says the wait was
    # priced, bounded, and the bound expired — and a reader judging #570's 20 s needs the capped rows on
    # their own. It is written only where the release is the row's last residency answer — #531's re-ask of
    # the granting box overwrites the column with its own verdict, so a request asked twice still describes
    # the box that answered last. And since #624 a fourth name of a different kind, `claim-expired`: this
    # caller **is** the conversation that had been holding the pair, its run has spent `conv_residency_window_s`
    # **and** `conv_residency_min_replies` exactly as #664 rules a residency ends, and another conversation is
    # standing for the pair, so the continuation pass is not owed to it — its claim is deregistered and it
    # joins the queue like any other arrival (#624's Option A ruling). It is the only value here written to a
    # row that was asked and imposed **no** hold, which is why it reads beside `residency_wait_ms` 0 and a
    # nonzero `queue_wait_ms`: the wait it caused is the queue's, not a residency hold's, and the two stay two
    # windows (#439). Its rate is the count of the event itself — a run that ended and knew it — where
    # `window-elapsed` counts a stranger being told it need not wait; #624 measured a residency box reading
    # 99 replies as 98 silent continuations plus one boundary verdict, which is the population this name
    # makes visible. And since #896 a name that is about neither conversation: `spare-slot`. This machine had
    # an execution slot free for this arrival, so the defended pair was never in its way and no hold was
    # owed — #896's Option B ruling, that a residency claim reserves the slot its conversation is warm on and
    # not the machine's whole capacity, because a normal engine keeps one prefix per slot. Like
    # `claim-expired` it reads beside `residency_wait_ms` 0, and unlike every priced decline above it the
    # planner never asks the floor, the capacity gate or the price question: with a slot to spare there is no
    # trade to weigh. SPEC-H2 is not offended, because the fact is the machine's own capacity for *this*
    # arrival and not a verdict on some other conversation's chain. On a residency box with N slots it is why
    # N conversations are served at once rather than one, and a window on such a box that never shows it means
    # the build being read predates the ruling.
    # Since #465 each reason says which conversation it measured: the reasons
    # that speak for the pair name it (`resident-below-floor`, `cap-spent`), and the ones this caller
    # can read as being about itself are `hold-cap-reached`, `borrower-cap-spent` and `claim-expired`. A
    # build older than #465 wrote the first as
    # `below-floor`, which read as a verdict on the arrival's own size; rows carrying that spelling
    # are pre-#465 history, not a current verdict. All three are NULL when residency enforcement was
    # never asked — a
    # deployment with the
    # switch off, or a non-chat body — so "not evaluated" stays distinguishable from "evaluated and
    # admitted" (#66). `residency_saved_ms` is the re-prefill the hold was buying.
    # `residency_wait_bound` (#446) names **which rule produced this row's wait**: `turn` for one
    # measured turn of the conversation holding the pair, `window` for the rest of its ownership slice,
    # `grace` for the rest of its think-gap, `borrower-cap` for what was left of the ruled total another
    # account's warm claim may keep this caller out of the machine its own account owns (#632), and
    # `hold-cap` when nothing measured bounded it and only
    # `conv_residency_hold_cap_s` did. Non-NULL exactly where a wait was imposed, and since #532's split it
    # describes the **last wait-bearing ask**, so it pairs with whichever of the two wait columns is non-zero:
    # `residency_wait_ms` 0 beside a named bound is a first ask that owed nothing and a re-ask that held the
    # caller. 300 s with `hold-cap` is a pair the router could not price, 300 s
    # with `grace` is a grace configured past the ceiling, and a short wait is a bound doing its job.
    # `residency_pair_waiters` (#446) counts the requests standing for this same machine and model that
    # are neither this caller nor the pair's own owner — the read that turns a cap-length hold from an
    # alarm into a diagnosis, because a hold that ran to the ceiling while 3 waited is a queue being
    # starved by a warm prefix and one that ran there with 0 is a hold the router could not bound. 0 is
    # an answer ("this caller was alone behind the owner, so the full slice applied") and NULL is not
    # (#66: residency never asked). Both columns are echoed from the planner's answer rather than
    # reconstructed here, so the bound and the count on a row describe one evaluation.
    residency_wait_ms: int | None = None
    # The second ask's wait (#532's Q1 ruling, 2026-12-20). A request SPEC-Q1's fleet award (#497) moved is
    # asked twice, once of each machine, and can pay twice: this is the wait the **re-ask** imposed, the one
    # that pairs with `residency_reask_server_id`, exactly as `residency_wait_ms` pairs with
    # `residency_asked_server_id`. NULL is "no second ask happened" — which is every row that was not moved,
    # and every row written before this revision — and 0 is "asked and owed nothing", so the two waits keep
    # #66's discipline independently of each other. The caller's whole residency wait is the sum of the two:
    # every aggregate in this codebase that means "seconds spent holding" adds them.
    residency_reask_wait_ms: int | None = None
    residency_saved_ms: int | None = None
    residency_declined_by: str | None = None
    residency_wait_bound: str | None = None
    residency_pair_waiters: int | None = None
    # Which machine each residency wait was priced against (#532's record half, ruled 2026-12-01, built
    # on #531's path). The acting gate is asked **per candidate**, and SPEC-Q1's fleet award (#497) can
    # hand the slot to a machine other than the one the walk asked — so a row that shows a hold paid has
    # to name the machine that hold was priced against, or seconds spent defending a box the request never
    # used read identical to seconds spent defending the box it served on.
    # `residency_asked_server_id` is the machine the gate was asked about on the candidate walk: the box
    # this request queued against, and the box its wait was priced against before the queue.
    # `residency_reask_server_id` is the machine it was asked about afterwards, after the award moved the
    # request (#531's correction) — which also makes it the ledger's only record that a dispatch was moved
    # by the fleet award at all, a fact this build otherwise only logs (`fleet_award_rehome`).
    # Both are NULL exactly where that question was never asked (#66), like the columns above, and a
    # row whose first id is not `server_id` is the shape #532 asked to be able to count: a hold paid for a
    # machine the request did not serve. Bare ids with no foreign key, as `flip_pinned_server_id` and
    # `chain_rehome_server_id` below are: the row outlives the machine, and an instrument column must not
    # become a link a server removal has to maintain (#206). Each id now has the wait it priced beside it —
    # `residency_wait_ms` against the first, `residency_reask_wait_ms` against the second — which is #532's
    # Q1 ruling of 2026-12-20 reversing #531's summed column: a waste is one subtraction
    # (`residency_wait_ms` where `residency_asked_server_id != server_id`) instead of a reading of the code.
    residency_asked_server_id: int | None = None
    residency_reask_server_id: int | None = None
    # #569: whose warm claim this row's residency answer was about, as two relations — never an account
    # id, for the same reason #471 ships `caller_is_owner` instead of an owner column (#206 keeps the
    # owner of a server from every viewer who is not that owner, and this ledger is read by grantees).
    # A residency hold is owner-blind in the sense #570 ruled (comment 16107): the box's owner waits like
    # anybody else behind a stranger's conversation, and no request is reordered or exempted because of who
    # owns the machine. What the router does know is two bounds on claims — #632's cap on a *different*
    # account's warm claim, and since #714 the longer think-gap an owner's own finished claim keeps against
    # an arrival from another account — and both are recorded here so a reader can tell which one a wait
    # was priced by. That ruling could not be sized from the ledger — the
    # conversation id is a hash folding in the key that made it, so nothing on a row can be traced back
    # to who held the pair, and `caller_is_owner` relates the row to the **serving** machine's owner,
    # which says nothing about a hold paid against one box and served from another. #570's cost basis
    # had to reconstruct the holder by finding *other* rows served by that machine whose caller was its
    # owner; those two columns make the fact a read instead of a reconstruction.
    # `residency_holder_same_account`: was the pair held by this caller's own account — an account
    # interrupting itself, which is the ordinary case the mechanism was built for.
    # `residency_holder_owns_asked`: was it held by the owner of the machine the question was asked of
    # (the box named by `residency_asked_server_id`)? Its False is **half** of #570's capped population:
    # one account's claim against somebody else's box — and only half, because the same False is also
    # what a stranger waiting behind another stranger on that box reads (#765).
    # `residency_caller_owns_asked` (#765): was the **caller** the owner of that same box? This is the
    # relation the ruled 20 s cap (#632) tests first and the one no column carried, so the capped
    # population could not be counted: `caller_is_owner` (#471) relates the row to the machine that
    # *served*, and since #531 a request can pay a hold against one box and be served from another. The
    # population is therefore three relations, and this is the third: caller owns the asked box, holder
    # is not the caller's account, holder is not that box's owner. It is computed from the caller and the
    # box rather than from the holder, so a row residency declined for want of a resident can still name
    # whose machine it was.
    # All three are NULL where the relation could not be known — nothing resident, a resident first recorded
    # by a router that did not note accounts, or a keyless request whose account does not exist (#66).
    # Unknown is kept apart from False throughout: collapsing them is how a share computed from these
    # columns would stop being a measurement. Written where the answer was given, so they are NULL on
    # precisely the rows residency never answered, and both describe the last answer that decided this
    # row's wait — the same rule `residency_wait_bound` and `residency_pair_waiters` follow.
    residency_holder_same_account: bool | None = None
    residency_holder_owns_asked: bool | None = None
    residency_caller_owns_asked: bool | None = None
    # Pin displacement shadow (#352), recorded at the dispatch boundary and never acted on: whether
    # holding this request on its pinned server is worth its cache, in the vocabulary
    # `routing/displacement` defines (`displaced` / `cooldown` / `load` / `no_alt` / `chain`).
    # `flip_pinned_server_id` is the machine the pin named — on a row that moved elsewhere that is
    # not `server_id`, and it is the starved side of the trade, the machine an operator needs to
    # count. It is a bare id and deliberately no foreign key: a grouping reference for the
    # counterfactual, never joined to render a name (a viewer who does not own that machine gets it
    # masked, #206), so it must not become a link a server removal has to maintain. `flip_cost_ms`
    # prices the prefix a flip would rebuild — #165's own prefill rate over the instrumented chain —
    # so the wait a flip removes (`queue_wait_ms` on the same row) can be read against it. All three
    # are NULL unless the shadow is on, so an untouched deployment reads "not evaluated" rather than
    # "no displacement needed" (#66). Nothing here reorders or delays a request; it is the evidence
    # #352 needs before any client's cache is spent deliberately.
    # `flip_outranking` (#673) is the count the rule turns on and the one number the verdict could not
    # carry: live waiters on the pinned machine holding a strictly better rank than this request. Its
    # absence from the row is what made #352's question unanswerable on any fleet — `decide` returns
    # `no_alt` before reading the count, so 396 of 398 verdict-bearing rows in the live hour the ticket
    # measured said only "nowhere to move", and 97 % of the shadow's log lines carried `outranking: 0`
    # (#672). So `no_alt` with 0 is "late, not outranked, and nowhere to go" and `no_alt` with 3 is the
    # case the rule exists for — two situations the verdict alone conflated, and the reason the verdict
    # vocabulary stays as it is rather than gaining a name. NULL where the count was never read: the
    # switch off, no pin, the pin able to start this request now, and the `chain` verdict, which is
    # returned at the response-state door before any rank question (#66 — unknown, not zero). A count
    # and not an identity, which is #471's line drawn in the same place: `backlog_alt_count` beside
    # #315's shadow already decided that how many waiters a machine has is fleet-readable where *who*
    # they belong to is not, so this survives row masking like the verdict does and for the same reason
    # (#206 masks machines and owners, not queue shapes).
    flip_verdict: str | None = None
    flip_pinned_server_id: int | None = None
    flip_cost_ms: int | None = None
    flip_outranking: int | None = None
    # SPEC-Q2's blind spot, measured (#475, recorded and never acted on). #314's order puts a machine
    # that can start this request now ahead of one that could only queue it, and it never asks what the
    # start costs — so a machine with this model **resident** but finishing someone else's turn loses to
    # an idle one that would have to rebuild this client's prompt. These five columns put both sides of
    # that choice on the row that made it. `warm_wait_verdict` is the vocabulary `routing/warm_wait`
    # defines (`start-cheaper` / `wait-cheaper` / `unpriced`): whether the wait the admission avoided was
    # worth more or less than the rebuild it paid, or whether one side could not be read at all.
    # `warm_wait_spared_server_id` is the warm machine that was passed over — by definition not
    # `server_id`, which is the machine that answered — and it is the starved side of the trade, so it is
    # a bare id with no foreign key like `flip_pinned_server_id` above: a grouping reference for the
    # counterfactual, never joined to render a name (#206 masks a machine the viewer does not own), and
    # never a link a server removal has to maintain. `warm_wait_ms` is that machine's projected drain,
    # taken from #362's own `Retry-After` estimate read with its own queue depth — whole seconds, because
    # that is the resolution of the figure the router already publishes, and it counts what is queued
    # ahead without the turn already in flight, so it is optimistic about waiting. `warm_wait_cost_ms` is
    # #165's prefill rate over the chain this request carries — the same figure the residency,
    # displacement and chain shadows quote — and it is optimistic the other way: #438 measured that rate
    # 4.7x too cheap for one box. The two errors run opposite, which is what makes this pair evidence of
    # a direction rather than a price. `warm_wait_drain_measured` says which kind of figure the wait is:
    # True when it was that machine's queue depth times its measured mean served time, False when it is
    # #362's one-second floor — the answer a machine with nobody queued ahead of it, or one that has never
    # served anything, gives. Stored rather than inferred by the reader, because a wait priced at the
    # shortest value the estimate is allowed to claim is not the same evidence as a measured drain, and
    # the ratio #475 asks to be printed has to be readable over the measured population alone. All five
    # are NULL unless the trade was observed, so a deployment that never had one reads "not evaluated"
    # rather than "the order was right" (#66), and nothing here reordered, delayed or dispatched a single
    # request differently.
    warm_wait_verdict: str | None = None
    warm_wait_spared_server_id: int | None = None
    warm_wait_ms: int | None = None
    warm_wait_cost_ms: int | None = None
    warm_wait_drain_measured: bool | None = None
    # Resident-model eviction shadow (#344, #165's Phase 3), evaluated at the same dispatch boundary
    # and never acted on: on a single-model machine warm on some *other* model, would pushing that
    # model out to load this request's model be worth the swap, and what would it cost? The verdict
    # is the vocabulary `routing/residency` defines (`evict` / `costly` / `cooldown` / `inflight` /
    # `pinned` / `wanted` / `window` / `unknown`) — each one says why the swap is or is not worth
    # making, so a row explains a declined engine instead of only recording it.
    # `shadow_evict_model` is the resident model a load would push out. `shadow_evict_cost_ms` is
    # what that model's own conversation pays re-prefilling when it comes back (#165's prefill rate
    # over the chain the residency planner measured), and `shadow_evict_saved_ms` is the queueing the
    # swap removes: the wait the wanted model's live waiters on this server have already accrued.
    # `shadow_evict_waiters` counts those waiters — the same saved milliseconds mean different things
    # at one request and at twenty. A verdict that fails one of the "unused" conditions carries no
    # cost, because nothing was weighed. All five stay NULL when no question was asked: the switch
    # off, not a single-model host, the wanted model already resident, nothing else resident, a
    # machine never queued on, or a refusal that is not about a swap (#66 — absent is not "nothing
    # worth evicting"). Nothing here moved or delayed a request: these rows are the evidence #344
    # needs before the acting commit exists.
    shadow_evict_verdict: str | None = None
    shadow_evict_model: str | None = None
    shadow_evict_cost_ms: int | None = None
    shadow_evict_saved_ms: int | None = None
    shadow_evict_waiters: int | None = None
    # Rotation-lease shadow (#381 Phase 1), evaluated at the same instant as the five above — where
    # #333's guard decides whether this machine may change hands at all — and acted on by nothing.
    # #344 asks a pairwise question ("is pushing *this* resident out worth *this* load"); these six
    # columns ask the per-machine one #381's ruling called for: **who owns this machine next, and who
    # waits**. `shadow_lease_verdict` is the vocabulary `routing/lease` defines (`burst` / `rotation` /
    # `released` / `granted` / `cooldown` / `unknown`), each name saying both what the grace half of the
    # rule would do and whether today's guard agrees. `shadow_lease_owner` is the model the rule names
    # as the machine's current holder — the model the rule keeps it on or releases it from; the
    # model pushed out on a hand-over is already on this same row as `shadow_evict_model`, so nothing
    # here repeats it. `shadow_lease_hold_ms` is how long this caller would wait for that answer: the
    # grace still running. `shadow_lease_wait_ms` and `shadow_lease_waiters` are the waiting that answer
    # spends — the live waiters on this machine for the model the answer declines to serve, as accrued
    # seconds and as callers, because the same milliseconds mean different things at one request and at
    # twenty. `shadow_lease_age_ms` is the rotation clock: how long since this machine's last
    # router-caused swap, and on a `rotation` row the interval between the swap that let the wanted model
    # go and the one being asked for now — which is the distribution #381's ceiling has to be chosen
    # from, and the reason the phase ships with no ceiling of its own. NULL on a row means the question
    # was never asked: the switch off, not a single-model host, the wanted model already resident,
    # nothing else resident, or a machine never queued on for the two wait columns (#66 — absent, never
    # zero). Nothing held, delayed or reordered anything.
    shadow_lease_verdict: str | None = None
    shadow_lease_owner: str | None = None
    shadow_lease_hold_ms: int | None = None
    shadow_lease_wait_ms: int | None = None
    shadow_lease_waiters: int | None = None
    shadow_lease_age_ms: int | None = None
    # Shared-backlog shadow (#315), computed at each freed slot and acted on by nothing: what one
    # fleet-wide queue would have handed this machine's slot, beside what the machine's own queue
    # actually chose. `backlog_verdict` is the vocabulary `routing/shared_backlog` defines
    # (`same` / `owner_pass` / `batch` / `affinity` / `cross_server` / `idle_fill`) and each name says
    # which rule's removal made the two picks differ — SPEC-P1's owner rung (#494), #98's same-model batch,
    # #154's family preference, the per-server heap's locality, or a slot that went unused while a
    # waiter elsewhere was entitled to it. `backlog_alt_rank`, `backlog_alt_wait_ms` and
    # `backlog_alt_model` describe the waiter the shared backlog preferred over this request, which is
    # how the ticket's acceptance bar is read: no rank's wait may grow past today's equivalent, so a
    # row has to say who was preferred and how long that one had already waited. On `idle_fill` the row
    # is the waiter that was passed over and those three describe the row's own request.
    # `backlog_alt_count` is how many *other* live waiters this machine could have served at that
    # instant — the same verdict means something different with one candidate and with twenty.
    # `backlog_alt_startable` (#397) is what this machine could actually have done with that waiter's
    # model — `routing/startability`'s vocabulary, `resident` / `loading` / `loadable` / `held` /
    # `refused` / `unknown`. Before #397 the two queue picks were compared only on rule-level
    # reachability, so an `idle_fill` row could not say whether the machine was under-used or idle for a
    # reason: a slot handed to a model that is not resident there costs a load, and #9's rule is that a
    # load dwarfs generation speed. Recorded, never acted on — the pick itself is unchanged by it, so
    # rows written before #397 still read alongside rows written after it.
    # All six are NULL when no question was asked: the switch off, nothing waiting anywhere in the fleet
    # when the slot freed, the request taking a slot without queueing, or a waiter that recorded no
    # allowed-server rule (#66 — absent is not "the queues agree"). Nothing here moved, delayed, or
    # reordered a request: #315's acting commit is a separate change, sequenced behind a measured
    # shadow period.
    backlog_verdict: str | None = None
    backlog_alt_rank: int | None = None
    backlog_alt_wait_ms: int | None = None
    backlog_alt_model: str | None = None
    backlog_alt_count: int | None = None
    backlog_alt_startable: str | None = None
    # SPEC-C1's shadow half (#355 comment 13434), recorded on a chained turn — one carrying
    # `previous_response_id` — and never acted on. The ruling is that the chain may yield **only when
    # the conversation can be reconstructed**, and that reconstruction is decided by looking at the
    # request in hand, never by storing anything: no conversation content is kept in the router, which
    # is why these columns describe the shape of a body without ever holding one.
    #
    # `chain_reconstructable` is what the body carries, in `routing/chain_shadow`'s vocabulary
    # (`turn-only` / `messages` / `messages+items` / `referenced`). It is deliberately not a boolean:
    # the ruling's own caveat is that a client sending a *message* history may not send the engine's
    # reasoning and tool items, so a replay on another machine would produce a correct-looking answer
    # that had silently lost the chain's reasoning trace. "Carries the conversation" and "carries
    # everything the next turn needs" are different facts, and collapsing them is the one way this
    # instrument could be quietly wrong.
    #
    # `chain_replay_cost_ms` prices rebuilding the carried history on a machine that has never seen
    # it, at #165's prefill rate — the same rate the residency and displacement shadows quote, so the
    # three price one fleet consistently. NULL means there was nothing in the body to price, which is
    # not a free replay: it is the case whose prefix lives only on the holder, and which the ruling
    # says must wait.
    #
    # `chain_alt_startable` and `chain_alt_count` ask the question #352's `chain` verdict left
    # unanswered: whether **another machine could have started this turn**. They are read from #397's
    # startability projection — `chain_alt_startable` is the best state among the other machines this
    # key may use that offer the chain's model, `chain_alt_count` how many such machines there are —
    # and both are NULL when no question was asked, which is the case where the chain's own machine
    # could take the turn immediately (#66: silence is not "nowhere to go").
    #
    # The fourth thing the ruling asked for — how long the turn waited on its pinned machine — needs
    # no column of its own, because a chained turn has exactly one candidate: on a sticky row
    # `queue_wait_ms` **is** the pinned-machine wait, and the two halves of the trade sit side by side.
    chain_reconstructable: str | None = None
    chain_replay_cost_ms: int | None = None
    chain_alt_startable: str | None = None
    chain_alt_count: int | None = None
    # SPEC-C1's **acting** half (#355, ruled 2026-11-29): when a chained turn continued on a machine
    # other than the one that held its prefix, the machine it left and why that machine could not serve
    # the turn (`offline`, `owner_parked`, `availability`). The machine it landed on is already named by
    # `server_id`, so these two describe only what the decision changed — and both are NULL on a turn
    # that ran §6.8's pinned route, which reads "did not move", never "would not have been able to".
    #
    # Bare id, no foreign key, like `flip_pinned_server_id`: the row outlives the server, and a chain
    # that moved off a machine later deleted must keep saying which one it left.
    chain_rehome_server_id: int | None = None
    chain_rehome_reason: str | None = None
    # SPEC-F4's **acting** half (#513, ruled 2026-11-29): when a queue is full, rank now decides who gets
    # the place — an arrival that strictly outranks the weakest waiter on its line takes it, and that
    # waiter goes back to the tail rather than being refused. Both directions of that trade are recorded,
    # because the ruling's stated purpose is that a livelock should be "visible instead of inferred", and
    # either number on its own can only be read as an accident.
    #
    # `queue_displacements` counts the places **this** request took on its way in (1 at most today: one
    # place is all an admission needs). `queue_times_displaced` counts the times this request was itself
    # sent back to the tail by someone outranking it — the livelock signal, since a waiter pushed many
    # times and finally refused is the caller the flat bound used to protect nobody. `queue_pushed_by_rank`
    # is the rank of the arrival that last pushed it, which is what lets a reader tell "the low tier was
    # pushed by the upper tiers, as ruled" from "pushed by traffic of its own rung", the second being
    # something the ladder's rung comparison forbids and a counter alone could never show.
    #
    # All three are NULL unless something happened: a request that walked up to a free slot, or queued
    # below the depth bound, was never asked either question, and #66 says an unasked question is not a
    # zero. So `queue_times_displaced = 3` reads "this caller waited, was pushed three times, and then
    # either got its slot or timed out"; and no row says "I waited and nobody pushed me", which is the
    # fleet's steady state and not a fact worth a column value.
    queue_displacements: int | None = None
    queue_times_displaced: int | None = None
    queue_pushed_by_rank: int | None = None
    # Which depth bound refused this caller (#642), on the row the refusal produced: `fleet` for
    # `queue_global_depth`, `per_key` for #342's `queue_per_key_depth`. Both bounds answer with
    # `error_class = queue_full`, because #393 comment 13464 ruled the refusal class down to the one the
    # caller already knew, so the class cannot say **what was full** — and the two answers need different
    # remedies from different people. Before this column a fleet refusing 90 % on one hammering key read
    # in Analytics exactly like a fleet at its depth, and the operator's read of it ("add capacity") was
    # the wrong half of the fix (#642's finding).
    #
    # Only the refusal rows carry it. The hop (#314) writes no refusal row when a later candidate takes
    # the request, so a served row that walked past a full machine has nothing to name here — its hop is
    # `queue_full_skipped_ids` below, and the bound that spoke at the machine it skipped stays unrecorded
    # rather than inferred from which queue was deeper at a moment nobody sampled (#66).
    #
    # NULL means either that this row is not a depth refusal, or that the router writing it did not
    # record which bound spoke. Those two are not separable from the row, and neither is a value to
    # invent; `routing_digest` reports them as a third figure rather than folding them into `fleet`.
    queue_bound: str | None = Field(default=None, max_length=16)
    # #314's hop, on the row the hop produced (#609). A full queue is a hop, not an answer: the walk moves
    # to the next candidate having spent nothing at the box that refused — no slot, no wait — and the
    # request is usually served there. Until this column the *saved* request was indistinguishable from one
    # that never tried the full machine: `queue_full_skipped` was read only on the terminal path, to build
    # the `503` that says every candidate was full, and `admission_note` is NULL here because a served row
    # has no refusal to explain. That is why #587's hop witness had to prove the hop from the refusing
    # engine's own log plus a control ask that could not hop (#609 filed it from that rig).
    #
    # The value is the `server_id`s this request's walk was refused at with `queue_full` and then walked
    # past, space-separated in the order #341's note renders them, so one admission writes one string and
    # the population groups. Its presence answers "how often does the hop save a request"; its contents
    # answer "which machines are callers being refused at" — the two questions an operator could not ask,
    # and the reason `scripts/queue_guard.py` had no hop rate to report. NULL means no hop happened, or a
    # router that did not record one (#66: the two are not separable from the row, and neither is a value
    # to invent). Ids, never names, with the same masking as `flip_pinned_server_id`: a machine another
    # account may not see is not this row's to name (#206), and it stays a bare id with no foreign key
    # because the row outlives the machine.
    #
    # What it cannot say, stated here so nobody reads more out of it: `queue_wait_ms` on the same row is
    # the wait at the machine that **took** the request, so the failed admission at the machine it skipped
    # has no price on this row. Whether a hop costs the caller anything is still unmeasured.
    queue_full_skipped_ids: str | None = Field(default=None, max_length=64)


# `RequestDayStats.server_id`'s "no machine was named" value (#716). It is a number rather than NULL
# because SQLite treats NULLs as distinct inside a unique index, so NULL-keyed groups would never
# collide with their own next roll-up. Ids start at 1, so 0 can never name a machine.
NO_MACHINE_SERVER_ID = 0


class RequestDayStats(SQLModel, table=True):
    """One UTC day of the request log, folded into sums so the raw rows can be deleted (#716).

    `RequestLog` is the router's only record of what it did, and until this table existed the
    retention job's pruning was a plain loss: an operator who set `request_log_retention_days` to 30
    lost every count, token total and wait average older than that, with nothing left to answer "how
    much did this fleet serve last quarter". The maintainer's ask was the opposite order — keep the
    aggregate, drop the individual rows — which is what this table is for.

    What it holds is only what a sum can carry honestly. Every figure is a `sum` plus the `count` of
    rows that contributed to it, never a mean: an average stored twice over two roll-ups would be the
    average of averages, and a day rolled up in pieces (the cutoff moves continuously, so a day's rows
    can be folded by several runs before it is gone) must add rather than overwrite. A reader who wants
    the mean divides `latency_ms_sum` by `latency_ms_count` and can see how thin it is.

    What it deliberately does **not** hold is any account, key, conversation or client identity. The
    row outlives the raw rows that carried them, so anything identifying would keep a person's traffic
    attributable to them past the window `request_log_retention_days` promises and past an erasure
    (#293, §10): the delete cascade and the vault are what make a subject's history end, and a summary
    keyed by `user_id` would be a record of them the purge cannot reach. A day-and-machine total says
    how much was served, which is the question the raw rows were being kept for.

    `server_id` is `0` rather than `NULL` when no machine was named — a refusal at the door, a machine
    deleted after the row — because SQLite treats NULLs as distinct inside a unique index, so a
    NULL-keyed group would never conflict with itself and each roll-up run would insert a fresh row for
    the same day. `0` is not a machine id: ids start at 1, and the read side renders it as "no machine".

    `ts` on the raw rows is the instant the row was **written**, which for a served request is its
    completion, so a request that starts at 23:59 and finishes at 00:02 lands on the later day. That is
    the same day boundary every window query in `monitor/analytics.py` already uses; the summary does
    not redefine it.
    """

    __tablename__ = "requestdaystats"
    __table_args__ = (
        Index("ix_requestdaystats_day_server_model", "day", "server_id", "model", unique=True),
    )
    id: int | None = Field(default=None, primary_key=True)
    # "YYYY-MM-DD" in UTC, as `date(ts)` renders it, so the roll-up's grouping key and the read side's
    # filter are the same string. Fixed-width, so ordering by it is chronological.
    day: str = Field(max_length=10, index=True)
    server_id: int = Field(default=0)
    # The model actually served, falling back to the one asked for (`coalesce(model_resolved,
    # model_requested)`), which is what `usage_by_model` groups on. A virtual model's name never
    # appears here: the resolved model is the thing that cost the engine's time.
    model: str = Field(default="", max_length=190)
    requests: int = Field(default=0)
    # Buckets on the HTTP status, not on `error_class`: a refusal class is a routing decision and a
    # status is what the caller saw, and the two are not interchangeable (#66).
    succeeded: int = Field(default=0)
    client_error: int = Field(default=0)
    server_error: int = Field(default=0)
    streamed: int = Field(default=0)
    prompt_tokens: int = Field(default=0)
    completion_tokens: int = Field(default=0)
    cached_tokens: int = Field(default=0)
    # Each `*_sum` is paired with the count of rows that had a value at all, so a column that was
    # mostly NULL does not become a mean over the whole day (#66: "not measured" is not zero).
    latency_ms_sum: int = Field(default=0)
    latency_ms_count: int = Field(default=0)
    ttft_ms_sum: int = Field(default=0)
    ttft_ms_count: int = Field(default=0)
    queue_wait_ms_sum: int = Field(default=0)
    queue_wait_ms_count: int = Field(default=0)
    residency_wait_ms_sum: int = Field(default=0)
    residency_wait_ms_count: int = Field(default=0)
    residency_saved_ms_sum: int = Field(default=0)
    warm_gate_ms_sum: int = Field(default=0)
    warm_gate_ms_count: int = Field(default=0)
    # The last roll-up that touched this day. A day whose rows are all gone stops being updated, so this
    # is what tells a fully-folded day from one still receiving rows near the cutoff.
    updated_at: datetime = Field(default_factory=utcnow)


class ServerMetrics(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    server_id: int = Field(foreign_key="server.id", index=True)
    ts: datetime = Field(default_factory=utcnow)
    ewma_ttfb_ms: float | None = None
    ewma_latency_ms: float | None = None
    ewma_tps: float | None = None
    error_rate_1h: float | None = None
    # The two counts the ratio above was computed from (#491, SPEC-S1). The ratio alone cannot
    # rebuild the 1 h error window it measured, so a deploy dropped the router's knowledge of a
    # machine that was actively failing — and the window takes up to an hour of traffic to re-earn.
    # A count is the only shape that survives honestly: it says how many outcomes were seen, so the
    # ratio can be re-derived after partial traffic arrives, instead of a lone float being asserted
    # forever by whatever measured it last.
    #
    # `NULL` means the window held nothing when the row was written — "not measured", distinct from
    # `0`, which would say "this many failures were seen" (#66). No timestamps are stored: the live
    # window is keyed on `time.monotonic()`, which is process-relative, so a persisted stamp would
    # be a number with no meaning on the other side of a restart.
    ok_1h: int | None = None
    bad_1h: int | None = None
    active: int = 0
    queued: int = 0


class ModelBenchmark(SQLModel, table=True):
    """One operator-asked measurement of what one model costs on one machine (#413).

    The router already times load, prefill and generation — but only on rows traffic happened to
    produce, so a model nobody asked a machine for has no number anywhere, and the term the routing
    work most needs (**the prefill cache a swap throws away**) cannot come from traffic at all: it
    only exists if someone deliberately re-sends the same prompt across a state change. This table is
    where that deliberate measurement lands, one immutable row per press of *Benchmark*, so a figure
    carries the job that produced it (prompt size, output size, the moment it was taken) and cannot
    silently read as current forever after.

    **Measured and observed are not the same column and are never averaged.** `observed_load_ms` is
    this pair's median load time from live traffic at the moment of the run, kept here beside the
    measured figures precisely so the two can be read against each other: a benchmark runs with
    nobody waiting, and every number #381 spends a hand-over on is a number *about* contention. The
    reader that prints them does so in separate blocks.

    Every measurement column is NULL when that attempt did not happen or did not answer — never 0
    (#66). `ok` says the whole run completed, not that one attempt did: a run interrupted by real
    traffic is recorded with `ok` false and a `note` naming what interrupted it, because the absence
    of a number is the answer a caller has to be able to see.
    """

    __table_args__ = (Index("ix_modelbenchmark_server_model_at", "server_id", "model_id", "at"),)
    id: int | None = Field(default=None, primary_key=True)
    server_id: int = Field(foreign_key="server.id", index=True)
    model_id: str
    at: datetime = Field(default_factory=utcnow)
    # Who asked. A benchmark is not anonymous work like a pre-warm: it spends GPU minutes on someone's
    # machine because a named person pressed a button, and on a shared fleet that has to be traceable.
    requested_by: int | None = Field(default=None, foreign_key="user.id", index=True)
    # --- the job, as much as the measurement. Both prompt and output are fixed by the benchmark's own
    # settings, so two machines measured a week apart were asked the same question.
    prompt_chars: int = 0
    output_tokens: int = 0
    # --- what the machine said about itself before the run, in #397's vocabulary (`resident`,
    # `loadable`, `loading`, …). NULL means the router held no claim for this pair at all — "not
    # known", which is a different answer from "resident" and changes how the numbers below read: a
    # first answer that took 9 s on a pair known to be resident is a load the router did not know
    # about, and on a pair it never claimed, it is simply the cost of the model.
    start_state: str | None = None
    # This pair's median load time from live traffic, read at run time (#411's source). Stored rather
    # than joined later: the comparison is between what traffic said *then* and what this press said.
    observed_load_ms: int | None = None
    # --- the three answers, each one a whole round trip measured engine-side with the machine held
    # (see `routing/benchmark.py`). `first_answer_ms` is the fixed prompt asked once, which pays any
    # load the engine had to do plus a cold prefill; `resident_answer_ms` is the same request asked
    # again immediately, paying neither, so their difference **is** the discarded-prefill term the
    # maintainer's hand-over ruling named, and `generate_ms` is the same prompt asked with the fixed
    # output size, from which decode time falls out.
    first_answer_ms: int | None = None
    resident_answer_ms: int | None = None
    generate_ms: int | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    # --- outcome. `status` is the engine's HTTP answer on the attempt that stopped the run, and NULL
    # means the engine was never reached at all (a transport or tunnel failure), which is a different
    # sentence from a 500.
    ok: bool = False
    status: int | None = None
    note: str = ""


class ConnectionPin(SQLModel, table=True):
    """§6.4's pin: the machine a conversation was last served on, as a preference.

    **Keyed on the conversation, not the credential (#868).** Ruled 2026-12-19 (comment 27103): *"we do
    actually want per conversation pinning"*, so a key carrying several live conversations stops each one
    fighting over the single record it used to share. The residency hold was already per-conversation; the
    pin joins it. Nothing is carried across from the key-keyed table — the ruling is a fresh start, because
    a pin expires on `pin_ttl_s` anyway and a ten-minute window of lost affinity is cheaper than a migration
    that guesses which conversation owned each row.

    No foreign key to a conversation: the id is `routing/conversation.py`'s owner-scoped content hash — the
    chain hash mixed with the credential id and the model, so the same messages sent under two keys are two
    conversations — and the registry computes it rather than storing it. #476 also rules the pin stays a
    separate record from the residency hold and the sticky route, precisely so a preference's displacement
    rule cannot fire on a hard route.
    """
    __tablename__ = "connection_pin"
    conversation_id: str = Field(primary_key=True)
    model: str = Field(primary_key=True)
    server_id: int = Field(foreign_key="server.id", index=True)
    expires_at: datetime


class VirtualProfile(SQLModel, table=True):
    """A user-owned, shareable pool of concrete model ids (§6.5).

    Namespaced per owner: the public id is ``<owner-username>/<name>``, so two users may each
    have a profile called ``fast-chat``. Sharing mirrors servers via ``share_scope``. A
    tombstone (#168 gap 2) mirrors servers: the row and name survive for analytics, while
    routing, REST lists, and the name slot all drop it.
    """
    __tablename__ = "virtual_profile"
    __table_args__ = (
        # Active-scoped uniqueness (the #142 tombstone pattern): a tombstoned profile stops
        # occupying its (owner_id, name) slot, so the name becomes reusable once deleted.
        Index(
            "ix_virtual_profile_owner_name_active", "owner_id", "name", unique=True,
            sqlite_where=text("deleted_at IS NULL"),
        ),
    )
    id: int | None = Field(default=None, primary_key=True)
    owner_id: int = Field(foreign_key="user.id", index=True)
    name: str = Field(index=True)  # unique per owner among live rows (see __table_args__)
    strategy: VirtualStrategy = VirtualStrategy.any
    entries_json: str = Field(default="[]", sa_column=Column(Text))  # ordered [{model, servers?}]
    # #992: optional generation defaults for requests through this profile, merged field by field:
    # request field > profile default > the answering model row's stored default.
    params_json: str = Field(default="{}", sa_column=Column(Text))
    share_scope: ShareScope = ShareScope.owner
    deleted_at: datetime | None = Field(default=None, index=True)


class ProfileUser(SQLModel, table=True):
    """share_scope == specific: which users may request a virtual model."""

    __tablename__ = "profile_user"
    profile_id: int = Field(foreign_key="virtual_profile.id", primary_key=True)
    user_id: int = Field(foreign_key="user.id", primary_key=True)


class ModelPair(SQLModel, table=True):
    """Schema only in v1 (future model pairing — §15)."""
    id: int | None = Field(default=None, primary_key=True)
    primary_model: str
    secondary_model: str
    context_threshold: int
    enabled: bool = False


class AdminApiToken(SQLModel, table=True):
    __tablename__ = "admin_api_token"
    id: int | None = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="user.id", index=True)
    token_hash: str = Field(unique=True, index=True, repr=False)
    name: str
    # #60: who minted the token (differs from user_id when an admin issues one for a
    # dedicated operator account). Nullable so pre-existing rows stay valid.
    created_by: int | None = Field(default=None, foreign_key="user.id")
    created_at: datetime = Field(default_factory=utcnow)
    last_used_at: datetime | None = None
    # #60: optional hard expiry; the auth layer rejects the token once it is in the past.
    expires_at: datetime | None = None


# #683: a notification channel one account added for itself.
#
# Two columns hold a secret and both are `repr=False`, because which one is a credential depends on the
# provider. A Discord webhook URL **is** the credential — anybody who can read the URL can post to it —
# so `target_enc` carries it and `token_enc` stays NULL. A Gotify target is the base URL of the server
# (not secret) and the app token is the credential, so `token_enc` carries that instead. Both travel as
# #247's envelope (`encrypt_credential`), the same home #325 approved for `notify_gotify_token`, and
# neither is ever returned by a read: the API and the page show a masked target only.
#
# No `enabled` column: the ruling (#683, 27451) named adding and removing a provider, and a row that
# exists is a row that fires. No tombstone either — nothing else keys off a channel, so a hard delete
# cannot orphan history the way revoking a key instead of deleting it would (#168's reasoning).
#
# #1230 (ruled 2026-12-29, comment 39436): `user_id` is nullable, and NULL is the deployment's own
# sentinel — an administrator-managed channel every event reaches, an extra recipient beside the
# router-wide settings channel. #683's owner-only rule holds structurally on the sentinel: every
# account-facing query filters `WHERE user_id = ?`, and NULL never matches `= ?`.
class NotifyChannel(SQLModel, table=True):
    __tablename__ = "notify_channel"
    id: int | None = Field(default=None, primary_key=True)
    user_id: int | None = Field(default=None, foreign_key="user.id", index=True)
    # "gotify" or "discord". Plain string, like `edit_source`: a new provider must be addable later
    # without re-typing history, and the send path already refuses a row whose provider it does not know.
    provider: str = Field(max_length=16)
    # The account's own name for the channel ("My phone"), shown beside the masked target so a person
    # with two channels can tell which one to delete. Never used for routing.
    label: str = Field(max_length=80)
    target_enc: str = Field(repr=False)
    token_enc: str | None = Field(default=None, repr=False)
    created_at: datetime = Field(default_factory=utcnow)


# What an `AccountEdit` row records (#292 widened the table from revocations to account acts).
# Plain strings, like `edit_source`: a new act must be addable later without re-typing history, and
# a value that reads as a sentence would force every page to re-word it.
ACCOUNT_EDIT_KIND_REVOCATION = "credential_revocation"  # #288: stopped the account's bearer creds
ACCOUNT_EDIT_KIND_DISABLED = "account_disabled"          # #292: suspended the account
ACCOUNT_EDIT_KIND_ENABLED = "account_enabled"            # #292: lifted the suspension
# #294: the account, or an administrator, erased it. Recorded even for a self-delete, where there is
# nobody left to tell, because the row is what explains the disappearance of a shared server later.
ACCOUNT_EDIT_KIND_DELETED = "account_deleted"
ACCOUNT_EDIT_KINDS = (
    ACCOUNT_EDIT_KIND_REVOCATION,
    ACCOUNT_EDIT_KIND_DISABLED,
    ACCOUNT_EDIT_KIND_ENABLED,
    ACCOUNT_EDIT_KIND_DELETED,
)

# How each act is said to the account it happened to (#285's discipline, applied to `kind`). A NULL
# kind is a row written before the router distinguished acts, so it is said as "not recorded" and not
# guessed at: telling someone their fleet was stopped when the row may have been a credential
# revocation would put a fact in their history that nothing recorded.
ACCOUNT_EDIT_KIND_LABELS = {
    ACCOUNT_EDIT_KIND_REVOCATION: "credentials revoked",
    ACCOUNT_EDIT_KIND_DISABLED: "account deactivated",
    ACCOUNT_EDIT_KIND_ENABLED: "account reactivated",
    ACCOUNT_EDIT_KIND_DELETED: "account deleted",
}


def account_edit_kind_label(kind: str | None) -> str:
    """The wording for one account-act row, never a guess when the row does not say (#292).

    A single source so the Users page's chip, the Profile page's banner and the REST history route
    cannot each invent their own name for the same row (#285's rule, applied to `kind`).
    """
    if not kind:
        return "act not recorded"
    return ACCOUNT_EDIT_KIND_LABELS.get(kind, kind)


class AccountEdit(SQLModel, table=True):
    """An administrator's act on somebody else's account (#288, following #243's answer D).

    Ticking "require all clients to login again" while resetting another account's password stops
    that account's tokens and inference keys — the blast radius of revoking a tunnel token, done by
    somebody who does not own them. The affected owner has to learn who did it and what stopped, so
    the row names the actor and counts what the stamp retired. One row per foreign act: an
    account rotating its own password has nobody to tell, and #276's browser half is not an
    administrator act at all.

    #292 widened the table from revocations to account *acts*: deactivating or reactivating an
    account now writes one too, because a fleet stopping is the same blast radius. That is what
    `kind` is for — the two acts need different sentences, and a page that guessed which one an old
    row was would be inventing a fact about somebody's history.

    `actor_name` is the username **at the time of the act**, copied rather than joined, so an
    account renamed or deleted afterwards cannot rewrite history. `changes_json` holds plain
    sentences for the owner rather than for a parser, and carries no credential material: the counts
    are what the owner needs, and a hash or prefix would only be a leak.

    #294 added one act that has no owner to tell: an account erasing itself. The row is still written,
    because the trail is what explains a vanished shared server to the people left routing against
    nothing, and it copies the actor as `self` rather than the username the cascade has just erased.
    """

    __tablename__ = "accountedit"
    __table_args__ = (Index("ix_accountedit_user_at", "user_id", "at"),)
    id: int | None = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="user.id", index=True)
    actor_id: int = Field(foreign_key="user.id", index=True)
    actor_name: str
    # Not-null with a default, like `serveredit.changes_json`'s intent: a history row that carries no
    # description would be unreadable to the owner it is meant for.
    changes_json: str = Field(default="[]", sa_column=Column(Text, nullable=False))
    # Which act this row records (`ACCOUNT_EDIT_KINDS`), or NULL on a row written before the router
    # distinguished them (#292). Nullable with no default for #66's reason: an old row means "not
    # recorded", and a default would relabel every #288 revocation as something else.
    kind: str | None = None
    at: datetime = Field(default_factory=utcnow)


class DeletionVault(SQLModel, table=True):
    """The identity a deleted account's erasure destroys, kept encrypted and bounded (#293).

    #292 made deletion an anonymization: the username becomes a tombstone marker and the email goes,
    so an abuse investigation opened the day after an account is erased has nothing to investigate.
    This row is that consequence handled — the identity is copied here, under its own secret, before
    the cascade destroys it, and the retention job deletes the row when the window closes.

    What is stored, and what is not. The encrypted payload carries the things an investigation needs
    and nothing else: the username, the email, the source addresses that account's requests arrived
    from, the labels of its client keys, and counts. **No traffic content** — request rows never held
    prompt bodies, and this table holds none either, so a vault row says who an account was, not what
    it asked for. The columns below are metadata: they must be readable without the secret, because
    an operator has to be able to see that a row exists, when it expires, and whether it is held, from
    a page that is not going to decrypt anything. `key_ref` is the *id* of the key that produced the
    ciphertext (`security.key_id`, a hash prefix, not a secret), which is what makes an unreadable row
    reportable instead of mysterious — the same discipline #247 applies to stored engine credentials.

    `hold` is the escape valve, and the reason it is a column rather than a setting: keeping one
    subject's identity past the window must not require raising the retention period for every account
    on the router. It is set with a reason and the acting admin's username, copied rather than joined
    so a later rename or deletion cannot rewrite it, and clearing it puts the row back on the ordinary
    clock. `read_count` is how "who looked at this, and how often" is answerable — the log line names
    every read, and this says how many there were.

    A row is never rendered in a listing: the Users page shows the anonymized projection, and only the
    one decrypting route returns plaintext, to an admin, with a reason recorded.
    """

    __tablename__ = "deletionvault"
    __table_args__ = (Index("ix_deletionvault_created", "created_at"),)
    id: int | None = Field(default=None, primary_key=True)
    # The tombstone row's id. The account keeps its id after deletion (#168 keeps history
    # attributed), so this is a stable handle on a subject whose name no longer exists.
    user_id: int = Field(foreign_key="user.id", index=True)
    # `security.wrap_key`'s envelope: `lrk1:<key-id>:<fernet token>`. Text because a ciphertext is
    # not a short identifier — it is the whole payload, and it must never be truncated.
    pii_enc: str = Field(sa_column=Column(Text, nullable=False))
    key_ref: str
    created_at: datetime = Field(default_factory=utcnow)
    # Extended past the retention window while an incident is open. The row ages normally again the
    # moment this is cleared, and the purge skips held rows whatever the clock says.
    hold: bool = False
    hold_reason: str | None = None
    hold_by: str | None = None
    held_at: datetime | None = None
    read_count: int = 0
    last_read_at: datetime | None = None


class ResponseState(SQLModel, table=True):
    """Responses API sticky routing (§6.8)."""
    __tablename__ = "response_state"
    __table_args__ = (Index("ix_responsestate_expires", "expires_at"),)
    response_id: str = Field(primary_key=True)
    server_id: int = Field(foreign_key="server.id", index=True)
    key_id: int | None = Field(default=None, foreign_key="clientkey.id")
    model: str
    # The conversation identity the router resolved for the turn that produced this response id
    # (#514, #476's ruling that a supplied parent counts as *evidence*). A follow-up that names
    # this id is the router's own record of which conversation the caller means, which is what a
    # `/v1/responses` turn otherwise never has: the identity fingerprint reads `messages`, and a
    # Responses body carries `input`. Both are NULL on a row written before #514, and on a turn
    # whose identity was never computed — "not recorded", never a guessed identity (#66). Nothing
    # here is a claim: residency, pins and the route matrix keep reading their own records, and
    # `key_id` is what keeps another owner's id from supplying an identity to this caller (#141).
    conversation_id: str | None = None
    conv_turn_no: int | None = None
    created_at: datetime = Field(default_factory=utcnow)
    expires_at: datetime


class InviteCode(SQLModel, table=True):
    __tablename__ = "invite_code"
    code: str = Field(primary_key=True)
    # Friendly label (e.g. a campaign name) so a long-running, multi-use code is recognisable.
    name: str = Field(default="", max_length=120)
    created_by: int = Field(foreign_key="user.id", index=True)
    used_by: int | None = Field(default=None, foreign_key="user.id")
    max_uses: int = 1
    use_count: int = 0
    expires_at: datetime
    created_at: datetime = Field(default_factory=utcnow)


class InviteUse(SQLModel, table=True):
    """One row per sign-up that redeemed an invite code, so a multi-use code can show every
    account it created (``InviteCode.used_by`` only remembers the most recent)."""

    __tablename__ = "invite_use"
    id: int | None = Field(default=None, primary_key=True)
    code: str = Field(foreign_key="invite_code.code", index=True)
    user_id: int = Field(foreign_key="user.id", index=True)
    used_at: datetime = Field(default_factory=utcnow)


class Setting(SQLModel, table=True):
    key: str = Field(primary_key=True)
    value_json: str = Field(default="null", sa_column=Column(Text))


class SessionEpoch(SQLModel, table=True):
    """How many times this instance has signed all browsers out (#247). One row, always.

    Stored in its own table rather than as a `Setting` row on purpose: `reset_runtime_settings()`
    deletes every `Setting` row, and a session epoch must survive that — an accidental "reset all
    settings" is exactly the moment an operator least wants to be signed out of the admin UI.

    The value rides in every session cookie (`auth/sessions.py`), so bumping it invalidates every
    browser session at once — including cookies still signed by a secret this process accepts,
    which is why an env-only secret rotation needs it. Client keys, admin API tokens and tunnel
    agent connections are separate credentials and are not affected.
    """

    __tablename__ = "sessionepoch"
    id: int = Field(default=1, primary_key=True)
    epoch: int = 0
    # The last `BUNCHA_AI_SESSION_EPOCH` value applied (#247): comparing against what was applied,
    # rather than against a timestamp, is what makes restarting with an unchanged environment a
    # no-op while any change to the variable signs everyone out.
    env_value: str | None = None
    updated_at: datetime = Field(default_factory=utcnow)


class InstanceIdentity(SQLModel, table=True):
    """This router's own identity: an instance UUID and the ed25519 key that proves it (#1177 stage 1).

    One row, always, minted at boot by `peering.identity.ensure_instance_identity`. It sits beside
    `SessionEpoch` because it is the same kind of object — a fact about this instance that no reset of
    the settings may erase — and for the same reason it is not a `Setting` row: `reset_runtime_settings()`
    deletes every setting, and a router that lost its identity mid-life would silently become a *new*
    peer to anyone who had already verified it.

    The private half is stored in #247's envelope, which is what makes the rotation census in
    `engine_key_migration.py` a true statement about every secret this router holds rather than one
    with a row quietly left out. `public_key` is in the clear on purpose: it is public, and showing an
    operator the fingerprint their peer verified must not need a decryption.

    Revoking an identity means rotating the key — nothing here deletes the row, because a missing row
    would mint a fresh identity on the next boot and every peer would read this instance as someone
    else.
    """

    __tablename__ = "instanceidentity"
    id: int = Field(default=1, primary_key=True)
    instance_id: str = Field(unique=True)
    public_key: str
    private_key_enc: str = Field(repr=False)
    created_at: datetime = Field(default_factory=utcnow)
    # When the key was rotated, as distinct from when the instance was created: an operator asking
    # "has this box's identity changed?" needs both answers, and one timestamp cannot carry them.
    rotated_at: datetime | None = None


class WorkerLease(SQLModel, table=True):
    """Singleton lease naming the one router process serving this database (#985).

    A second worker process (``uvicorn --workers N``, gunicorn pre-fork, or a second replica
    pointed at the same SQLite file) must refuse to start: every queue, slot counter, pin, warmth
    entry, guard bucket and background loop is per-process, so N workers silently multiply rate
    budgets, duplicate alerts and probes, and lose the fleet-wide queue's wake-ups. The lease is
    held with a heartbeat; a clean shutdown removes the row, and a crashed worker's row expires
    after ``worker_lease.STALE_AFTER_S`` so a restart can take over.
    """

    __tablename__ = "workerlease"
    id: int = Field(default=1, primary_key=True)
    worker_id: str
    pid: int
    hostname: str = ""
    started_at: datetime = Field(default_factory=utcnow)
    heartbeat_at: datetime = Field(default_factory=utcnow)


class WorkerNode(SQLModel, table=True):
    """One row per live router process, heartbeated (#1176 stage 1).

    `WorkerLease` above answers *may this process start*; this answers *how many are serving now*,
    which is the question every per-worker budget and the shared queue backend has to ask before it
    can divide anything. The two stay separate deliberately: the lease is a mutex with one row and a
    takeover rule, and a registry that grows a row per worker cannot be that mutex without changing
    what #985's guard means.

    Rows expire by heartbeat rather than by a shutdown write: a process killed with SIGKILL leaves no
    chance to delete its row, and a stale registry is the difference between "one worker, use the
    in-process path" and "three workers, share" decided from rows nobody is refreshing.
    """

    __tablename__ = "workernode"
    worker_id: str = Field(primary_key=True)
    pid: int
    hostname: str = ""
    started_at: datetime = Field(default_factory=utcnow)
    heartbeat_at: datetime = Field(default_factory=utcnow)


class LeaderLease(SQLModel, table=True):
    """Which live worker runs one named background loop (#1176 stage 1).

    #985 §2: health probes, metrics snapshots, retention compaction, notification delivery,
    engine-key migration and pre-warm each repeat in every worker today, so alerts arrive N times,
    engines are probed N times, the dashboard shows whichever worker wrote its snapshot last, and
    `VACUUM` contends with itself on the busy file. One row per loop name, held with a heartbeat and
    taken over once its holder stops refreshing it, means exactly one worker does that work however
    many are live.

    Named rows rather than one lease: a loop that stalls must not stop the others, and an operator
    asking "who is pre-warming my fleet" needs the answer per loop.
    """

    __tablename__ = "leaderlease"
    name: str = Field(primary_key=True)
    holder: str
    pid: int
    hostname: str = ""
    acquired_at: datetime = Field(default_factory=utcnow)
    heartbeat_at: datetime = Field(default_factory=utcnow)


class QueueEntryRow(SQLModel, table=True):
    """One waiting waiter as a fleet-wide row (#1176 stage 3, #1219's ruled option 1).

    #1176 item 3 moves the fleet queue's authority behind a `QueueBackend`: with one worker the
    in-process `WaitQueue` stays the queue (and `InProcessQueueBackend` is that choice, with no
    polling and no round-trip); with several, waiting entries and awards become rows so a waiter on
    one worker can be awarded a slot freed on another. This table is the shared mode's half of that
    sentence. It is dormant until #985's boot guard is lifted — `MULTI_WORKER_SUPPORTED` is still
    `False`, so a second worker refuses to start and this table stays empty in production — and the
    acceptance bar for the stage is that one worker behaves identically with the backend installed.

    The ordering columns are #1219's follow-on B1: every mechanic the in-process heap orders by is a
    column here, and the award is one `ORDER BY` over them rather than a Python comparison no other
    worker can run. `ladder_band` and `owner_flag` are #386's ladder key computed at enqueue (the
    scheduler owns `owner_id`, SQL cannot), `enqueue_time` is wall-clock because the in-process
    field is a per-process monotonic reading that means nothing to another worker, and `seq` keeps
    its place as the within-instant tiebreak it has always been. `stand_until`/`stand_server_id`
    carry #473's residency hold: a hold owed **here** excludes the row from this machine's award,
    and a hold owed elsewhere does not (#497 — the other machine has nothing resident to wait for).
    `allowed` is #315's candidate list as a comma-joined id list, empty meaning no rule was
    recorded, which `_may_award` reads as "admitted against this machine or not at all".

    `state` is the award's whole vocabulary: `waiting` until one atomic `UPDATE` (#1219's follow-on
    C) flips the top-ranked eligible row to `granted` and names the machine that freed the slot,
    then the awarded waiter's own poll removes its row. A waiter whose worker dies leaves a row
    behind exactly like a crashed process leaves a heartbeat behind — `workernode` says who is
    still alive, and the reclamation pass takes the dead worker's rows with it.
    """

    __tablename__ = "queueentry"
    id: int | None = Field(default=None, primary_key=True)
    worker_id: str = Field(index=True)
    server_id: int
    model: str = ""
    family: str = ""
    # #386's ladder key, in the order the award orders by: band, then the owner flag, then rank.
    rank: int
    ladder_band: int
    owner_flag: int
    enqueue_time: float
    seq: int
    # #513's displacement evidence, and #473's hold: when this row was last pushed back (if ever),
    # and the hold's outer bound on the machine it binds. NULL means never pushed / no hold owed.
    pushed_at: float | None = None
    stand_until: float | None = None
    stand_server_id: int | None = None
    # #315's candidate list, comma-joined; "" is the recorded-no-rule case, not an empty choice.
    allowed: str = ""
    user_id: int | None = None
    key_id: int | None = None
    conv_id: str | None = None
    state: str = "waiting"
    granted_by: int = 0
    granted_at: float | None = None


class SlotReserve(SQLModel, table=True):
    """One worker's held share of one machine's fleet cap (#1176 stage 3, #1219's option 1).

    The ruling's division: per-worker in-process counters stay authoritative for **local** headroom,
    while the rows decide the **fleet** cap. A grab in shared mode is an awaited atomic reserve
    here — one row per (machine, worker), the fleet total being the sum over a machine's rows — so
    two workers cannot between them take a machine's last slot, and the check-then-take cannot be
    split by a context switch because it runs inside one `BEGIN IMMEDIATE` transaction.

    Rows are per worker rather than one counter per machine for the same reason `workernode` is a
    registry rather than a count: a worker killed with SIGKILL holds units nobody will ever give
    back, and a per-worker row is a unit the reclamation pass can take back the moment the registry
    says its holder is dead. `max_concurrent` is the machine's ceiling mirrored at reserve time so
    a reader of the table can see the cap the sum was measured against without a second join.
    """

    __tablename__ = "slotreserve"
    server_id: int = Field(primary_key=True)
    worker_id: str = Field(primary_key=True)
    count: int = 0
    max_concurrent: int = 0
    updated_at: float = 0.0


class CacheEpoch(SQLModel, table=True):
    """How many times a write has changed what admission answers (#839). One row, always.

    #630's read-set cache is invalidated by the write hook in `proxy/admission_cache.py`, and that hook
    can only see the process it runs in: a second worker kept its cached fleet until it ran such a
    write itself or restarted, because there was no shared state to tell it otherwise and #630 ruled no
    clock. This row is that shared state. A write to a watched table bumps it **inside its own
    transaction**, so the bump becomes visible to every other worker at the same instant the write does
    and never before — and a transaction that rolls back takes its bump with it.

    A single integer rather than one entry per watched table: the reader only asks "has anything I
    cached stopped being true", and the answer is the same for all four caches. It is also why the bound
    is flat in worker count — N workers read one row, they do not notify each other.

    Not a `Setting` row, for the same reason #247's epoch beside it is not: `reset_runtime_settings()`
    deletes every `Setting` row, and an accidental reset must not silently restore a cache nobody has
    invalidated since.
    """

    __tablename__ = "cacheepoch"
    id: int = Field(default=1, primary_key=True)
    epoch: int = 0
    updated_at: datetime = Field(default_factory=utcnow)


class SettingEpoch(SQLModel, table=True):
    """How many times a write has changed this instance's settings (#1176 stage 2). One row, always.

    #985 §1 measured the bound this replaces: a saved setting or credential took effect only in the
    worker that handled the write, because every write door in `settings_runtime` moves *this*
    process's cached `Settings` instance and no other process has a way to learn about it. This row is
    that way. A write to `setting` bumps it **inside its own transaction** — see
    `settings_epoch.py`, which is #839's mechanism applied to settings — so the bump is visible exactly
    where the write is and never before, and a rolled-back transaction takes its bump with it.

    A single integer, not one entry per setting: a reload re-reads the whole document anyway, and the
    question a worker asks is "has anything I applied stopped being true", not "which key moved". It is
    also why the bound is flat in worker count — N workers read one row on their own tick rather than
    notifying each other.

    Not a `Setting` row, for the same reason #247's and #839's epochs beside it are not:
    `reset_runtime_settings()` deletes every `Setting` row, and the stamp that says that happened has
    to survive the act it is stamping.
    """

    __tablename__ = "settingsepoch"
    id: int = Field(default=1, primary_key=True)
    epoch: int = 0
    updated_at: datetime = Field(default_factory=utcnow)


class PendingSignup(SQLModel, table=True):
    """Signup without an invite code (§10.4): a request an admin approves on the Users page."""

    __tablename__ = "pending_signup"
    id: int | None = Field(default=None, primary_key=True)
    username: str = Field(index=True)
    email: str | None = None  # captured at signup so it survives admin approval
    password_hash: str = Field(repr=False)
    requested_at: datetime = Field(default_factory=utcnow)
