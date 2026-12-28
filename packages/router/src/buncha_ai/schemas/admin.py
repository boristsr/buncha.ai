"""Admin API schemas (§10.2)."""
from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal, overload

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    EmailStr,
    Field,
    field_validator,
    model_validator,
)

from ..account_rules import password_error, username_error
from ..models import (
    ConnectMode,
    KeyPriority,
    ModelAccessMode,
    ModelStatus,
    NodeType,
    ServerModelSource,
    ServerStatus,
    ShareScope,
    VirtualStrategy,
)
from ..names import MAX_NAME_LEN, SLUG_HINT, is_slug
from ..security import MIN_PASSWORD_LEN
from ..settings_runtime import (
    NOTIFY_URL_MAX_CHARS,
    SECRET_VALUE_MAX_CHARS,
    is_mask_sentinel,
)
from ..storage_range import SQLITE_INT_MAX, SQLITE_INT_MIN

#: An integer a body may name, bounded to what the storage can hold (#778). These are row ids and
#: id-shaped counts: a value outside SQLite's 64-bit range names no row, but until this bound it was
#: accepted, reached the driver, and came back as `500 Internal Server Error` rather than as a refusal
#: naming the field. Bounding is not new on this surface — `max_concurrent`, `max_uses` and
#: `expires_in_days` beside them already carry theirs, and answer `422` — these were the fields nobody
#: bounded. The path door gets the same range from `admin/row_id.py` (#776).
RowIdBody = Annotated[int, Field(ge=SQLITE_INT_MIN, le=SQLITE_INT_MAX)]


#: The highest `max_concurrent` a server row may name (#995).
#:
#: The bound was 64, chosen when every engine this router met was a self-hosted GPU box, and it turned
#: out to be a wall for the one deployment shape that wants a *real* number: a metered cloud provider.
#: DeepSeek answers ~2500 at once, an OpenAI or Azure tier reaches the same order, and an operator who
#: types the provider's published concurrency wants the router to stop at it rather than collect the
#: 429s above it. Under the old bound their only options were 64 — a quarter of the machine — and 0,
#: which #697 ruled means "no ceiling at all, the provider's limit is the engine's business". Both are
#: wrong for that operator, and the second is the router refusing to count when the operator asked it to.
#:
#: 4096, then: above the providers named above with room for a tier bump, and still a number a human
#: can sanity-check in a config file. It is a *bound*, not a target, and what it protects is file
#: descriptors rather than memory. `proxy/transport.py::upstream_limits` derives the outbound pool from
#: this field (`max_concurrent + PROBE_HEADROOM`), so a server at 2500 wants ~2508 outbound sockets plus
#: one inbound socket per request in flight — a router at that scale needs its `LimitNOFILE` raised well
#: past the common 1024 default, and `docs/admin-api.md` says so beside the number. Nothing
#: pre-allocates by this value: no queue depth, semaphore, or array is sized from it (the per-machine
#: waiting cap #409 removed was the last thing that multiplied it), so raising it costs nothing until the
#: traffic arrives.
#:
#: `0` stays a legal value and stays unlimited (#697). Someone who genuinely wants no ceiling still has
#: that answer; what 4096 adds is the middle.
MAX_CONCURRENT_CEILING = 4096


def _slug_field(v: str) -> str:
    """Strip and enforce the namespace slug charset (server name / username / profile name).

    Enforced here so the REST API cannot bypass it the way the web forms' client-side
    `pattern` could be bypassed; the same `SLUG_HINT` text surfaces in a 422 detail.
    """
    v = v.strip()
    if not is_slug(v):
        raise ValueError(SLUG_HINT)
    return v


def _selection_field(v: list[str]) -> list[str]:
    """Normalize a model-selection list (#99): strip ids, drop empties, dedupe preserving order."""
    seen: list[str] = []
    for raw in v:
        mid = str(raw).strip()
        if mid and mid not in seen:
            seen.append(mid)
    return seen


# Fields the server edit surface no longer accepts (#239). `protocols` used to be an operator/admin
# pin over what the engine speaks; the decision was to remove the pin rather than decide who wins
# between it and a re-probe, because the conflict *was* the bug — "Refresh models" silently replaced
# a hand-set dialect. Discovery's fingerprint cycle is now the only writer.
#
# A body that still names the field is refused, not ignored: Pydantic drops unexpected keys, so
# `PATCH {"protocols": [...]}` would answer 200 with the server unchanged — reporting success for a
# write that did not happen, which is the shape #240 refuses. The message says what replaced it.
REMOVED_SERVER_FIELDS: dict[str, str] = {
    "protocols": (
        "wire protocols are what the engine's own probe reports (#192); nobody can set them (#239). "
        "Re-probe the engine with POST /admin/api/v1/servers/{server_id}/refresh, and read the "
        "`discovery_protocols` log line for the signals behind the answer"
    ),
    # #197 ships no per-route pin, exactly as #243's recorded decision and #248's rule require: a
    # hand-set verdict could only ever be overwritten by the next re-probe, and the recovery action for
    # a mis-probe is a re-probe. An assertion no probe can answer belongs in the capability overlay's
    # `declared` scope (#64), which outranks the probe there.
    "route_matrix": (
        "the route matrix is what the engine's own probe reports (#197); nobody can set it. "
        "Re-probe the engine with POST /admin/api/v1/servers/{server_id}/refresh, and read the "
        "`discovery_route_matrix` log line for the signals behind each verdict"
    ),
}


def reject_removed_server_fields(values: Any) -> Any:
    """`mode="before"` guard for the server create/update bodies — see ``REMOVED_SERVER_FIELDS``."""
    if isinstance(values, dict):
        named = sorted(field for field in REMOVED_SERVER_FIELDS if field in values)
        if named:
            raise ValueError(
                "; ".join(f"'{field}' is not editable: {REMOVED_SERVER_FIELDS[field]}" for field in named)
            )
    return values


def _email_blank_to_none(v: Any) -> Any:
    """Map a blank / whitespace-only email to None before validation.

    Admin and REST treat email as optional and clients commonly post an empty string; a bare
    `EmailStr` would reject that, so we normalize it to None first.
    """
    if isinstance(v, str) and not v.strip():
        return None
    return v


def _email_canonical(v: str | None) -> str | None:
    """Lowercase a validated email so uniqueness stays case-insensitive."""
    return v.lower() if isinstance(v, str) else v


# Pydantic-native email validation — the same `email-validator` library the web signup uses,
# syntax-only (the MX deliverability check lives in the request handlers, off the event loop).
# BeforeValidator maps a blank string to None; AfterValidator lowercases for case-insensitive
# uniqueness. Signup keeps its own path because it also needs the MX check and inline errors.
EmailField = Annotated[
    EmailStr | None,
    BeforeValidator(_email_blank_to_none),
    AfterValidator(_email_canonical),
]


class MeOut(BaseModel):
    id: int
    username: str
    email: str | None = None
    is_admin: bool


class TokenCreate(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    # #60: optional hard expiry — the token is rejected after this many days (None = never).
    expires_in_days: int | None = Field(default=None, ge=1, le=3650)
    # #822: a `user_id` that is not the caller's own is refused 403 on every surface — an admin never
    # holds a credential that speaks as another account. The field stays so a client still sending it
    # (the pre-#822 operator recipe) gets the rule's sentence rather than a silent ignore; the only
    # value accepted is the caller's own id, which is the ordinary mint.
    user_id: RowIdBody | None = None


class TokenOut(BaseModel):
    id: int
    name: str
    # #822: whose credential this is. An ordinary account's list answers its own rows, so the owner
    # is always itself there; an administrator's list is every account's (#822's containment view),
    # and the owner column is what makes a leaked row stoppable — and attributable.
    owner_id: int
    owner_username: str | None = None
    created_at: datetime
    last_used_at: datetime | None = None
    created_by: int | None = None
    created_by_username: str | None = None
    expires_at: datetime | None = None
    expired: bool = False  # convenience: expires_at present and in the past


class TokenCreated(TokenOut):
    token: str  # full secret, returned once


class InviteCreate(BaseModel):
    name: str = Field(default="", max_length=120)
    max_uses: int = Field(default=1, ge=1, le=1000)
    expires_in_days: int = Field(default=7, ge=1, le=365)


class InviteOut(BaseModel):
    code: str
    name: str = ""
    max_uses: int
    use_count: int
    expires_at: datetime
    created_at: datetime
    used_by: int | None = None
    used_by_usernames: list[str] = []


class ShareWindowBody(BaseModel):
    """One recurring weekly sharing window (#693), stated in UTC and evaluated at admission.

    `days` are weekday numbers with **Monday = 0** (the same numbering `datetime.weekday()` uses, and
    the one the config document writes), `start`/`end` are 24-hour `HH:MM` times of a UTC day, and `end`
    is exclusive. `end <= start` wraps past UTC midnight, so nights are storable as `22:00`–`02:00`;
    `start == end` is that wrap undiminished, i.e. twenty-four hours.

    The shape is validated by `share_windows`, which is also where the read rules live (an empty
    schedule means *always shared*, and the union of two windows is what a narrowing test compares).
    A whole-day window is `00:00`–`00:00` rather than `00:00`–`24:00`, because `24:00` is not a time.
    """

    days: list[int]
    start: str
    end: str


class ServerCreate(BaseModel):
    # #207: optional. Omitted, None, or blank/whitespace means "give me a generated
    # `<Verb>-<Creature>` name" (see `names.suggested_server_name`); the old literal `"server"`
    # fallback collided on the second registration. A supplied name is still slug-validated.
    name: str | None = Field(default=None, max_length=MAX_NAME_LEN)
    connect_mode: ConnectMode = ConnectMode.tunnel
    engine_url: str = "http://127.0.0.1:8000"
    # #697: **0 means unlimited** — the router puts no ceiling on this machine and admits as many
    # requests as it answers for. Most providers have their own limit (deepseek answers 2500 at
    # once); that limit is the engine's fact and the router leaves it to the engine rather than
    # emulating it. The default stays 1 (#145), because a self-hosted engine usually wants one.
    max_concurrent: int = Field(default=1, ge=0, le=MAX_CONCURRENT_CEILING)
    node_type: NodeType = NodeType.auto
    share_scope: ShareScope = ShareScope.owner
    # #693: WHEN the scope is in force. Absent or `[]` is "no schedule" — shared whenever `share_scope`
    # allows — so a create that says nothing about windows behaves exactly as a create did before this
    # field. Times are UTC on the wire; the settings page states them in the owner's own clock and
    # converts on submit (`share_windows.shift_to_utc`).
    share_windows: list[ShareWindowBody] | None = None
    # Manual on/off switch (#33) at creation (#61): default True; pass False to register a
    # server that is present but not yet routable (e.g. staged before its agent connects).
    enabled: bool = True
    # Model availability control (#99) at creation: default blocklist with an empty selection
    # = every discovered model available (the historical behaviour).
    model_access_mode: ModelAccessMode = ModelAccessMode.blocklist
    model_selection: list[str] = Field(default_factory=list)
    # Single-model mode (#98) at creation: default False. True restricts this server's
    # concurrent slots to one model at a time (see ServerUpdate for the queue semantics).
    # Omitting the field lets discovery infer it once at the first fingerprint (#255): inference
    # only ever turns the flag ON, never off. Naming it here — either value — is a human choice
    # and stamps the field as owned, so no later fingerprint touches it.
    single_model_mode: bool = False
    # Conversation residency enforcement (#439) at creation: default False, and False stays until an
    # operator turns it on for this machine. Unlike `single_model_mode` nothing is ever inferred
    # here — residency is a decision about what this fleet is willing to make a caller wait for,
    # and #438 measured that the answer differs by machine rather than by engine family.
    residency_enabled: bool = False
    # Stream-and-reassemble lever (#434, rulings 23210 / 23215) at creation: omit it and the engine
    # family's statement decides — on for a family a probe has measured that its streamed answer
    # reassembles into the body a non-streaming caller asked for, off for a family nobody has measured.
    # Naming either boolean here is the operator's override in that direction whatever the family says,
    # and nothing is inferred later, so there is no ownership stamp to set (#255's stamp exists because
    # `single_model_mode` has an inference to retire).
    stream_to_upstream: bool | None = None
    # Nested-router override (#139) at creation: default False. When discovery fingerprints this
    # server's engine_url as *another LLM router*, the server is refused (models tombstoned,
    # status held degraded, health backoff growing); True is the explicit opt-in that makes the
    # nesting a deliberate, routed configuration instead (see ServerUpdate for the flip trigger).
    allow_nested_router: bool = False
    # The upstream engine's API key, encrypted at rest (§11). **Either connect mode** (#429): direct
    # mode the router presents it to the engine, tunnel mode the router attaches it to the request and
    # the agent relays it to the local engine, so the agent is never given the key and never stores it.
    # Reading this as direct-only is what sends people to put the engine key in the agent's environment,
    # which is the one thing a tunnel host is supposed to avoid.
    upstream_api_key: str | None = None
    # A human-readable label (#207): free text, never a slug, never unique, never an id. `name`
    # above stays the public-id prefix. Blank means no label.
    display_name: str | None = Field(default=None, max_length=120)

    @model_validator(mode="before")
    @classmethod
    def _no_removed_fields(cls, values: Any) -> Any:
        # #239: `protocols` used to be settable here as an initial pin; it is refused now rather
        # than accepted and ignored, so a client cannot be told a dialect was pinned.
        return reject_removed_server_fields(values)

    @field_validator("display_name")
    @classmethod
    def _label(cls, v: str | None) -> str | None:
        # #207: a label is free text (spaces, punctuation, any casing), so unlike `name` it is not
        # slug-checked. Whitespace-only means "no label" — the row keeps None and renders the slug.
        if v is None:
            return None
        return v.strip() or None

    @field_validator("name")
    @classmethod
    def _slug(cls, v: str | None) -> str | None:
        # #207: blank means "generate one" and stays None for the route to resolve; anything the
        # caller supplies is slug-validated here, so the REST path cannot bypass the charset the
        # web form's client-side `pattern` enforces.
        if v is None or not v.strip():
            return None
        return _slug_field(v)

    @field_validator("model_selection")
    @classmethod
    def _clean_selection(cls, v: list[str]) -> list[str]:
        return _selection_field(v)


class ServerOut(BaseModel):
    id: int
    name: str
    # The operator's free-text label (#207), or None when they set none. Addressing — public model
    # ids, sharing, routing, log attribution — always uses `name`; nothing reads this field for a
    # lookup, so it is safe to change at any time without breaking a client config.
    display_name: str | None = None
    connect_mode: ConnectMode
    engine_url: str
    status: ServerStatus
    node_type: NodeType
    max_concurrent: int
    share_scope: ShareScope
    # #693: the weekly schedule that says WHEN `share_scope` is in force, in the same UTC shape the API
    # takes. An empty list is "no schedule" = shared whenever the scope allows, and it is what every
    # server that has never had a window answers; `share_windows_now` is the same question already
    # answered for this instant, so a caller does not reimplement the window arithmetic to learn whether
    # the machine it is looking at is shareable right now.
    share_windows: list[ShareWindowBody] = Field(default_factory=list)
    share_windows_now: bool = True
    created_at: datetime
    last_seen_at: datetime | None = None
    online: bool = False  # live tunnel connection present (§4)
    enabled: bool = True  # manual on/off switch (#33); disabled servers are never routed to
    deleted: bool = False  # soft-deleted tombstone (§16.8)
    # Engine fingerprint (#87): detected engine family and its reported version, once discovery
    # has probed the endpoint. None until the first successful probe.
    engine_type: str | None = None
    engine_version: str | None = None
    # Plain HTTP to a public engine (#284): true on a `direct` row whose URL is not `https` and whose
    # host resolved outside the private/loopback tier, so its prompts, answers and engine key travel
    # unencrypted. A warning state, not a fault: the row still routes. Tunnel rows are always false —
    # their `engine_url` is dialed locally by the agent (#283) — and so is a loopback or LAN engine,
    # which is the shape this router terminates TLS for. Read-only: it is the save-time guard's
    # verdict, recomputed whenever `engine_url` changes, and never an input field.
    insecure_transport: bool = False
    # Whether the account that owns this server may route at all (#292): false when that account is
    # deactivated or deleted, which takes the row out of candidacy even though nothing about the row
    # itself changed — `enabled` stays whatever its owner set. `routable` is false for such a server,
    # and this field is why: without it a caller polling after a create would see an enabled, online,
    # model-bearing row that answers 403 `owner_disabled`, with nothing to say whose state to fix.
    # Read-only, like `insecure_transport`: the owner's account state is not set through this API.
    # Required rather than defaulted: a response that never looked at the account must not claim it
    # is live.
    owner_active: bool
    # Which policy took this row out of rotation, or None when a person did. Two values:
    # `private_engine_urls` — the `allow_private_engine_urls` switch went off and this row's
    # `engine_url` resolves to a private or loopback address (#277) — and `engine_address`, the host
    # stored in `engine_url` resolved on the health cycle to somewhere the guard has never permitted,
    # the always-blocked metadata set or the private tier while the switch is off (#289). `enabled:
    # false` alone cannot tell an operator who turned it off from who merely cannot put it back, and
    # the three have different fixes: a switch-disabled row returns when the switch goes back on, a
    # moved-address row returns only when its owner re-enables it after re-pointing the URL, and a
    # hand-disabled one only when its owner switches it. Read-only like `owner_active`: nothing is set
    # through this field, and a row written before #277 has no guard verdict.
    disabled_by_guard: str | None = None
    # The sentence the guard above produced, naming the address it saw (#289):
    # `resolves to a blocked address (169.254.169.254)`. Recorded when the row moved, never looked up
    # again at read time, so a page or a script cannot show an address the resolver has since changed.
    # None beside a marker only on rows written before #289. Read-only, like the field above.
    guard_reason: str | None = None
    # Confirm-routable signal (#61): *available* models on this server (counted after the #99
    # availability mode), and whether it can currently serve at least one of them
    # (enabled + live + has models + not deleted + owner account live, #292).
    model_count: int = 0
    routable: bool = False
    # Why the field above is false, and None when it is true (#934). One code — the first rule the request
    # path would decline this machine on — because #61's `routable` is a conjunction of five facts and a row
    # reporting only the conjunction sent operators looking at the wrong half: server 1 read `status:
    # online`, `online: true`, `model_count: 1`, `routable: false` with `guard_reason: null`, and the switch
    # had been off since 2026-11-24. `owner_parked` / `disabled` / `degraded` / `link_down` are eligibility's
    # four gates in the order it checks them; `deleted` and `no_available_model` are the row's own two.
    # Read-only, like `owner_active`. Read it beside the fields it summarises rather than instead of them:
    # it names the first fault, and a row can hold more than one.
    routable_reason: str | None = None
    # Per-server model availability control (#99): mode + the selected *bare* engine ids.
    model_access_mode: ModelAccessMode = ModelAccessMode.blocklist
    model_selection: list[str] = Field(default_factory=list)
    # Single-model mode (#98): True = this server only runs concurrent requests for one
    # model at a time; other-model requests queue until the served model drains.
    single_model_mode: bool = False
    # How the flag above came to be what it is (#255): `single_model_inferred` is true when a
    # fingerprint cycle last decided it (and the value is not a human's), and
    # `single_model_evidence` is the plain sentence naming that verdict's evidence — present
    # even when the verdict left the flag off, so "nothing was inferred" reads as a stated
    # absence rather than a failed inference.
    single_model_inferred: bool = False
    single_model_evidence: str | None = None
    # Conversation residency enforcement (#439): True means a conversation at or above
    # `conv_residency_floor_chars` keeps this server's (server, model) pair for its protection
    # horizon, and an arrival from another conversation waits out the rest of that horizon before it
    # may take a slot. Consulted only when `conv_residency_enabled` is on as well, so a row can read
    # True while the fleet-wide handbrake keeps every hold off. Per-server because the economics are
    # per-machine and measured so (#438): one engine retains no prefix, so a hold defends nothing.
    residency_enabled: bool = False
    # Stream-and-reassemble lever (#434): the operator's override, or None when they have set none and
    # the engine family's statement decides. `stream_to_upstream_effective` is what the router will
    # actually do for a non-streamed request here — the override when there is one, otherwise the family's
    # default — and `stream_to_upstream_reason` says whose verdict that was, because a lever whose default
    # comes from a probe nobody can see reads like a bug (#255's rule, applied to a three-valued flag).
    stream_to_upstream: bool | None = None
    stream_to_upstream_effective: bool = False
    stream_to_upstream_reason: str | None = None
    # Nested-router override (#139): engine_type == "llm_router" with this flag False means
    # discovery is *refusing* the server (model_count 0, status held degraded); True is the
    # explicit opt-in, and the nested ids are recorded and routed exactly as advertised.
    allow_nested_router: bool = False
    # The same verdict stated as an outcome rather than as two inputs (#296): `refused` when the
    # fingerprint found another buncha.ai and the gate above is off, `allowed` when it found one
    # and the gate is on, and **None when the endpoint has never been fingerprinted** — absence is
    # not "fine", the way an empty `protocols` list is not "OpenAI only". Derived from the row, so
    # it cannot disagree with `engine_type` or `allow_nested_router`, and read-only: the gate is the
    # only thing anyone sets. A scripted fleet learns a row is inert from the create response
    # instead of polling `GET /servers/{id}` three minutes later for the card's tag.
    nested_router: str | None = None
    # Wire protocols this server answers (#192), as *reported* — what a probe has recorded, and
    # nothing more. An empty list means the engine has never been protocol-probed (#239): a reader
    # must be able to tell "nobody has asked" from "we asked and it only speaks OpenAI". Routing is
    # same-protocol pass-through and does fall back to OpenAI for such a server, so this field is
    # not the routing rule; "anthropic" appears once /v1/messages is confirmed mounted on the same
    # origin. Discovery is the only writer (`POST /servers/{id}/refresh` forces one) — there is no
    # pin to set here (#239).
    protocols: list[str] = Field(default_factory=list)
    # The capability matrix's route dimension (#197): which of the router's *other* routed surfaces
    # this origin mounts, one verdict per route — `supported`, `unsupported`, `unmeasured`. An empty
    # map means the battery has never run here, which is unknown rather than "supports nothing"
    # (#239's rule carried onto the new dimension). `route_matrix_evidence` names the signals behind
    # each verdict so a caller can read how it was reached without shell access, `route_matrix_sources`
    # says who reached it — the engine's own answer or this router's shipped support matrix (#329) —
    # `route_matrix_probed_at` says when the battery last ran, and `route_matrix_authenticated` says
    # whether it ran with the engine key — the two qualifiers comment 4925's live evidence demands, since
    # an unkeyed battery reads a keyed engine's mounted routes as auth refusals and under-reports them.
    # #319 answers what that flag used to gate: it is provenance for whoever reads the map, not a trust
    # condition on dispatch — an engine the router reaches with no key is the engine it routes to, so an
    # unkeyed battery's proven absence stops a spend too. Read-only like
    # `protocols`: discovery's fingerprint cycle is the only writer, and naming `route_matrix` on a
    # create or edit body is a 422 rather than a silent 200.
    route_matrix: dict[str, str] = Field(default_factory=dict)
    route_matrix_evidence: dict[str, list[str]] = Field(default_factory=dict)
    # #329: who decided each of the verdicts above, one entry per reported route — `origin-answer` for
    # what the engine itself replied to, `known-by-version` for what the support matrix shipped with this
    # router says about the engine's family and version. Same key set as `route_matrix`, so a caller
    # reading the two never has to guess about a route missing from one. This is also the field that says
    # what a verdict is worth to routing (#330): both of those sources take their host out of candidacy
    # for a surface, a `native-read` inference does not (#317's tier rule, kept).
    route_matrix_sources: dict[str, str] = Field(default_factory=dict)
    route_matrix_probed_at: str | None = None
    route_matrix_authenticated: bool | None = None


class ServerCreated(ServerOut):
    tunnel_token: str | None = None  # shown once
    docker_command: str | None = None  # shown once (tunnel mode)
    # #1004: `docker_command`'s ROUTER_URL came from the request's Host rather than public_url.
    router_url_from_request: bool = False
    router_url_warning: str | None = None


class ServerUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=MAX_NAME_LEN)
    engine_url: str | None = None
    # `0` is accepted and means unlimited (see ServerCreate, #697); `None` leaves the row alone.
    max_concurrent: int | None = Field(default=None, ge=0, le=MAX_CONCURRENT_CEILING)
    node_type: NodeType | None = None
    share_scope: ShareScope | None = None
    # Manual enable/disable toggle (#33): None leaves it unchanged, True/False sets it.
    enabled: bool | None = None
    # share_scope == specific: replace the grant list (§10.3). On a server the actor does
    # not own these fields may only narrow sharing (#141): tightening share_scope or
    # dropping grantees is accepted, any widening is rejected with 403.
    share_user_ids: list[RowIdBody] | None = None
    # #693: the sharing schedule, replaced whole (`[]` clears it back to "no schedule"). On a foreign
    # server this is #141 material like the two fields above: accepted only when every minute it shares
    # was already shared, refused 403 otherwise, and the comparison is on minutes rather than on window
    # lists, which is what makes an overlapping pair judge correctly.
    share_windows: list[ShareWindowBody] | None = None
    # Model availability control (#99): None leaves each unchanged. Setting model_access_mode
    # switches the mode (blocklist / allowlist / disabled); setting model_selection REPLACES
    # the selected bare engine ids ([] clears the selection). Selection ids are the bare ids
    # as the engine advertises them (public ids carry the `<server>/` prefix).
    model_access_mode: ModelAccessMode | None = None
    model_selection: list[str] | None = None
    # Single-model mode (#98): None leaves it unchanged, True/False sets it. True =
    # concurrent requests on this server may only target the same model: while model X
    # is served only X is admitted (same-model requests may pile up), requests for
    # another model queue until X's in-flight requests have all drained, then the next
    # admission follows the router's request-order priority (no priority reordering).
    single_model_mode: bool | None = None
    # Conversation residency enforcement (#439): None leaves it unchanged, True/False sets it. True
    # makes a conversation at or above `conv_residency_floor_chars` hold this server's (server,
    # model) pair for its protection horizon, holding an arriving request from another conversation
    # out of a slot for the remainder of that horizon and no longer than `conv_residency_hold_cap_s`.
    # Takes effect only while the fleet-wide `conv_residency_enabled` is on too. Read-modify-write
    # round trips that echo the current value are not edits, exactly as #243 established for
    # `single_model_mode`, so a UI save that changes nothing changes nothing.
    residency_enabled: bool | None = None
    # Stream-and-reassemble lever (#434, rulings 23210 / 23215): absent leaves it unchanged, `true`/`false`
    # sets the operator's override, and `"default"` hands the decision back to the engine family's
    # statement — the third state the column holds, which two booleans cannot express. The lever makes a
    # non-streamed caller's request go upstream as `stream: true` and come back reassembled, so it changes
    # what the engine is asked to do; a non-owner may turn it off and not on (`reduction_refusal`).
    stream_to_upstream: bool | Literal["default"] | None = None
    # Nested-router override (#139): None leaves it unchanged, True/False sets it. Flipping it
    # re-runs a direct-mode discovery cycle with a forced re-probe in either direction: True
    # makes an explicitly-nested server routable immediately, False reinstates the refusal
    # (models tombstoned, failed-probe backoff resumes). Tunnel servers re-evaluate on their
    # next discovery cycle (§4.5).
    allow_nested_router: bool | None = None
    # Upstream engine API key: None leaves it unchanged, "" clears it, a non-empty
    # value replaces it (encrypted at rest). Applies to direct and tunnel servers.
    upstream_api_key: str | None = None
    # Human-readable label (#207): None leaves it unchanged, "" clears it back to no label
    # (surfaces then render the slug), a non-empty value replaces it. Free text — never a slug,
    # never unique, and never part of a public model id: renaming the label changes nothing about
    # how this server's models are addressed or how its existing log rows resolve.
    display_name: str | None = Field(default=None, max_length=120)

    @model_validator(mode="before")
    @classmethod
    def _no_removed_fields(cls, values: Any) -> Any:
        # #239: `protocols` is refused rather than quietly ignored — see REMOVED_SERVER_FIELDS.
        return reject_removed_server_fields(values)

    @field_validator("display_name")
    @classmethod
    def _label(cls, v: str | None) -> str | None:
        # Unlike ServerCreate, "" must survive as "" here: on a PATCH it is the instruction to
        # clear the label, while None means "I did not touch this field".
        return None if v is None else v.strip()

    @field_validator("model_selection")
    @classmethod
    def _clean_selection(cls, v: list[str] | None) -> list[str] | None:
        return None if v is None else _selection_field(v)


class ServerEditOut(BaseModel):
    """One recorded administrator edit of a server (#243 D): who, when, and what changed.

    `changes` is a list of short sentences written for the server's owner, not for a parser —
    "max concurrent 8 to 3", "hid 2 model(s): llama-3-8b, qwen-2-7b". `actor_name` is the username
    the actor had *at that moment*, copied into the audit row so a later rename or account deletion
    cannot rewrite the record. `source` is the surface the write arrived on (#285) — `rest`, `web`
    or `config_import` — and `None` for rows written before the ledger recorded one. Nothing here is
    a secret: no engine URL credential, no tunnel token.
    """

    id: int
    actor_name: str
    at: datetime
    changes: list[str]
    source: str | None = None


class BenchmarkRequest(BaseModel):
    """What a benchmark call names: the one model to measure on this server (#413).

    One model per call, deliberately, rather than a fleet sweep. A benchmark press takes a machine's
    only slot, and on a `single_model_mode` engine asking for a model that is not resident *is* the
    eviction #344 exists to price — so the operation that spends someone's GPU minutes is the one
    operation the caller has to be explicit about, and a loop that sweeps a fleet should be written by
    someone who can see what each press costs. The job's shape (prompt and output size) is the
    router's, not the caller's: a benchmark is only comparable across machines if every machine is
    asked the same question, and that is what #411's calibration needs.
    """

    model: str = Field(
        description="The model to measure, as this server advertises it (its bare engine id). "
                    "Must be a model this server serves, or the call is refused 422 — benchmarking a "
                    "name the engine does not have would measure nothing and say it measured something.",
    )


class BenchmarkOut(BaseModel):
    """One on-demand benchmark of one (server, model) pair (#413).

    Every duration is a whole round trip measured against this server, so a `null` means that attempt
    did not happen or did not answer — never a fast one (#66). The three together are what the figures
    mean on their own: *first answer* is the fixed prompt asked once (it pays any load and a cold
    prefix), *resident answer* is the same request asked again immediately (it pays neither), and
    *generate* is that prompt asked for the fixed output size. So `discarded_prefill_ms` is the first
    minus the second — the prefill cache a hand-over throws away, which is the term #381's lease
    ceiling has never had a measurement for — and `decode_tps` is the third minus the second over the
    tokens the engine reports.

    `observed_load_ms` is this pair's median load time from live traffic at the moment of the run, and
    it is **not** the same kind of number as the measured ones: a benchmark runs with nothing waiting,
    while traffic's figures are all about contention. Both are returned so a caller can see the
    disagreement rather than have it averaged away. `start_state` is what the router believed about
    this pair immediately beforehand (#397's vocabulary), which is what decides whether *first answer*
    includes a model load at all. `ok` is the whole run, not one attempt.

    `id` is the stored row's identity and `requested_by` is the account that asked. Both are in the
    response rather than only in the database because a press is history, not a side effect: a caller
    scripting a sweep needs the handle a later read can follow, and a measurement of somebody's GPU time
    that does not say who asked for it is the anonymous work #413 deliberately is not.
    """

    id: int
    requested_by: int | None = None
    server_id: int
    model_id: str
    at: datetime
    ok: bool
    status: int | None = None
    note: str = ""
    prompt_chars: int
    output_tokens: int
    start_state: str | None = None
    observed_load_ms: int | None = None
    first_answer_ms: int | None = None
    resident_answer_ms: int | None = None
    generate_ms: int | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    discarded_prefill_ms: int | None = None
    prefill_ms_per_kchar: float | None = None
    decode_ms: int | None = None
    decode_tps: float | None = None


class ServerModelAvailabilityOut(BaseModel):
    """One discovered model of a server, flagged with its #99 availability under the mode."""

    model_id: str  # bare engine id (what the selection lists use)
    public_id: str  # "<server>/<model_id>" — the exact id a client sends to /v1
    status: ModelStatus
    available: bool  # routable under the server's mode + selection right now
    # Who made this row (#523): `advertised` is the engine's own `GET /v1/models` answer, `inferred`
    # is a detected family's reading of an endpoint the engine does publish. An operator deciding how
    # to fix a wrong catalog needs to know which one they are looking at — the fix for an inferred id
    # is to give the engine a model list, and the fix for an advertised one is on the engine.
    source: ServerModelSource


class ModelCatalogOut(BaseModel):
    """A concrete model the router can route to, on a server the caller may manage (#62)."""

    public_id: str  # "<server>/<model_id>" — the exact id to send to /v1
    server_id: int
    server: str
    model_id: str  # bare engine id (no server prefix)
    status: str
    context_length: int | None = None  # effective: declared > engine-read > absent (#1071)
    declared_context_length: int | None = None
    # Normalized engine capability flags (#85): a present key means the engine reported it, an
    # absent key means "unknown". Empty when the engine exposes nothing.
    capabilities: dict[str, bool] = {}
    # What the operator declared over the engine's answer (#64). This layer is authoritative:
    # precedence is declared > per-door observation > the layer above, and a declared `false`
    # excludes a candidate while an absent key only ranks it last. Kept separate from
    # `capabilities` so a reader can tell who said what — an engine that reports nothing (oMLX)
    # leaves `capabilities` empty while a declared tag still says the model embeds.
    declared_capabilities: dict[str, bool] = {}
    # What a fingerprint cycle showed about a single wire (#64), keyed by protocol name. Reported
    # apart because these facts are door-scoped: a door that demonstrably cannot embed says nothing
    # about the model, nor about the other door.
    protocol_capabilities: dict[str, dict[str, bool]] = {}
    # The map routing would act on for the `protocol` field below: declared > that door's
    # observation > engine floor. This is what the catalog's `capabilities=` filter matches, so a
    # search for a capability and a request needing it are answered from the same view.
    effective_capabilities: dict[str, bool] = {}
    # The door the caller searched on, echoed back (None = the door-independent view).
    protocol: str | None = None
    engine_type: str | None = None  # detected engine family of the hosting server (#87)
    # Speed (#86): tokens/sec over a recent window for this model on this server, from served
    # requests. A rate is None when too few samples produced it (see `samples` / per-metric counts);
    # `ewma_tps` is the server's live smoothed rate. `window` is the look-back the rates cover.
    # Prefill's numerator is the uncached prompt (#486) — `prompt_tokens` less what the engine served
    # from its own prefix cache — so `prefill_samples` counts only the requests that had something to
    # compute, and a row whose engine reports no cached count at all is measured on the whole prompt.
    prefill_tps: float | None = None
    decode_tps: float | None = None
    output_tps: float | None = None
    ewma_tps: float | None = None
    samples: int = 0
    prefill_samples: int = 0
    decode_samples: int = 0
    output_samples: int = 0
    window: str = "24h"
    # Whose server this model sits on, for the caller (#435). The catalog is the administrative view, so
    # it never lists a server shared to the caller at all; what it does list, an administrator sees across
    # the whole fleet. This flag is what separates "my machine" from "somebody else's machine I may edit
    # because I am an admin" on those rows — the same distinction the price and params rows carry, and the
    # one a capability overlay or a generation default written on a foreign row has to be honest about.
    owned_by_caller: bool


class ModelCapacityServer(BaseModel):
    """One live server contributing its concurrency to a model (#83)."""

    server_id: int
    server: str
    max_concurrent: int


class ModelCapacityOut(BaseModel):
    """How much concurrency the router can back for one model (#83).

    ``capacity`` is the sum of ``max_concurrent`` across the live, enabled servers that currently
    offer the model; ``servers`` lists each contributor so a client can see where the number comes
    from. Tombstoned models and disabled or offline servers are excluded. A contributor whose cap
    is `0` — unlimited (#697) — makes the sum meaningless as a number, so ``capacity`` is then
    ``null`` and the contributor list says which machine it was.
    """

    model: str  # bare engine model id
    capacity: int | None  # sum of max_concurrent; None when any contributor is unlimited (#697)
    servers: list[ModelCapacityServer]


class ServerConnectOut(BaseModel):
    """How to connect a server's agent, without rotating its shown-once tunnel token (#62)."""

    server_id: int
    name: str
    connect_mode: ConnectMode
    engine_url: str
    router_url: str  # the wss://…/tunnel URL the agent points at
    needs_agent: bool  # tunnel → True; direct → False (router connects directly)
    container_name: str
    docker_command: str | None = None  # tunnel: TUNNEL_TOKEN is a placeholder to paste
    note: str
    # #1004: router_url came from the request's Host rather than public_url.
    router_url_from_request: bool = False
    router_url_warning: str | None = None


class ServerRouteGapOut(BaseModel):
    """One upstream route this router currently refuses to send to this server (#924)."""

    path: str  # the *upstream* path the engine was asked for, e.g. /v1/audio/speech (#163)
    age_s: float  # monotonic seconds since the engine answered: this process's uptime, not wall time


class ServerRouteGapForgottenOut(BaseModel):
    """A gap this router stopped believing, with the reason (#234 Part 2)."""

    path: str
    reason: str  # the same words the attempt row's `gap_reason` carries: forgotten_*, route_answered


class ServerRouteGapsOut(BaseModel):
    """The live route-gap memory for one server: the routes the router will not ask it about (#924).

    Both lists describe **this process**. The memory is never written to disk, so a restart forgets the
    gaps and the reasons they were forgotten with them (#233, #234 Part 2) — which makes an empty `gaps`
    mean "nothing is being skipped right now", never "this engine mounts every route".
    """

    server_id: int
    name: str
    gaps: list[ServerRouteGapOut]
    forgotten: list[ServerRouteGapForgottenOut]


# The two doors have different contracts and one rule, so the rule is typed per door rather than widened
# to suit the looser one: `KeyCreate.priority` is required and never sees `None`, while
# `KeyUpdate.priority` carries the patch's "not mentioned" marker and must pass it through untouched.
# A single optional signature for both was what reddened `make typecheck` and `make tycheck` when #823
# factored the rule out (#907); the overload keeps each door honest without adding a branch to the create
# path or a `cast` that hides the fact the gate exists to report.
@overload
def _reject_keyless_tier(value: None) -> None: ...
@overload
def _reject_keyless_tier(value: KeyPriority) -> KeyPriority: ...
def _reject_keyless_tier(value: KeyPriority | None) -> KeyPriority | None:
    """#208's keyless tier is not a value a key row may hold, at either door that writes one.

    Shared because it is one rule: `KeyPriority` carries a fourth member so the model stays total over a
    row somebody set by hand, and every door that accepts the enum has to refuse that member — the mint
    form, the create schema, and the patch half #823 added when the tier became editable in place. The
    sentence is written once for the same reason: a client that read the refusal from one door and hits
    another should read the same reason (#745).
    """
    if value is KeyPriority.anonymous:
        raise ValueError(
            "'anonymous' is the keyless queue tier, not a key priority — nothing writes it onto a key."
            " A request with no credential is attributed by its auth_source, not by a priority."
        )
    return value


class KeyCreate(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    # `anonymous` is #208's keyless queue tier, not an entitlement a key can hold: it is refused in
    # the schema rather than stored, and the admin key form refuses it by the same rule so a crafted
    # form post cannot reach a path the `<select>` does not offer.
    priority: KeyPriority = KeyPriority.medium
    privacy_mode: bool = False
    # #342's per-key exception to `queue_per_key_depth`, named at minting for the keys that are known
    # heavy clients from the start. `None` inherits the router-wide number. Admin-only: a bound an
    # account can lift for its own keys is a bound that protects nothing, so a non-admin posting a
    # non-null value is refused rather than ignored — silence here would read as "stored" to a client
    # that just tried to name its own exception. `PATCH /{key_id}` carries the same rule for keys that
    # were minted before the exception existed, or before anyone knew they needed one.
    #
    # The upper end is the storage's, not a policy ceiling (#778). A depth beyond it cannot be stored at
    # all and used to answer 500; what a *sensible* maximum depth is has not been ruled, so this bound
    # refuses the impossible without inventing a number that would also refuse a legitimate key.
    waiting_bound: int | None = Field(default=None, ge=0, le=SQLITE_INT_MAX)

    @field_validator("priority")
    @classmethod
    def _reject_keyless_tier(cls, value: KeyPriority) -> KeyPriority:
        return _reject_keyless_tier(value)


class KeyUpdate(BaseModel):
    """What may change on a key after it is minted: its waiting-bound exception, its confinement, and
    (#823) its queue tier.

    **#748's ruling (2026-12-13) reversed #342's recorded property here, deliberately.** #342 (commit
    `27fa0cf`) held that a credential's entitlements — its queue tier, its privacy confinement — stay
    fixed at minting "because those decide who else is exposed to the key's traffic". What that cost was
    a real one: an owner who minted a key private and later wanted to share it had no way short of
    revoking and re-minting, which changes the key value every client holding it must update. So the
    confinement is editable now, and **the warning on the Keys page is the compensating control** — the
    private→shared change is made deliberately by the owner in their own admin session, and the page
    names what it does before it happens. There is no re-auth, no cooling-off and no notification to
    existing clients: that is what the ruling decided was sufficient, not an oversight.

    The 2026-12-14 revision fixed **who** may make the change: the confinement is **owner-only** — the
    key's owner writes it in both directions, and an administrator may not change another account's
    key. A confinement edited by anyone but its owner is edited by someone the setting does not bind.
    The waiting bound next to it did not move: it stays admin-only (#710).

    **The queue tier joined the editable set on #823** (2026-12-14's re-screen: a key's *attributes* are
    editable in place, its secret value is not). It is owner-only, for the reason the confinement is: the
    owner is the account whose other keys the tier is competing with, and an administrator editing it is
    editing a signal they do not have to live inside. The page writes it and this door writes it, because
    a permission that exists only behind a mouse is a permission a script cannot use, and the two doors
    would otherwise disagree about what an owner may do to their own credential.

    What is still fixed at minting is the available-models allowlist, which the maintainer parked as a
    future idea (#748, point 3) rather than rejected.

    An absent field changes nothing. `waiting_bound: null` clears the exception so the key inherits the
    router-wide number again; `privacy_mode` and `priority` have no cleared state — a key is either
    confined or shared, and always queues on some tier — so an explicit `null` in either is refused rather
    than guessed at.
    """

    # Same bounds as on minting, including the storage's upper end (#778).
    waiting_bound: int | None = Field(default=None, ge=0, le=SQLITE_INT_MAX)
    # #748: editable after minting. `None` means the field was not sent and the row keeps what it had;
    # a boolean is the new confinement. There is no third state — a key is either confined to its owner's
    # own servers or it is not.
    privacy_mode: bool | None = None
    # #823: the queue tier, editable after minting. `None` means the field was not sent and the row keeps
    # the tier it has. The type is the full enum — including `anonymous`, which this schema refuses —
    # because the enum is what the row holds and what `KeyOut` returns; refusing the keyless tier at the
    # validator is what keeps #208's rule in one place rather than a parallel type that can drift.
    priority: KeyPriority | None = None

    @field_validator("priority")
    @classmethod
    def _reject_keyless_tier(cls, value: KeyPriority | None) -> KeyPriority | None:
        return _reject_keyless_tier(value)


class KeyOut(BaseModel):
    id: int
    name: str
    key_prefix: str
    priority: KeyPriority
    privacy_mode: bool
    created_at: datetime
    revoked_at: datetime | None = None
    # Derived from the newest RequestLog row for this key (no stored column): the last time
    # the key authenticated a /v1 request. None when the key has never been used.
    last_used_at: datetime | None = None
    # #342: the exception named for this key, reported so an operator can see which keys are not under
    # the router-wide `queue_per_key_depth`. None means inherit, 0 means this key is never bounded.
    waiting_bound: int | None = None


class SnippetToolOut(BaseModel):
    """One ready-to-paste client config for a named tool (#123)."""

    id: str
    label: str
    note: str  # where the snippet belongs + tool-specific caveats
    snippet: str  # paste-ready text; references BUNCHA_AI_API_KEY, never the secret itself


class KeySnippetsOut(BaseModel):
    key_id: int
    key_name: str
    key_prefix: str  # display-only; the secret was shown once at creation (#64)
    revoked: bool  # revoked keys' snippets will not authenticate
    base_url: str  # public base the snippets call /v1 on (public_url setting, else request host)
    tools: list[SnippetToolOut]


class KeyCreated(KeyOut):
    key: str  # full secret, shown once


class KeyIdentify(BaseModel):
    """The pasted credential itself, whole (#793).

    No shape rule on the field, and that is the point: a value that is not a key must miss through
    the same path a key that is not the caller's does, and a validation refusal here would answer
    faster than the lookup and echo the input back — both things the ruling refused.
    """

    key: str


class KeyIdentified(BaseModel):
    """What a match answers: the key's name, and nothing of its value (#675's rule, kept)."""

    name: str


# --------------------------------------------------------------------------- routing blacklist (#691)
class BlacklistCreate(BaseModel):
    """One exclusion, of one server or of one owner — exactly one of the two, per the ruling.

    Both are ids, because the admin API is id-based throughout; the Profile page resolves the
    names a human types into these. `owner_id` excludes that account's whole fleet, present and
    future servers alike — the row names the owner, not a list of machines, so a server minted
    after the blacklist is covered without anyone extending it (#691 ruling, comment 23293).
    """

    server_id: RowIdBody | None = None
    owner_id: RowIdBody | None = None


class BlacklistEntryOut(BaseModel):
    """One of the caller's own exclusions, with the target's name resolved for display."""

    id: int
    kind: str  # "server" | "owner" — which of the two columns the row carries
    server_id: int | None = None
    server_name: str | None = None
    owner_id: int | None = None
    owner_name: str | None = None


# --------------------------------------------------------------------------- per-account notification channels (#683)
class NotifyChannelCreate(BaseModel):
    """One channel an account adds for itself (#683, ruled 27451).

    `target` and `token` mean different things per provider, and the schema says so rather than
    leaving it to the reader, because the distinction is a security one and a silent default would be
    a bug with a credential in it:

    * **Discord** — `target` is the webhook URL, and that URL **is** the credential (anyone who can
      read it can post to it). A `token` here means nothing, so it is refused rather than dropped: a
      caller who sent one believed a different shape and deserves to be told which field they got wrong.
    * **Gotify** — `target` is the base URL of the Gotify server (not secret) and `token` is the app
      token (secret). The token is required because a Gotify server that receives no token answers 401;
      accepting the row and silently delivering nothing is #390's lie, one door later.

    Length caps are the ones `settings_runtime` already enforces on the same two shapes, imported
    rather than copied so a page that raises one cannot leave the other behind.
    """

    provider: Literal["gotify", "discord"]
    label: str = Field(min_length=1, max_length=80)
    target: str = Field(min_length=1, max_length=NOTIFY_URL_MAX_CHARS)
    token: str | None = Field(default=None, max_length=SECRET_VALUE_MAX_CHARS)

    @field_validator("label")
    @classmethod
    def _label_has_content(cls, value: str) -> str:
        label = value.strip()
        if not label:
            raise ValueError("must name the channel (\"My phone\"), not be blank or spaces")
        return label

    @field_validator("target")
    @classmethod
    def _target_is_not_the_mask(cls, value: str) -> str:
        # The mask the API returns for an existing row must not round-trip back in as a new target,
        # which is how a UI that re-posts a read ends up "configuring" `https://host/…`. #325's
        # `validate_secret_value` refuses the same way on the settings door.
        if is_mask_sentinel(value) or "…" in value:
            raise ValueError("must be the full URL, not the masked form the API returns")
        return value

    @model_validator(mode="after")
    def _token_matches_provider(self) -> NotifyChannelCreate:
        token = (self.token or "").strip()
        if self.provider == "discord":
            if token:
                raise ValueError(
                    "A Discord webhook needs no token — the webhook URL is itself the credential. "
                    "Leave `token` out."
                )
        elif not token:
            raise ValueError("A Gotify channel needs `token`: the app token Gotify answers with.")
        return self


class NotifyChannelOut(BaseModel):
    """One of the caller's own channels. The target is masked and the token is never present (#325)."""

    id: int
    provider: str
    label: str
    # Scheme and host only. A Discord webhook's secret is its path, so the path is masked for every
    # provider rather than only for the one that needs it (`notify/channels.masked_target`).
    target_masked: str
    # A boolean rather than a masked token, so a read cannot be turned into a length oracle by
    # repetition, and a caller can still tell "a token is stored" from "none is".
    has_token: bool
    # False when the stored secret sits on a key this router no longer accepts (#247's condition).
    # Without it a row would read as configured and deliver nothing, which is #390's lie.
    readable: bool
    created_at: datetime


class NotifyChannelTestOut(BaseModel):
    """The result of the account's own *Send a test* (#390's rules: the send is the answer)."""

    ok: bool
    outcome: str  # "sent" | "failed" | "skipped"
    detail: str


class SettingsOut(BaseModel):
    effective: dict[str, Any]  # current value of every runtime-editable key
    overrides: dict[str, Any]  # only the keys persisted in the Setting table
    defaults: dict[str, Any]  # env/default values (what a reset restores)
    # (#325) Which keys arrive as the mask rather than as a value, so a caller can tell *masked*
    # from *unset* without guessing: an empty `notify_gotify_token` means no Gotify app token,
    # `"(set, hidden)"` means one is configured and this route will not say which.
    masked_keys: list[str]


# --------------------------------------------------------------------------- engine keys (#247)
class EngineKeyUsage(BaseModel):
    """One encryption key id with the stored upstream credentials sitting on it.

    `key_id` is a non-secret fingerprint, never a secret. `accepted` says this router can still
    read those rows; `active` says they are already on the key new servers are written under.
    Together they answer "can I drop the old secret from the environment yet?" — only when the
    row count on that id is zero.
    """

    key_id: str
    rows: int
    active: bool
    accepted: bool


class EngineKeyStatus(BaseModel):
    active_key_id: str
    keys: list[EngineKeyUsage]
    pending: int  # readable rows not on the active key
    unreadable_rows: int  # rows naming a key this router no longer accepts


class EngineKeyReencrypt(BaseModel):
    active_key_id: str
    rewritten: int
    remaining: int
    unreadable_rows: int
    unreadable_key_ids: list[str]


# --------------------------------------------------------------------------- storage housekeeping (#716)
class DatabaseCompactOut(BaseModel):
    """What a compaction did, including the cases where it did nothing.

    Every figure is optional because the branches differ: a decline reports a `reason` and the count or
    byte figure behind it, a run reports the before and after sizes. A caller that assumes `bytes_after`
    exists would read a `null` as zero on the decline path.
    """

    ran: bool
    reason: str | None = None
    error: str | None = None
    bytes_before: int | None = None
    bytes_after: int | None = None
    reclaimed_bytes: int | None = None
    free_pages_before: int | None = None
    free_bytes: int | None = None
    database_bytes: int | None = None
    queued: int | None = None
    active: int | None = None
    wal_pages_pending: int | None = None
    wal_pages_moved: int | None = None
    reclaim_pending: bool | None = None
    optimised: bool = False
    wal: dict


# --------------------------------------------------------------------------- browser sessions (#247)
class SessionEpochOut(BaseModel):
    epoch: int  # current browser-session epoch; cookies on any other value are refused


class SessionEpochBumped(BaseModel):
    epoch: int
    browsers_signed_out: bool  # always True: the bump is what signs browsers out


# --------------------------------------------------------------------------- dispatch pins (#394)
class PinEntryOut(BaseModel):
    conversation_id: str  # whose affinity this is (#868); same value as `requestlog.conversation_id`
    model: str  # the model string as the caller requested it — what the pin is keyed on
    server_id: int
    expires_in_s: float  # seconds of `pin_ttl_s` left on this pin


class PinTableStatus(BaseModel):
    # `live` and `pending` differ for a reason (#396): a pin whose row has not been written is still
    # a pin that will jump a server, so a run checking its own contamination must see both counts.
    ttl_s: int  # the window a contaminated arm is stuck with, when nothing drops the pin
    live: int
    pending: int
    pins: list[PinEntryOut]
    truncated: bool  # more live pins than the read lists
    # #643: pin writes this process refused because the pair's flip window was still running. A held
    # write leaves no ledger row — the request was served and the only event is a pin that did not move
    # — so this is the only place the acting half of `pin_flip_cooldown_s` is countable.
    writes_held: int


class PinsCleared(BaseModel):
    # Three numbers because the table has three stores (#394): routing's memory, the queue for the
    # database, and the rows themselves. Dropping the first and leaving the third would hand the
    # pins back at the next restart, which is the state an operator clearing pins must not get.
    cleared_live: int
    cleared_pending: int
    deleted_rows: int


# --------------------------------------------------------------------------- build identity (#464)
class BuildInfo(BaseModel):
    """Which build is answering — for an administrator only, because a version string is a target.

    Every field except `product_version`, `source` and `commit_display` is optional **because the
    builder may not have known it**, not because the answer is unimportant: a source run has no image,
    and an image built outside the publish job has no tag. `None` is that honest gap. `commit_display`
    is the one field that is always a string, and it says `unknown git` where a sha is not known — the
    shape a card or a Change Request line renders without inventing a value (#464's stated default).

    `built_at` is text rather than a timestamp on purpose: it is what the builder wrote, and a stamp in
    an unexpected hand-written format should display rather than fail the route.
    """

    product_version: str  # the release number, coarse on purpose — it is not the revision
    source: str  # "baked" | "runtime-git" | "unknown" — which source this answer came from
    git_commit: str | None
    git_commit_short: str | None
    git_branch: str | None  # legitimately absent: a publish checkout is detached
    image_version: str | None  # the tag the builder published, e.g. `dev-<sha>`
    image_ref: str | None  # full `registry/repo:tag` as the builder named it
    image_digest: str | None  # only where the builder knew it; a digest is not knowable in-container
    build_url: str | None  # the Actions run that produced this image
    built_at: str | None
    dirty: bool | None  # None = nothing checked it (a checkout cannot tell at runtime), not "clean"
    db_revision: str | None  # the Alembic revision the database is stamped at
    commit_display: str


# --------------------------------------------------------------------------- worker coordination (#1176)
class WorkerNodeOut(BaseModel):
    """One live router process (#1176): who is serving this database right now."""

    worker_id: str
    pid: int
    hostname: str
    started_at: datetime
    heartbeat_at: datetime


class LeaderOut(BaseModel):
    """Who runs one named fleet loop, and whether that holder is still refreshing its lease."""

    name: str  # "health" | "metrics" | "retention" | "notify" | "engine-keys" | "prewarm"
    holder: str
    pid: int
    hostname: str
    acquired_at: datetime
    heartbeat_at: datetime
    leading: bool  # False means the holder's heartbeat has gone stale and the lease is up for grabs


class CoordinationOut(BaseModel):
    """The coordination state a multi-worker deployment is being built on, read live (#1176).

    `workers` is the registry — one row per process still heartbeating, so the count is what every
    per-worker budget divides by. `leaders` is one row per fleet loop naming the worker allowed to run
    it. `multi_worker_supported` is False while #985's guard refuses a second process: this read shows
    the groundwork, not a promise that a second worker would be accepted today.

    `settings_epoch` is the shared settings stamp and `settings_applied_epoch` is what the worker
    answering has applied (#1176 stage 2). The two together answer the question a stale worker raises —
    "has my Save reached this process?" — and `null` for the stamp means the row is missing, so every
    worker is reloading its settings every tick until it exists again.
    """

    workers: list[WorkerNodeOut]
    live_workers: int
    leaders: list[LeaderOut]
    multi_worker_supported: bool
    settings_epoch: int | None
    settings_applied_epoch: int | None
    settings_reload_interval_s: float


# --------------------------------------------------------------------------- users (§10.1)
class UserCreate(BaseModel):
    # #237 put the two minimums in single constants; #246 moved the *check* into one shared
    # validator (`account_rules`) so bootstrap, signup, this schema and the admin's create-user
    # form all apply the same rule with the same wording. `max_length` stays here because it is a
    # payload-size guard, not an account rule. #1014: one ceiling for usernames, server names
    # and pool names is `names.MAX_NAME_LEN` (120).
    username: str = Field(max_length=MAX_NAME_LEN)
    password: str = Field(max_length=256)
    email: EmailField = None
    is_admin: bool = False

    @field_validator("username")
    @classmethod
    def _username(cls, v: str) -> str:
        v = v.strip()
        problem = username_error(v)
        if problem is not None:
            raise ValueError(problem)
        return v

    @field_validator("password")
    @classmethod
    def _password(cls, v: str) -> str:
        problem = password_error(v)
        if problem is not None:
            raise ValueError(problem)
        return v


class UserUpdate(BaseModel):
    email: EmailField = None
    is_admin: bool | None = None
    is_active: bool | None = None
    password: str | None = Field(default=None, min_length=MIN_PASSWORD_LEN, max_length=256)
    # #288: the opt-in bearer half of a password change — "require all clients to log in again".
    # Absent means today's behaviour, so no existing script changes meaning: an admin resetting a
    # password for hygiene must not stop inference clients the owner handed out. It is refused
    # without `password` rather than ignored, because a caller that sent it expects credentials to
    # stop, and a PATCH that quietly did nothing is the worse answer.
    require_reauthentication: bool = False


class AccountSelfDelete(BaseModel):
    """An account erasing itself (#294): the password, and nothing else.

    Proof of ownership rather than proof of authentication. The caller has already authenticated with
    an admin API token or a session cookie, and #292 keeps both working for a suspended account — so
    a self-delete route that trusted the credential alone would let a stolen token erase an account on
    its own, and an erased account cannot undo that. Re-checking the password is what makes the
    irreversible act need something only the person holding the account knows.

    No `min_length` bound: a blank password is the same refusal as a wrong one, so the route cannot be
    used to learn whether the account has a usable password at all.
    """

    password: str = Field(default="", max_length=256)


class AccountDeletionOut(BaseModel):
    """What an erasure removed, reported once, at the moment it happened (#294).

    There is no username field. The cascade has just replaced it with a tombstone marker, and an
    erased account's name in a response body is a copy of the identity the request asked to remove —
    the counts and the server names are what a caller can act on. `shared_servers` names the hosts that
    were shared beyond this account, because those were somebody else's routes and the operator
    deciding whether to tell people needs the list. `self_service` says which entry point performed it.
    """

    self_service: bool
    keys_revoked: int
    servers_tombstoned: int
    profiles_tombstoned: int
    shared_servers: list[str]


class UserOut(BaseModel):
    id: int
    username: str
    email: str | None = None
    is_admin: bool
    is_active: bool
    created_at: datetime
    deleted: bool = False  # soft-deleted tombstone (§16.8)
    # #288: reported only by the PATCH that retired bearer credentials, and the counts are what that
    # box did — "I ticked it" is not the information an operator needs. Every other read of this
    # model answers null: nothing was revoked by a GET, and a zero here would claim an act happened.
    tokens_invalidated: int | None = None
    keys_invalidated: int | None = None


class PiiVaultStatusOut(BaseModel):
    """What can be said about a deleted account's vault row without decrypting it (#293).

    Deliberately no identity fields: this is what a page or an operator may read on the way to deciding
    whether to decrypt at all. `expires_at` is None while the row is held — a date the purge will ignore
    would be a lie about when the data goes away — and `readable` says whether this process's
    `BUNCHA_AI_PII_SECRET` can read the row, which is the fact a restore under a different secret
    changes (#287's runbook caveat) and the one an operator needs before asking for the identity.
    `key_ref` is a key *id*, not a secret: it is what to look for in the environment.
    """

    user_id: int
    created_at: datetime
    expires_at: datetime | None
    retention_days: int
    ceiling_days: int
    held: bool
    hold_reason: str | None = None
    hold_by: str | None = None
    held_at: datetime | None = None
    read_count: int
    last_read_at: datetime | None = None
    key_ref: str
    readable: bool


class PiiVaultIdentityOut(BaseModel):
    """The decrypted identity of one deleted account, returned only to an admin who stated a reason (#293).

    Identity and address, never traffic content: `counts` says how much the account had, `addresses`
    says where its requests came from, and `key_labels` are the labels its owner gave their keys — a
    label is a hint about a compromised credential, not a credential. This body is the reason the whole
    table is encrypted: it is PII, and every read of it is logged with the actor and the reason.
    """

    username: str
    email: str | None = None
    addresses: list[str] = []
    key_labels: list[str] = []
    counts: dict[str, int]
    status: PiiVaultStatusOut


class PiiVaultHoldIn(BaseModel):
    """Why one subject's identity is being kept past the retention window (#293).

    The reason is required and bounded, and the **bound is the only thing validated**: `min_length=3`
    accepts "because". "because" is not an acceptable *answer*, but that standard is one the operator is
    being asked to meet, not a check this schema runs — a word list would be stepped over by "abuse" and
    would push someone holding a real incident into padding it with filler to get past a length check.

    What makes a thin reason expensive instead is that the act is accountable all the way down: the
    reason is logged in `pii_vault_held` beside the acting admin (`admin/pii_vault.py`), every read of
    the identity beside it in `pii_vault_read`, and `GET /admin/api/v1/users/{id}/pii-vault` reports the
    reason and `hold_by` to whoever is deciding whether to clear the hold (#389's first finding). So the
    sentence matters because of who will read it, not because anything rejects it.

    It is recorded in plaintext, because it describes the *operator's* decision rather than the
    subject's identity.
    """

    reason: str = Field(min_length=3, max_length=300)


class CredentialRevocationOut(BaseModel):
    """One recorded act on an account that changed what it could do (#288's revocation, #292's
    suspension and lift, #294's erasure).

    The actor is named as their username **at the time of the act**, so an account renamed or deleted
    afterwards cannot rewrite the history. Nothing credential-shaped is ever reported: the counts
    inside `changes` are what the owner needs to know what to re-mint.

    `kind` says which act the row is (`credential_revocation`, `account_disabled`, `account_enabled`,
    `account_deleted`) and `kind_label` is the same fact in the wording the pages use. On rows written
    before #292 distinguished the acts `kind` is None and `kind_label` reads "act not recorded" — the
    truth about the row rather than a guess about somebody's history (#66). A #294 self-delete is the
    one row whose `actor_name` is not a username: it reads `self`, because the account that acted has
    been anonymized by the act itself.
    """

    id: int
    actor_name: str
    at: datetime
    changes: list[str]
    kind: str | None
    kind_label: str


class PendingSignupOut(BaseModel):
    id: int
    username: str
    email: str | None = None
    requested_at: datetime


# --------------------------------------------------------------------------- virtual models (§6.5, §10.1)
class VirtualProfileCreate(BaseModel):
    name: str = Field(min_length=1, max_length=MAX_NAME_LEN)
    strategy: VirtualStrategy = VirtualStrategy.any
    entries: list[str] = Field(default_factory=list)  # ordered concrete model ids (bare or server/model)
    # #992: generation defaults for requests through this profile; same blob rules as model params
    # (#150/#152) and merged field by field as request > profile > answering model row.
    params: dict[str, Any] | None = None
    share_scope: ShareScope = ShareScope.owner
    share_user_ids: list[RowIdBody] = Field(default_factory=list)  # grantees when share_scope == specific

    @field_validator("name")
    @classmethod
    def _slug(cls, v: str) -> str:
        return _slug_field(v)


class VirtualProfileUpdate(BaseModel):
    strategy: VirtualStrategy | None = None
    entries: list[str] | None = None
    params: dict[str, Any] | None = None
    share_scope: ShareScope | None = None
    share_user_ids: list[RowIdBody] | None = None


class VirtualProfileOut(BaseModel):
    id: int
    name: str
    strategy: VirtualStrategy
    entries: list[str]
    params: dict[str, Any] = Field(default_factory=dict)
    owner: str | None = None
    public_id: str | None = None
    share_scope: ShareScope = ShareScope.owner


# --------------------------------------------------------------------------- model cost (§6.5, §10.1)
class ModelCostOut(BaseModel):
    id: int
    server_id: int
    model: str
    cost_in_per_mtok: float | None = None
    # Cached-input price (#162): the base cost_in applies to the whole prompt; cached prompt
    # tokens bill at this lower price, so the uncached premium is cost_in - cost_cached.
    cost_cached_in_per_mtok: float | None = None
    cost_out_per_mtok: float | None = None
    # Which half of the pair is gone, for the audit query only (#229). `GET /models` lists live rows
    # by default, so both are null there; `?include_tombstoned=true` adds the dead ones, where a
    # non-null `deleted_at` means the engine stopped advertising the model (#88) and a non-null
    # `server_deleted_at` means the hosting server was deleted. A row carrying either cannot be
    # priced — `PATCH` answers 410.
    deleted_at: datetime | None = None
    server_deleted_at: datetime | None = None
    # Whose row this is, for the caller who is reading it (#435). True when the server hosting the row
    # belongs to the account making the call. The listings are already ownership-scoped, so a normal
    # account never sees a row where this is false — only an administrator can, on the machines that are
    # not theirs. That is exactly the case #243 D's announcement rule needs: an accepted write to a row
    # carrying false is recorded on that server's edit history and announced to its owner. Required, for
    # the reason `owner_active` is: a response that never looked at the account must not claim the row is
    # the caller's.
    owned_by_caller: bool


class ModelCostUpdate(BaseModel):
    # `ge=0.0` refuses a negative price (#229) but is satisfied by `inf`, which is a number to JSON and
    # a catastrophe to routing: `routing/virtual.py:32` sums these columns into the cost tie-breaker, so
    # a row priced at infinity wins every comparison its model appears in, forever. It also arrives
    # looking like success — `1e999` was answered `200`, with a response body reading
    # `"cost_in_per_mtok": null`, because pydantic serialises a non-finite float to `null` in JSON mode.
    # So the row said infinity and every read of it said unset (#661). `allow_inf_nan=False` makes that
    # value a 422 on the door instead, which is the same rule the Costs page now applies.
    cost_in_per_mtok: float | None = Field(default=None, ge=0.0, allow_inf_nan=False)
    cost_cached_in_per_mtok: float | None = Field(default=None, ge=0.0, allow_inf_nan=False)
    cost_out_per_mtok: float | None = Field(default=None, ge=0.0, allow_inf_nan=False)


# --------------------------------------------------------------------------- model params (#150)
class ModelParamsOut(BaseModel):
    id: int
    server_id: int
    model: str
    params: dict[str, Any] = Field(default_factory=dict)
    # Whose row this is, for the caller (#435) — same rule as on `ModelCostOut`. Rights here are
    # owner-**or**-admin (#150), so an admin may write a row this flags false, and that is the write
    # #243 D records on the owner's server and announces to them. Before this field the caller could not
    # tell the two cases apart from any response, so an agent had to assume the announcement happened.
    owned_by_caller: bool


class ModelParamsUpdate(BaseModel):
    """The params object to store; ``null`` clears the defaults. Free-form keys pass through;
    the known sampling knobs are typed and range-guarded by the shared rules (#152)."""

    params: dict[str, Any] | None = None


class ModelParamsCopy(BaseModel):
    copy_from: RowIdBody


class ModelParamFieldOut(BaseModel):
    """One known sampling knob the params form renders (#152): the structured-field contract
    for API/MCP consumers — key, label, value kind, guard range, and the form's hint."""

    key: str
    label: str
    kind: str
    min: float | None = None
    max: float | None = None
    hint: str = ""


# --------------------------------------------------------------------------- capabilities (#64)
class ModelCapabilitiesOut(BaseModel):
    """One model row's capability picture (#64), reported as three separate layers so a reader can
    tell *who* said something:

    - ``reported`` — the engine's own answer (#85): the map its adapter learned from the engine's
      native endpoint. Rewritten by discovery; an absent key means the engine said nothing.
    - ``declared`` — what the operator asserted (#64). Authoritative, and never written by
      discovery, so it survives every health cycle.
    - ``protocols`` — per-door observations (#192), keyed by protocol name.

    Precedence is declared > door > reported > absent, and an absent key is *unknown*, not
    *unsupported*.
    """

    id: int
    server_id: int
    server: str
    model: str  # bare engine id (no server prefix)
    reported: dict[str, bool] = Field(default_factory=dict)
    declared: dict[str, bool] = Field(default_factory=dict)
    protocols: dict[str, dict[str, bool]] = Field(default_factory=dict)
    # #1071: context window layers. `context_length` is the effective value (declared > engine-read
    # > absent); `reported_context_length` is what the engine published and `declared_context_length`
    # is the operator's word. Null means unknown, never zero.
    reported_context_length: int | None = None
    declared_context_length: int | None = None
    context_length: int | None = None
    # Which thinking levels this model takes, and who said so (#502). Reported apart from the three
    # capability layers above because it is a list with its own provenance, not another boolean:
    # ``reasoning_source`` is ``declared`` when the operator's word is what ``reasoning_levels`` shows,
    # ``engine-read`` when it came from an engine's ``chat_template_caps``, and ``null`` when nothing has
    # ever said — which is *unknown*, and deliberately not an empty list.
    reasoning_levels: list[str] = Field(default_factory=list)
    reasoning_default: str | None = None
    reasoning_rejected: list[str] = Field(default_factory=list)
    reasoning_source: str | None = None


class ModelCapabilitiesUpdate(BaseModel):
    """Overlay scopes to write (#64). A present key **replaces** that scope in full; ``{}`` clears
    it, so the row falls back to the engine's answer; an omitted key — or a key sent as ``null`` —
    leaves it alone. Only ``{}`` clears.

    Keys are the capability vocabulary from ``GET /fields`` (matched case-insensitively) and values
    must be real booleans — a declared ``false`` is a deliberate exclusion, while dropping a key is
    the weaker "we do not know". ``protocols`` is keyed by door name, which must also be one the
    router knows. Unknown flag or protocol names are refused with 400 rather than dropped: a typo
    would store a fact nobody can read back, as would an overlay over 4096 characters.
    """

    declared: dict[str, Any] | None = None
    protocols: dict[str, Any] | None = None
    # #1071: a positive integer declares the context window (outranking the engine's answer); null
    # clears the declaration back to engine-read/absent; omitted leaves the stored value alone.
    declared_context_length: Any = None
    # Thinking levels (#502), on the same card because an operator's word is the only path that works on
    # the engines that advertise nothing. Shape is ``{"levels": [...], "default": "...",
    # "rejected": [...]}``; a present key **replaces** the whole blob, ``{}`` clears it back to unknown,
    # and an omitted or null key leaves it alone — exactly the ``declared``/``protocols`` rule above.
    # ``source`` is not accepted: writing here *is* the declaration, so the route records it as
    # ``declared``, and a cycle that later reads the engine's own menu will not overwrite it.
    reasoning: dict[str, Any] | None = None


class CapabilityFieldOut(BaseModel):
    """One capability flag the router's vocabulary knows (#64): the structured-field contract for
    API/MCP consumers, mirroring ``GET /admin/api/v1/model-params/fields`` (#152)."""

    key: str
    label: str
    hint: str
