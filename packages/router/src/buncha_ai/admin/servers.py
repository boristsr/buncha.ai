"""Server registration and management API (§10.1, §10.3, §16.3/§16.8).

Creates tunnel/direct servers, mints per-server tunnel tokens (SHA-256 stored, shown
once), and returns the copy-paste agent Docker command. Also covers the Phase 8 admin
surface: settings editing (name/engine URL/max-concurrent/node type/share scope), token
regeneration and revocation, and soft (tombstone) deletion that anonymizes the server
while preserving its metrics and request attribution (§16.8).

On a server the caller does not own, #141 (sharing may only narrow) and #243 (an admin may
only reduce, never re-point or re-credential the engine; every accepted edit is recorded)
are enforced here by the shared checks in ``server_authority.py`` and ``sharing.py``, and
``GET /{id}/edits`` reads the resulting audit trail.
"""
from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy import delete
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from .. import share_windows
from ..auth.account_state import account_may_route, admin_authority_holds
from ..auth.deps import require_active_account, require_user
from ..auth.tokens import generate_tunnel_token, hash_token
from ..command import (
    PUBLIC_URL_DERIVED_WARNING,
    container_name,
    generate_docker_command,
    tunnel_command_warnings,
    tunnel_router_url_insecure,
    tunnel_ws_url_with_source,
)
from ..config import get_settings
from ..db import session_scope
from ..engine_keys import encrypt_engine_key
from ..logging_config import get_logger
from ..models import (
    EDIT_SOURCE_REST,
    ConnectMode,
    ModelAccessMode,
    Server,
    ServerModel,
    ServerStatus,
    ServerUser,
    User,
    utcnow,
)
from ..names import SLUG_HINT, is_slug, public_id
from ..peering.catalog import (
    federated_address_refusal,
    federated_delete_refusal,
    federated_rename_refusal,
)
from ..proxy.discovery import discover_server, engine_can_be_asked_now, nested_router_verdict
from ..proxy.eligibility import liveness_reason, model_is_available
from ..proxy.protocols import stored_protocols
from ..proxy.route_gaps import route_gaps
from ..proxy.route_matrix import (
    load_matrices,
    load_matrix,
    matrix_authenticated,
    matrix_evidence,
    matrix_probed_at,
    matrix_source_map,
    stored_matrix,
)
from ..proxy.ssrf import (
    EngineUrlVerdict,
    note_insecure_transport,
    validate_engine_url,
    validate_tunnel_engine_url,
)
from ..proxy.stream_upstream import stream_to_upstream_state
from ..routing import benchmark
from ..routing.cut import return_to_service, take_out_of_service
from ..schemas.admin import (
    BenchmarkOut,
    BenchmarkRequest,
    ServerConnectOut,
    ServerCreate,
    ServerCreated,
    ServerEditOut,
    ServerModelAvailabilityOut,
    ServerOut,
    ServerRouteGapForgottenOut,
    ServerRouteGapOut,
    ServerRouteGapsOut,
    ServerUpdate,
)
from ..tunnel.registry import registry
from .cascade import owner_account_active, tombstone_server
from .engine_policy import cleared_on_enable, enable_refusal
from .name_checks import free_server_name, server_name_taken
from .row_id import RowId
from .server_authority import (
    ServerChanges,
    describe,
    edit_history,
    engine_answers_may_have_moved,
    foreign_edit_refusal,
    record_benchmark_press,
    record_edit,
    snapshot,
    token_mint_refusal,
)
from .sharing import sharing_widen_check, validate_share_targets

router = APIRouter(prefix="/admin/api/v1/servers", tags=["admin-servers"])
log = get_logger("servers")


async def _close_live(server_id: int) -> None:
    conn = registry.get(server_id)
    if conn is not None:
        await conn.close(1000, "revoked")


def _selection_list(server: Server) -> list[str]:
    """The server's #99 model selection as a list (order preserved, corrupt JSON → empty)."""
    try:
        raw = json.loads(server.model_selection_json or "[]")
    except (json.JSONDecodeError, TypeError):
        return []
    return [str(x) for x in raw] if isinstance(raw, list) else []


def _windows_json(items: list[Any] | None) -> str | None:
    """A `share_windows` payload from any write surface, as the blob the column holds.

    `None` — the field absent — stays `None`, because "this edit says nothing about the schedule" and
    "this schedule is empty" are different instructions and only the second one clears it. Anything
    else goes through the one parser (`share_windows`), so a REST body, a settings form and a config
    entry cannot store three different readings of the same words; a schedule that cannot be stored is
    this door's 422 with the parser's sentence, which names the window and what was wrong with it.
    """
    if items is None:
        return None
    payloads = [item if isinstance(item, dict) else item.model_dump() for item in items]
    try:
        return share_windows.json_from_payload(payloads)
    except share_windows.WindowError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _windows_of(server: Server) -> list[dict[str, Any]]:
    """The stored schedule as API payloads (unreadable entries dropped rather than raising)."""
    return share_windows.payloads_of(server.share_windows_json)


# The two halves that are not liveness, so `proxy/eligibility.py` has nothing to say about them (#934).
# Spelled here for the same reason the liveness codes are spelled there: one place, one string, and a
# reader of the row learns which of the two modules to go and fix.
ROUTABLE_DELETED = "deleted"
ROUTABLE_NO_AVAILABLE_MODEL = "no_available_model"


def routable_reason(
    server: Server, *, owner_active: bool, model_count: int
) -> str | None:
    """Why this row routes nothing, or `None` when it routes something.

    `routable` (#61) is a conjunction of five facts, and before #934 a row reported only the conjunction:
    every fact but one was true, and nothing named the one that was not. This names it, in the order
    routing declines the machine — the tombstone, then eligibility's four gates in their own order
    (`proxy/eligibility.py::liveness_reason`), then the #99 model count — so the reason a caller reads is
    the first rule the request path would hit, not an arbitrary member of the failing set.

    Deliberately **one** code, not the list of everything that is wrong. The question this answers is "what
    do I do first", and a row with two faults still routes nothing until the first is cleared. The
    remaining facts stay readable on the same row as their own fields (`enabled`, `status`, `online`,
    `model_count`, `owner_active`, `deleted`); this field is the pointer, not the summary.
    """
    if server.deleted_at is not None:
        return ROUTABLE_DELETED
    reason = liveness_reason(server, owner_active=owner_active)
    if reason is not None:
        return reason
    if model_count <= 0:
        return ROUTABLE_NO_AVAILABLE_MODEL
    return None


def _to_out(
    server: Server, model_count: int, *, owner_active: bool, route_matrix: str
) -> ServerOut:
    """The REST shape of one server row.

    ``route_matrix`` is the **required** assembled document (#332), not a default: a caller that never
    loaded the verdict rows would otherwise report a probed engine as "never probed", and that is the one
    answer the payload must not invent. Load it through `route_matrix.load_matrix`, or
    `load_matrices` for a list.
    """
    online = registry.is_online(server.id)
    # `routable` is the confirm signal an agent polls for (#61) and `routable_reason` is the sentence beside
    # it (#934). One call produces both, and `routable` is read off the reason rather than computed beside
    # it: the field an agent polls and the field that explains it then cannot disagree about a row, which is
    # the failure #934 measured — a server reading `status: online`, `online: true`, `model_count: 1` and
    # `routable: false` with nothing naming the false half, so the operator went looking for a dead tunnel
    # and the machine's switch had been off for a month. See `routable_reason` for the vocabulary.
    reason = routable_reason(server, owner_active=owner_active, model_count=model_count)
    routable = reason is None
    # #434: the lever's stored value, what it means in effect, and whose verdict that was — computed once
    # here so the API, the page and the proxy cannot disagree about a row.
    stream_effective, stream_reason = stream_to_upstream_state(server)
    return ServerOut(
        id=server.id,
        name=server.name,
        # #207: the operator's label, reported beside the slug. Nothing addresses on it — clients
        # still send `<name>/<model>` — so it is safe to expose on a row a grantee can see.
        display_name=server.display_name,
        connect_mode=server.connect_mode,
        engine_url=server.engine_url,
        status=server.status,
        node_type=server.node_type,
        max_concurrent=server.max_concurrent,
        share_scope=server.share_scope,
        # #693: the schedule, and whether it is open at this instant. The second field is the door's own
        # answer (`share_windows.shared_now`), so the owner reading their own card — or an administrator
        # reading somebody else's — can tell "not shared right now" from "not shared at all" without
        # reimplementing the window arithmetic, and a fleet page can stop badging a sharing the clock has
        # already closed. Rows for a server one is merely *shared with* never reach here (#206).
        share_windows=_windows_of(server),
        share_windows_now=share_windows.shared_now(server.share_windows_json),
        created_at=server.created_at,
        last_seen_at=server.last_seen_at,
        online=online,
        enabled=server.enabled,
        deleted=server.deleted_at is not None,
        engine_type=server.engine_type,
        engine_version=server.engine_version,
        # #284: plain HTTP to a public engine, reported so a scripted fleet audit can find these rows
        # without parsing the URL (and without the guard's DNS lookup). Warning state, not a verdict
        # about whether the server works.
        insecure_transport=server.insecure_transport,
        # #139: makes a refusal self-explaining on the API: engine_type "llm_router" + this flag
        # False is the refused shape (model_count 0, held degraded); True is the override in effect.
        allow_nested_router=server.allow_nested_router,
        # #296: the outcome of the gate above and the fingerprint below, stated once. Created and
        # edited responses carry it, so a caller scripting a fleet does not have to poll for the
        # card's tag to learn the row it just made routes nothing.
        nested_router=nested_router_verdict(server),
        model_count=model_count,
        routable=routable,
        routable_reason=reason,
        model_access_mode=server.model_access_mode,
        model_selection=_selection_list(server),
        single_model_mode=server.single_model_mode,
        # #439: residency enforcement for this machine. Reported plainly, with no provenance
        # fields: unlike #255's inferred flag, nothing here is ever inferred, so the value is the
        # whole story and a reader does not need to be told who set it.
        residency_enabled=server.residency_enabled,
        # #434: the lever, its effect, and where the effect came from. `stream_to_upstream` is the row's
        # own value and `None` is a real answer — nobody has overridden it, so the engine family decides —
        # which is why the reader is also given `effective` (what the next non-streamed request will get)
        # and the sentence naming whose verdict it was.
        stream_to_upstream=server.stream_to_upstream,
        stream_to_upstream_effective=stream_effective,
        stream_to_upstream_reason=stream_reason,
        # #255: the flag's provenance. `single_model_inferred` is the readable form of "nobody
        # owns this value yet" — a human stamp outranks an inference forever, so the marker, not
        # the timestamp, decides which is true. The evidence sentence is reported whenever a cycle
        # has written one, including the ones that left the flag off: an absence has to be stated.
        single_model_inferred=(
            server.single_model_human_set_at is None and server.single_model_inferred_at is not None
        ),
        single_model_evidence=server.single_model_evidence,
        # #192/#239: the *reported* protocol set — what a probe has recorded, with [] meaning the
        # engine has never been protocol-probed. Deliberately not `parse_protocols`: that adds the
        # OpenAI routing fallback, and reporting a fallback as knowledge is how "nobody has asked"
        # reads as "we know it cannot speak Anthropic".
        protocols=sorted(stored_protocols(server.protocols_json)),
        # #197: the route matrix as *reported*, with the same no-fallback rule as the field above:
        # `{}` means the battery has never run here, not "this engine routes nothing". The three
        # qualifiers ride along because a verdict is only as good as the conditions it was probed
        # under — comment 4925's keyed engine reads its mounted routes as auth refusals to an unkeyed
        # battery, so `route_matrix_authenticated: false` changes what a caller should do with the map.
        # Since #319 it is that report and nothing more: dispatch reads a verdict whatever this says.
        route_matrix=stored_matrix(route_matrix),
        route_matrix_evidence=matrix_evidence(route_matrix),
        # #329: who decided each verdict, for every route the map above reports. A caller deciding what
        # to *do* with a verdict has to read this: `route_matrix` alone cannot tell an engine's own
        # refusal from an assumption this router ships about its family. #330 answered what each of those
        # is worth — the origin's answer and the shipped table both carry routing authority, a
        # `native-read` inference carries none — so this map is how a caller tells the two apart.
        route_matrix_sources=matrix_source_map(route_matrix),
        route_matrix_probed_at=matrix_probed_at(route_matrix),
        route_matrix_authenticated=matrix_authenticated(route_matrix),
        owner_active=owner_active,
        # #277: the cause of a disable, so a scripted caller can tell "the switch is off and its own
        # URL is the reason" from "its owner turned it off" — the first returns when the switch
        # returns, the second only when the owner says so.
        disabled_by_guard=server.disabled_by_guard,
        # #289: the sentence that caused it, so a scripted caller (and the card) can read the address
        # the guard saw instead of working out what to re-point. Present whenever a guard moved the
        # row; None when a person did, or when nobody knows who.
        guard_reason=server.guard_reason,
    )


async def _owner_active(db: AsyncSession, server: Server) -> bool:
    """Whether this server's owner is an account that may route (#292).

    The single-row shape of the routing gate, for the responses that describe one server. It reads
    through the same predicate as everything else (#292's rule against two definitions of a live
    account), so `routable` here cannot disagree with what `authorized_servers` actually admits.
    """
    return account_may_route(await db.get(User, server.owner_id))


async def _owner_active_map(db: AsyncSession, servers: list[Server]) -> dict[int, bool]:
    """The same answers for a whole list, in one query rather than one per row (#292)."""
    owner_ids = {s.owner_id for s in servers if s.owner_id is not None}
    if not owner_ids:
        return {}
    rows = (await db.exec(select(User).where(User.id.in_(owner_ids)))).all()
    # A `User` read back from the database always has an id; the `int | None` arm belongs to an instance
    # that was never flushed (#357). Skipping it keeps the declared `dict[int, bool]` honest rather than
    # casting it away, and changes nothing observable: the only caller reads a missing key as False.
    return {u.id: account_may_route(u) for u in rows if u.id is not None}


async def _model_count(db: AsyncSession, server: Server) -> int:
    """Discovered models this server's #99 availability mode actually makes routable."""
    if server.model_access_mode == ModelAccessMode.disabled:
        return 0
    ids = (
        await db.exec(
            select(ServerModel.model_id).where(
                ServerModel.server_id == server.id, ServerModel.deleted_at.is_(None)
            )
        )
    ).all()
    return sum(1 for mid in ids if model_is_available(server, mid))


async def _model_counts(db: AsyncSession, servers: list[Server]) -> dict[int, int]:
    """Per-server #99-aware model counts for the list view (one row query, Python filter)."""
    by_id: dict[int, Server] = {s.id: s for s in servers if s.id is not None}
    if not by_id:
        return {}
    rows = (
        await db.exec(
            select(ServerModel.server_id, ServerModel.model_id).where(
                ServerModel.server_id.in_(list(by_id)), ServerModel.deleted_at.is_(None)
            )
        )
    ).all()
    counts: dict[int, int] = dict.fromkeys(by_id, 0)
    for sid, mid in rows:
        server = by_id.get(sid)
        if server is not None and model_is_available(server, mid):
            counts[sid] += 1
    return counts


async def _get_owned(
    server_id: int, user: User, db: AsyncSession, *, include_deleted: bool = False
) -> Server:
    server = await db.get(Server, server_id)
    if server is None or (server.owner_id != user.id and not admin_authority_holds(user)):
        raise HTTPException(status_code=404, detail="Server not found")
    if server.deleted_at is not None and not include_deleted:
        raise HTTPException(status_code=410, detail="Server has been deleted")
    return server


def _validate_direct_url(engine_url: str) -> EngineUrlVerdict:
    """SSRF-guard a direct-mode engine URL; surface violations as a 422 (§11).

    Returns the guard's verdict (#284): it already carries whether the URL is plain HTTP to a public
    address, which the caller stores as the server's badge rather than re-deriving from the string.
    """
    try:
        return validate_engine_url(engine_url, allow_private=get_settings().allow_private_engine_urls)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _validate_tunnel_url(engine_url: str) -> None:
    """Shape-check a tunnel-mode engine URL; surface a violation as a 422 (#951).

    Not the SSRF guard: this router never dials a tunnel server's URL, so the address policy has nothing to
    say about it and loopback is the expected value. What makes it worth refusing is that the string is
    written into the agent command the page hands out — see `proxy/ssrf.validate_tunnel_engine_url`.
    """
    try:
        validate_tunnel_engine_url(engine_url)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("", response_model=ServerCreated, status_code=201)
async def create_server(
    payload: ServerCreate,
    request: Request,
    user: User = Depends(require_active_account),
    db: AsyncSession = Depends(session_scope),
) -> ServerCreated:
    """Register an inference server under the calling account and start the router's relationship to it.

    Two connect modes. `tunnel` (the default) needs no network path from the router to the engine: the
    response carries a `tunnel_token` and a copy-paste `docker_command` to run on the inference host,
    and the server stays `routable: false` until that agent connects — poll `GET /{id}` for the flip
    (#61). `direct` dials `engine_url` itself: the URL is SSRF-checked first (§11, a violation is 422)
    and the create's health check doubles as model discovery, so a direct server is routable at once
    unless discovery refused it (#139).

        A `direct` row whose URL is plain HTTP to a public address is saved with `insecure_transport` true
    (#284): prompts, answers and the engine key then travel unencrypted to that address, which is a
    legitimate choice for a deployment that terminates TLS elsewhere, so it is badged in the response,
    on the card and in the log rather than refused. Tunnel rows never carry it, and a private or
    loopback engine never does — the router terminates TLS for its own clients.

    `name` is optional: omitted or blank generates a `<Verb>-<Creature>` slug (#207), and a supplied
    name must be a slug that no active server and no live account username claims — a collision is 409,
    never a second row nobody can address as `<name>/<model>`. `display_name` is free-text decoration
    that changes nothing about addressing or attribution. `max_concurrent` defaults to **1** (#145),
    `enabled` to true (pass false to stage a server before its agent connects, #61), and #98, #99,
    #139 shape single-model admission, model availability and the nested-router gate. That gate's
    outcome is reported as `nested_router` on every server response (#296) — `refused`, `allowed`, or
    `null` for an endpoint nobody has fingerprinted — so a caller scripting a fleet learns from this
    response whether the row it just made routes traffic, instead of polling for the card's tag. A
    **direct** server's first fingerprint runs inside this call, so a router-shaped `engine_url`
    answers `refused` here; a tunnel row stays `null` until its agent connects. What the engine
    speaks is not a creation field: `protocols` was removed (#239) and asking for it is a 422, so the
    new server reports its wire protocols as unknown until discovery probes it.

    403 when the calling account is deactivated (#292). Registering a server is the router agreeing to
    talk to a new machine and, in tunnel mode, handing out a credential to run something — a suspended
    account may not do either. Its existing servers stay editable, shareable and deletable underneath
    that refusal; only creating is gated.

    Every secret in this response is shown once: capture `tunnel_token` and `docker_command` now, they
    cannot be re-read. `upstream_api_key` is stored encrypted and never returned by any read. A lost
    token is re-minted with `POST /{id}/regenerate-token`, owner-only (#243), and
    `GET /{id}/connect-instructions` re-prints the command with a placeholder instead of minting one
    (#62).
    """
    settings = get_settings()
    verdict: EngineUrlVerdict | None = None
    if payload.connect_mode == ConnectMode.direct:
        verdict = _validate_direct_url(payload.engine_url)  # SSRF guard (§11)
    else:
        # #951: nothing here dials a tunnel row's URL, so the address guard has no opinion on it — but this
        # route is the one that prints the URL back as a command to run, and it is owner-**or**-admin, so a
        # foreign row's payload reached an admin's clipboard too.
        _validate_tunnel_url(payload.engine_url)
    # #207: a name the caller did not supply is generated (`Galloping-Goliath`), not the literal
    # "server" that collided on the second registration. A supplied name is checked against both
    # halves of the shared `<prefix>/<rest>` namespace — an active server's name and a live
    # account's username — and a collision is a 409 rather than a second row nobody can address.
    name = payload.name or await free_server_name(db)
    taken = await server_name_taken(db, name)
    if taken is not None:
        raise HTTPException(status_code=409, detail=taken)
    server = Server(
        owner_id=user.id,
        name=name,
        # #207: an optional free-text label. It never affects `name`, the namespace checks above,
        # or the public-id prefix — a server labelled "Studio Mac" is still addressed as
        # `Galloping-Goliath/<model>`.
        display_name=payload.display_name,
        connect_mode=payload.connect_mode,
        engine_url=payload.engine_url,
        # #284/#1039: the guard's verdict for direct rows; for a tunnel row, true when the generated
        # command dials ws:// and carries the tunnel token in the clear.
        insecure_transport=(
            tunnel_router_url_insecure(settings, request)
            if payload.connect_mode == ConnectMode.tunnel
            else bool(verdict and verdict.insecure_transport)
        ),
        engine_address_public=bool(verdict and verdict.public),
        max_concurrent=payload.max_concurrent,
        node_type=payload.node_type,
        share_scope=payload.share_scope,
        # #693: WHEN that scope is in force. An absent field is "no schedule" — the column's default and
        # the behaviour every server had before the column existed.
        share_windows_json=_windows_json(payload.share_windows) or "[]",
        enabled=payload.enabled,  # #61: register disabled (not yet routable) if requested
        # #99: availability control at creation (default blocklist + empty selection =
        # every discovered model available).
        model_access_mode=payload.model_access_mode,
        model_selection_json=json.dumps(payload.model_selection),
        # #98: single-model admission flag (default False = the historical interleaving).
        single_model_mode=payload.single_model_mode,
        # #439: conversation residency enforcement for this machine (default False = today's fair
        # interleaving). No ownership stamp: nothing is inferred here, so there is no value an
        # inference could later overwrite.
        residency_enabled=payload.residency_enabled,
        # #434: the stream-to-upstream lever. An omitted field is the column's third state — the engine
        # family's statement decides, which is off until a probe turns that family on — and naming a
        # boolean is the operator's override in that direction. The column has no default of its own
        # precisely so "nobody said anything" stays distinguishable from "somebody said off".
        stream_to_upstream=payload.stream_to_upstream,
        # #255: who owns that flag. Naming the field in the create payload — either value — is a
        # human decision, so it is stamped and inference never runs here. Omitting it leaves the
        # marker NULL, which is the opposite answer: "the router may decide once, at the first
        # fingerprint". `model_fields_set` is what distinguishes them — a defaulted `False` in the
        # parsed model is indistinguishable from a real `False` in the value, but not in the set.
        single_model_human_set_at=(
            utcnow() if "single_model_mode" in payload.model_fields_set else None
        ),
        # #139: nested-router opt-in (default False = a detected router upstream is refused).
        allow_nested_router=payload.allow_nested_router,
        # #192/#239: left at the column's own default ("[]" = never protocol-probed). Nothing here
        # may seed a dialect: the engine's probe is the only writer, and an unprobed server reports
        # unknown rather than an assumed answer.
        status=ServerStatus.offline,
    )
    token: str | None = None
    command: str | None = None

    # Store the upstream engine key (encrypted) for either mode. Direct mode: the router
    # presents it when calling the engine. Tunnel mode: build_client attaches it to each
    # request and the agent relays it to the local engine (§11) — the agent is never given
    # the key itself.
    if payload.upstream_api_key:
        server.engine_api_key_enc = encrypt_engine_key(payload.upstream_api_key)

    if payload.connect_mode == ConnectMode.tunnel:
        token = generate_tunnel_token()
        server.tunnel_token_hash = hash_token(token)

    db.add(server)
    await db.commit()
    await db.refresh(server)

    # #284: once, at save — the exposure is a property of the row as saved, and saying it on every
    # proxied request would bury the log. Named by host, not by URL: the URL gets copied around.
    if verdict is not None:
        note_insecure_transport(server.name, verdict, carries_key=bool(server.engine_api_key_enc))

    # Generate the command after the row exists so the container name can carry the id.
    if payload.connect_mode == ConnectMode.tunnel:
        command = generate_docker_command(
            settings, token, payload.engine_url, request, server.name, server.id
        )

    # Direct mode: the first health check doubles as model discovery (§6.6).
    if payload.connect_mode == ConnectMode.direct:
        await discover_server(server.id)
        await db.refresh(server)
        # #413: a newly registered server is measured as it arrives, not only when someone presses
        # Benchmark (the 2026-12-11 ask: "Benchmark servers button and on adding/updating"). In the
        # background, because the three round trips may include a model load; a disabled or busy
        # machine is refused quietly and the card's button stays the way to ask again.
        if server.enabled:
            benchmark.schedule_auto_benchmark(server.id, user_id=user.id)

    model_count = await _model_count(db, server)
    _, derived = tunnel_ws_url_with_source(settings, request) if command else (False, False)
    return ServerCreated(
        **_to_out(
            server,
            model_count,
            owner_active=await _owner_active(db, server),
            route_matrix=await load_matrix(db, server.id),
        ).model_dump(),
        tunnel_token=token,
        docker_command=command,
        router_url_from_request=derived,
        router_url_warning=PUBLIC_URL_DERIVED_WARNING if derived else None,
    )


@router.get("", response_model=list[ServerOut])
async def list_servers(
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
    deleted: str = Query("all", pattern="^(all|active|deleted)$"),
) -> list[ServerOut]:
    """Every server the caller may see: its own, and all of them for an admin.

    A user a server is merely *shared with* gets neither this list nor `GET /{id}` — sharing decides
    what may be routed to, not what may be administered (#206). `?deleted=all|active|deleted` filters
    on the tombstone state; `all` is the default, so a deleted server still appears with
    `deleted: true` instead of silently vanishing from a fleet audit. Each row reports the live routing
    picture rather than just the stored columns: `online` is an agent socket connected (tunnel) or the
    server not degraded (direct), `routable` is the confirm signal an agent polls — enabled **and**
    live **and** at least one *available* model (#99) **and** an owner whose account may route (#292) —
    and `model_count` is counted through the
    server's availability mode, not by row count. `protocols` is what a probe has reported (#192) and
    an empty list says the engine has never been protocol-probed (#239) — it is not the routing rule,
    which falls back to OpenAI for an unprobed server. `allow_nested_router` makes a #139 refusal
    self-explaining, and `engine_url`/`status`/`node_type`/`max_concurrent`/`share_scope` are the
    settings. `owner_active` says whether the account that owns the row may route at all (#292): it is
    false across a deactivated account's whole fleet, and it is why `routable` is false on a row that
    otherwise reads enabled, online and model-bearing. No secret is
    ever included: a tunnel token, an engine key and a client key are shown once at their own routes.
    """
    stmt = select(Server).order_by(Server.id)
    if deleted == "active":
        stmt = stmt.where(Server.deleted_at.is_(None))
    elif deleted == "deleted":
        stmt = stmt.where(Server.deleted_at.is_not(None))
    if not admin_authority_holds(user):
        stmt = stmt.where(Server.owner_id == user.id)
    rows = (await db.exec(stmt)).all()
    counts = await _model_counts(db, rows)
    owners = await _owner_active_map(db, rows)
    # #332: the matrix for the whole page in one query, so a fleet listing does not pay a read per row.
    matrices = await load_matrices(db, [s.id for s in rows])
    return [
        _to_out(
            s,
            counts.get(s.id, 0),
            owner_active=bool(owners.get(s.owner_id, False)),
            route_matrix=matrices.get(s.id, "{}"),
        )
        for s in rows
    ]


@router.get("/{server_id}", response_model=ServerOut)
async def get_server(
    server_id: RowId,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> ServerOut:
    """One server by id, in the same shape as the list — the row an agent polls while wiring a tunnel.

    Owner-or-admin only: an id the caller cannot see and an id that does not exist both answer 404
    without saying which. A tombstoned server answers 200 here, badged `deleted: true`, because a
    deleted machine's row is what its owner needs to read afterwards; the mutation routes are the ones
    that refuse it, with 410. `routable` is the field to wait on after `POST /servers` or
    `regenerate-token`: it means enabled, live, an owner whose account may route (#292), and at least
    one model the server's availability mode
    lets through (#99), which is not the same as `model_count` reporting rows (#139 refuses a detected
    nested router by holding its count at 0).
    """
    server = await _get_owned(server_id, user, db, include_deleted=True)
    return _to_out(
        server,
        await _model_count(db, server),
        owner_active=await _owner_active(db, server),
        route_matrix=await load_matrix(db, server.id),
    )


@router.get("/{server_id}/models", response_model=list[ServerModelAvailabilityOut])
async def server_models(
    server_id: RowId,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> list[ServerModelAvailabilityOut]:
    """#99: the server's discovered models, each flagged available / blocked under the server's
    mode + selection, ordered by model id, with the row's warm-model `status` alongside. Tombstoned
    models (#88) are not listed, so this is what the engine currently offers, not every model ever
    seen. The bare `model_id` is what `model_selection` must list; `public_id` is the exact id a
    client sends to /v1 — but a blocked row still prints one, and sending it 404s like an unknown
    model, so read `available` rather than assuming presence means routable. Owner-or-admin only: a
    grantee of a shared server gets 404 here (#206 keeps a shared engine's inventory from its
    users), and a deleted server 410.
    """
    server = await _get_owned(server_id, user, db)
    rows = (
        await db.exec(
            select(ServerModel)
            .where(ServerModel.server_id == server_id, ServerModel.deleted_at.is_(None))
            .order_by(ServerModel.model_id)
        )
    ).all()
    return [
        ServerModelAvailabilityOut(
            model_id=sm.model_id,
            public_id=public_id(server.name, sm.model_id),
            status=sm.status,
            available=model_is_available(server, sm.model_id),
            source=sm.source,
        )
        for sm in rows
    ]


@router.get("/{server_id}/edits", response_model=list[ServerEditOut])
async def server_edits(
    server_id: RowId,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
    limit: int = Query(50, ge=1, le=200),
) -> list[ServerEditOut]:
    """Administrator edits this server received while its owner was not in the room (#243 D).

    One row per accepted change made by an actor who is **not** the owner — an owner editing their
    own server is not an event worth telling anyone about — newest first, carrying who did it, when,
    and what changed as plain sentences ("max concurrent 8 to 3", "took the server out of
    rotation"). Revocation, deletion and a forced re-probe appear here too, since those are admin
    levers an owner cannot see any other way. The actor's username is the one they had at the time,
    so renaming or deleting an account afterwards does not rewrite history.

    Owner-or-admin only, like the rest of this server's operating detail: a user the server is
    merely shared with gets 404. A tombstoned server still answers — its history is precisely what
    its owner and an admin need to be able to read after the fact, which is why the rows survive the
    anonymization instead of going with it.
    """
    server = await _get_owned(server_id, user, db, include_deleted=True)
    return [ServerEditOut(**row) for row in await edit_history(db, server.id, limit=limit)]


@router.get("/{server_id}/route-gaps", response_model=ServerRouteGapsOut)
async def server_route_gaps(
    server_id: RowId,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> ServerRouteGapsOut:
    """What this router currently refuses to send this server, and what it stopped believing (#924).

    The reason this route exists is an incident, not a feature request. On 2026-12-20 an engine answered
    one server-named request with a 200 whose body was an `error` object; #340 remembered that as a route
    gap, and from then on every request skipped this machine **before dispatch** — no ledger row, no
    queue time, no log line, because a skip that costs nothing is what makes the memory cheap (#233). The
    machine was healthy for one hour and forty-nine minutes and read as an idle one, and nothing an
    operator could open said why.

    `gaps` is what is being skipped now, oldest mark first. The age is how long the mark has stood (this
    process's uptime; the memory is never written to disk, so a restart empties both lists and the next
    attempt reads `never_tried`, #234 Part 2). A 404-shaped gap stands until an event drops it (#233); a
    200+error lie's gap expires after 15 minutes (#925), so `forgotten` can also name `expired` beside the
    other endings: an engine that moved, an operator's *Refresh models*, a deleted server row, or the route
    answering again.

    Owner-or-admin only, like this server's other operating detail: a user it is merely shared with gets
    404 (#141), and a tombstoned server 410s, since its memory went with the cascade and there is nothing
    left to report.
    """
    server = await _get_owned(server_id, user, db)
    return ServerRouteGapsOut(
        server_id=server.id,
        name=server.name,
        gaps=[ServerRouteGapOut(path=path, age_s=round(age, 1))
              for path, age in route_gaps.remembered(server.id)],
        forgotten=[ServerRouteGapForgottenOut(path=path, reason=reason)
                   for path, reason in sorted(route_gaps.forgotten_paths(server.id).items())],
    )


@router.get("/{server_id}/connect-instructions", response_model=ServerConnectOut)
async def connect_instructions(
    server_id: RowId,
    request: Request,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> ServerConnectOut:
    """How to connect this server's agent, without rotating its shown-once token (#62).

    For a tunnel server this returns a copy-pasteable Docker command with the tunnel token
    left as a placeholder — ``<PASTE_TUNNEL_TOKEN_FROM_CREATE>`` — so an agent that has lost the
    original secret is told to paste it (or call ``regenerate-token``) rather than this read
    silently minting a new one. `router_url` is the ``ws(s)://…/tunnel`` address the agent points
    at, derived from `public_url` or this request's host, and `container_name` is the name the
    command gives the container. A direct server needs no agent: `needs_agent` is false,
    `docker_command` is null, and the note says the router connects to the engine itself — the
    `router_url` it returns is then not something direct mode uses. Owner-or-admin only (404),
    and a deleted server answers 410.
    """
    server = await _get_owned(server_id, user, db)
    settings = get_settings()
    router_url, derived = tunnel_ws_url_with_source(settings, request)
    cname = container_name(settings, server.name, server.id)
    if server.connect_mode == ConnectMode.tunnel:
        command = generate_docker_command(
            settings,
            "<PASTE_TUNNEL_TOKEN_FROM_CREATE>",
            server.engine_url,
            request,
            server_name=server.name,
            server_id=server.id,
        )
        note = (
            "Run this on the inference host. Replace <PASTE_TUNNEL_TOKEN_FROM_CREATE> with the "
            "tunnel_token returned when the server was created; if it is lost, call "
            "regenerate-token to mint a fresh one (that invalidates the previous token). "
            + " ".join(tunnel_command_warnings(router_url, server.engine_url))
        )
        warning = PUBLIC_URL_DERIVED_WARNING if derived else None
        if warning:
            note = f"{note} {warning}"
        return ServerConnectOut(
            server_id=server.id, name=server.name, connect_mode=server.connect_mode,
            engine_url=server.engine_url, router_url=router_url, needs_agent=True,
            container_name=cname, docker_command=command, note=note,
            router_url_from_request=derived, router_url_warning=warning,
        )
    note = "Direct mode: no agent is required — the router connects to engine_url directly."
    return ServerConnectOut(
        server_id=server.id, name=server.name, connect_mode=server.connect_mode,
        engine_url=server.engine_url, router_url=router_url, needs_agent=False,
        container_name=cname, docker_command=None, note=note,
    )


@router.patch("/{server_id}", response_model=ServerOut)
async def update_server(
    server_id: RowId,
    payload: ServerUpdate,
    request: Request,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> ServerOut:
    """Change a server's settings — a partial edit, and a refusal that writes nothing at all.

    Owner-or-admin (404 for anything else), 410 on a tombstone. Only the fields in the body are
    touched, and each follows replace semantics: `model_selection` replaces the list (`[]` clears it),
    `share_user_ids` replaces the grant set, `upstream_api_key` replaces the stored key and `""` clears
    it, `display_name` `""` clears the label. Sending `protocols` is a 422, not a no-op: the wire a
    server speaks is what its engine's probe reports and nobody pins it (#239).

    **On a server you do not own, #243 bounds what an administrator may do, and the check runs before
    any column is written.** Refused 403, with every offending field named: `engine_url`,
    `upstream_api_key`, and anything that asks more of someone else's machine — a
    higher `max_concurrent`, a node moved up `fast → auto → slow`, single-model mode off (#98), the
    nested-router gate open (#139), a hidden model made routable (#99), `enabled` going 0→1 (#194).
    Accepted: `name` and `display_name` (#243 B2 — a fleet is identified by its names), a lower cap, a
    less preferred node, single-model on, the gate closed, models hidden, `enabled` off. Sharing keeps
    #141's rule on top: an admin may narrow it and never widen it, and a grant id naming an unknown,
    disabled or tombstoned account is 422 before anything is written. An echoed field is not an edit, so
    the read-modify-write round trip an agent does still applies its narrowing changes. A #693 sharing
    schedule falls under the same rule, judged on minutes rather than on window lists: the proposed
    schedule may share no minute the current one did not, so an hour can be cut from someone else's
    window and cannot be added to it, and clearing the schedule (which shares everything) is refused.

    Two edits re-probe a direct engine: an `engine_url` change and a #139 override flip both force a full
    discovery, so a cached verdict — a nested-router refusal, stale context lengths — cannot follow the
    server onto a new URL. Both run inside this call, so the response's `nested_router` (#296) is the
    verdict *after* the edit: opening the gate answers `allowed`, closing it answers `refused`, and a
    server nobody has ever probed answers `null` rather than implying either. An `engine_url` change also
    recomputes `insecure_transport` (#284), so moving
    to `https://` clears the badge and moving back to `http://` on a public host sets it again. `enabled: true` is refused 409 while the owner's account is inactive (#142).
    An accepted foreign edit records an audit row and notifies the owner (#243 D); read it back at
    `GET /{id}/edits`. Returns the server in the list's shape.
    """
    server = await _get_owned(server_id, user, db)
    # #243: everything an admin may not do to someone else's server is refused BEFORE any column is
    # touched, so a partly-valid payload writes nothing at all. Sharing is checked separately below
    # (#141 owns that rule and its wording). The #434 lever needs no pre-resolution here: `ServerChanges`
    # carries its three states as they are, and the authority gate resolves `"default"` against this
    # server's engine family before judging it.
    # #693: parsed before any gate runs, so a schedule that cannot be stored is this door's 422 rather
    # than a write half-applied and a 403 about something else. `None` is "the body says nothing about
    # the schedule"; `"[]"` is a real instruction and clears it.
    windows_blob = _windows_json(payload.share_windows)
    changes = ServerChanges(
        name=payload.name.strip() if payload.name is not None else None,
        display_name=payload.display_name,
        engine_url=payload.engine_url,
        max_concurrent=payload.max_concurrent,
        node_type=payload.node_type,
        single_model_mode=payload.single_model_mode,
        residency_enabled=payload.residency_enabled,
        stream_to_upstream=payload.stream_to_upstream,
        allow_nested_router=payload.allow_nested_router,
        model_access_mode=payload.model_access_mode,
        model_selection=payload.model_selection,
        share_scope=payload.share_scope,
        share_user_ids=payload.share_user_ids,
        share_windows_json=windows_blob,
        enabled=payload.enabled,
        upstream_api_key=payload.upstream_api_key,
    )
    refusal = await foreign_edit_refusal(db, server, user.id, changes)
    if refusal is not None:
        raise HTTPException(status_code=403, detail=refusal)
    before = await snapshot(db, server)
    # #141: an admin editing someone else's server may narrow sharing (tighten the scope,
    # drop grantees) but never widen it; owners are unconstrained. #693 adds the schedule to the same
    # check, where "narrower" is judged on minutes rather than on window lists (ruling 24662 ¶2).
    if windows_blob is not None or payload.share_scope is not None or payload.share_user_ids is not None:
        error = await sharing_widen_check(
            db, server, user.id, payload.share_scope, payload.share_user_ids, windows_blob
        )
        if error is not None:
            raise HTTPException(status_code=403, detail=error)
        # #168 gap 3: grant targets are validated BEFORE any write — an unknown id gets a
        # clean 422 instead of an FK crash at commit, and tombstoned/disabled accounts get a
        # 422 instead of landing as ghost grants (rows that resolve to nobody). Rejected
        # edits never reach the grant-replacement block, so previous grants stay untouched.
        if payload.share_user_ids is not None:
            target_error = await validate_share_targets(db, payload.share_user_ids)
            if target_error is not None:
                raise HTTPException(status_code=422, detail=target_error)
    url_verdict: EngineUrlVerdict | None = None  # #284: badged after the write actually lands
    if payload.name is not None:
        new_name = payload.name.strip()
        # Grandfathered names (e.g. ones with spaces) may stay; a new/changed name must be
        # a slug so the `server/model` namespace can never contain the `/` separator (§6.5).
        if new_name != server.name and not is_slug(new_name):
            raise HTTPException(status_code=422, detail=f"Server name: {SLUG_HINT}")
        # A peer's row is named after the peer's handle, so it cannot be renamed here at all
        # (#1177 part 3): two spellings of one namespace root would resolve differently on the wire.
        refusal = federated_rename_refusal(server, new_name)
        if refusal is not None:
            raise HTTPException(status_code=409, detail=refusal)
        # Active-scoped uniqueness: a changed name cannot collide with another live server, nor
        # take a live account's username (#207 — `<username>/<profile>` is the same namespace).
        if new_name != server.name:
            taken = await server_name_taken(db, new_name, exclude_id=server.id)
            if taken is not None:
                raise HTTPException(status_code=409, detail=taken)
        server.name = new_name
    # #207: the label is decoration, so unlike a name it takes no slug check, no uniqueness check
    # and no re-discovery: None leaves it, "" clears it back to no label, a value replaces it.
    # Attribution is untouched either way — RequestLog rows key on server_id, not on either string.
    if payload.display_name is not None:
        server.display_name = payload.display_name or None
    if payload.engine_url is not None and payload.engine_url != server.engine_url:
        # A peer's row dials the peer's own address, which the Peers page owns (#1177 part 3).
        refusal = federated_address_refusal(server, payload.engine_url)
        if refusal is not None:
            raise HTTPException(status_code=409, detail=refusal)
        if server.connect_mode == ConnectMode.direct:
            verdict = _validate_direct_url(payload.engine_url)  # SSRF guard (§11)
            # #284: the badge follows the URL, so http→https clears it and https→http sets it. A
            # tunnel row keeps False: its URL is dialed locally, so the scheme says nothing about
            # what the router puts on a public path.
            server.insecure_transport = verdict.insecure_transport
            server.engine_address_public = verdict.public
            url_verdict = verdict
        else:
            # #951: a tunnel row's URL still reaches the operator as a command, through
            # `regenerate-token` and `connect-instructions`, so a re-pointed tunnel row is checked for shape
            # even though this router will never dial it.
            _validate_tunnel_url(payload.engine_url)
        server.engine_url = payload.engine_url
    if server.connect_mode == ConnectMode.tunnel:
        # #1039: a tunnel row's insecure badge tracks the generated ROUTER_URL scheme.
        server.insecure_transport = tunnel_router_url_insecure(get_settings(), request)
    if payload.max_concurrent is not None:
        server.max_concurrent = payload.max_concurrent
    if payload.node_type is not None:
        server.node_type = payload.node_type
    if payload.share_scope is not None:
        server.share_scope = payload.share_scope
    # #693: the schedule is replaced whole, like the grant set beside it — `[]` clears it back to "no
    # schedule", which shares every minute the deleted windows held closed (and is therefore a widening
    # on a foreign server, refused above rather than applied and then logged).
    if windows_blob is not None:
        server.share_windows_json = windows_blob
    # #99: availability control. Mode is switched directly; the selection is REPLACED
    # ([] clears it). Selection ids are bare engine ids as this server advertises them.
    if payload.model_access_mode is not None:
        server.model_access_mode = payload.model_access_mode
    if payload.model_selection is not None:
        server.model_selection_json = json.dumps(payload.model_selection)
    if payload.single_model_mode is not None and payload.single_model_mode != server.single_model_mode:
        # #98 admission flag, stamped as the owner's (#255). The stamp follows the *change* and
        # not the field: a read-modify-write round trip that echoes `single_model_mode` back is
        # not a decision being re-made — #243's precedent that an echoed field is not an edit —
        # and stamping on an echo would silently opt a server out of inference forever. Naming a
        # value the router does not already hold is a decision, so it is final from here on.
        server.single_model_mode = payload.single_model_mode
        server.single_model_human_set_at = utcnow()
    if payload.residency_enabled is not None and payload.residency_enabled != server.residency_enabled:
        # #439: the acting half of #165's residency rule, per machine. The write follows the change
        # for the same reason #243 established for `single_model_mode` — an echoed field in a
        # read-modify-write round trip is not a decision — and there is no stamp to set, because
        # unlike #255's flag nothing here is ever inferred. It takes effect on the next dispatch:
        # residency is consulted per request, so no cache or background cycle has to notice.
        server.residency_enabled = payload.residency_enabled
    if payload.stream_to_upstream is not None:
        # #434: written after the gate above, like every other field. `"default"` writes NULL — the
        # column's third state, and the only spelling that reaches it, because two booleans cannot say
        # "the engine family decides". No ownership stamp is needed: unlike #255's inferred flag there is
        # no later inference here that a save could retire, and the lever is read per request, so the next
        # dispatch is the only thing that has to notice.
        server.stream_to_upstream = (
            None if payload.stream_to_upstream == "default" else payload.stream_to_upstream
        )
    # #192/#239: there is no protocol write here any more. `protocols` is refused by the request
    # schema before this handler runs, because a hand-set dialect could only ever be overwritten by
    # the next re-probe — and a forced refresh that quietly replaces it was the bug #239 removed.
    # Discovery's fingerprint cycle is the only writer of the column.
    # #139: flipping the nested-router override is a discovery decision, not just a row flag, so it
    # joins the field set (#328) whose change re-runs the probe in either direction.
    if payload.allow_nested_router is not None and payload.allow_nested_router != server.allow_nested_router:
        server.allow_nested_router = payload.allow_nested_router
    enabled_flip = False
    if payload.enabled is not None:
        # Manual on/off toggle (#33), guarded on the flip rather than on the field, so an admin doing
        # a read-modify-write round trip of an already-enabled server (which echoes `enabled: true`
        # back) still gets their narrowing or operational edit: only a real 0→1 costs someone else's
        # resources, and that is the owner's call (#194).
        #
        # #292 puts the account guard on the same condition. Since the suspension writes nothing to
        # the fleet, `enabled: true` with `owner_active: false` is an ordinary state rather than a
        # contradiction, and a caller echoing it back is not putting anything into rotation — refusing
        # that would block an unrelated operational edit on a row that is already enabled. A real 0→1
        # still refuses, so whoever suspended an account cannot bring its fleet back through this
        # field, and the explicit `POST /enable` has no echo to reason about: it always intends a 0→1.
        if payload.enabled and not server.enabled:
            _enable_needs_owner(server, user)
            # The ownership check comes first: telling an admin to reactivate the owner would imply
            # they could then enable it themselves.
            if not await owner_account_active(db, server.owner_id):
                raise HTTPException(
                    status_code=409,
                    detail="Cannot enable this server: its owner's account is disabled. Reactivate the user first.",
                )
            # #277: this field is the third enable surface, so the private-address switch is
            # enforced here too. Without it a caller could put a private-target row back with a
            # PATCH while the switch that forbids dialing it is off.
            refusal = await enable_refusal(db, server)
            if refusal is not None:
                raise HTTPException(status_code=409, detail=refusal)
        enabled_flip = server.enabled != payload.enabled
        server.enabled = payload.enabled
        if payload.enabled:
            cleared_on_enable(server)
    if payload.upstream_api_key is not None:
        # "" clears the stored key; a non-empty value replaces it; None leaves it be.
        server.engine_api_key_enc = (
            encrypt_engine_key(payload.upstream_api_key) if payload.upstream_api_key else None
        )
    db.add(server)
    await db.commit()

    # #284: logged after the commit, because the exposure is a fact about the saved row and a later
    # refusal in this handler must not leave a warning about an edit that never happened. Key state is
    # read afterwards too — the same request may have just set or cleared the engine key.
    if url_verdict is not None:
        note_insecure_transport(server.name, url_verdict, carries_key=bool(server.engine_api_key_enc))

    if enabled_flip:
        # #406: the PATCH `enabled` field is the third surface of the same switch, so it cuts the same
        # way. Done after the commit for the reason #284 states beside the line above — a later refusal
        # in this handler must not leave an action recorded for an edit that never landed.
        if server.enabled:
            return_to_service(server_id)
        else:
            take_out_of_service(
                server_id,
                reason="operator switch" if server.owner_id == user.id else "administrator")

    if payload.share_user_ids is not None:
        await db.exec(delete(ServerUser).where(ServerUser.server_id == server_id))
        for uid in payload.share_user_ids:
            if uid != server.owner_id:
                db.add(ServerUser(server_id=server_id, user_id=uid))
        await db.commit()

    # An accepted edit that could have moved the engine's answers re-triggers discovery the same way
    # *Refresh models* does (#328) — the full forced re-probe, not a cheaper partial check: it
    # re-fingerprints the endpoint, re-reads every model's context and capabilities, and re-runs
    # #197's route battery. A cached verdict — e.g. a nested-router refusal — must not follow the
    # server onto its corrected URL, and the #139 override drives the same probe in either
    # direction: True routes an explicitly-nested server immediately, False reinstates the refusal
    # (models tombstoned, failed-probe backoff resumes).
    #
    # The gate is reachability, not `connect_mode` (#636). A tunnel engine is reachable whenever its
    # agent is connected — that is the path the *Refresh models* button already uses on those cards —
    # and gating on direct instead meant an operator who loaded a model on a tunnel host and saved
    # the row kept routing on the cached list until they pressed the button themselves. With the
    # agent away there is genuinely nobody to ask, and the row is saved anyway: the edit lands, and
    # the log line below is what says the engine was not re-asked and why.
    if engine_answers_may_have_moved(before, server):
        if engine_can_be_asked_now(server):
            await discover_server(server_id, force_reprobe=True)
            await db.refresh(server)
            # #413: a save that moved where the engine answers is a machine to measure again —
            # backgrounded, and refused quietly when the machine is busy or its budget is spent.
            benchmark.schedule_auto_benchmark(server.id, user_id=user.id)
        else:
            log.info("reprobe_deferred_agent_offline", server_id=server_id,
                     server_name=server.name, source="rest-patch")
    # #243 D: an accepted change to someone else's server leaves a record and a notification. The
    # snapshot was taken before the write, so the summary states old → new rather than guessing.
    await record_edit(db, server, user, describe(before, changes), source=EDIT_SOURCE_REST)
    return _to_out(
        server,
        await _model_count(db, server),
        owner_active=await _owner_active(db, server),
        route_matrix=await load_matrix(db, server.id),
    )


@router.post("/{server_id}/regenerate-token", response_model=ServerCreated)
async def regenerate_token(
    server_id: RowId,
    request: Request,
    user: User = Depends(require_active_account),
    db: AsyncSession = Depends(session_scope),
) -> ServerCreated:
    """Mint a fresh tunnel token and the Docker command to run it — the owner's lever alone (#243 A).

    Answers like `POST /servers`, with the new `tunnel_token` and `docker_command` shown once. The old
    token stops authenticating and the live agent socket is closed immediately, so the inference host
    must be re-run with the returned command: this is the repair path when a token is lost, not a
    read. It is deliberately **not** available to an administrator, even though `revoke` is — minting
    invalidates the credential the owner's agent holds, drops their running connection, and hands a
    command for their machine to somebody else. 403 for a non-owner, 400 for a direct server (it has no
    token), 404 for a server the caller cannot see, 410 for a tombstone, and 403 for the owner while
    their own account is deactivated (#292: a suspended account may not issue a new way to run work —
    `POST /{id}/revoke` still is, because that only stops things).
    """
    server = await _get_owned(server_id, user, db)
    # #243 A: minting a token is not an admin lever. `revoke` below stays open to an admin because
    # it only stops the server; regeneration creates a credential and the command to run it.
    refusal = token_mint_refusal(server, user.id)
    if refusal is not None:
        raise HTTPException(status_code=403, detail=refusal)
    if server.connect_mode != ConnectMode.tunnel:
        raise HTTPException(status_code=400, detail="Only tunnel servers have tokens")
    settings = get_settings()
    token = generate_tunnel_token()
    server.tunnel_token_hash = hash_token(token)
    server.insecure_transport = tunnel_router_url_insecure(settings, request)
    db.add(server)
    await db.commit()
    await db.refresh(server)
    await _close_live(server_id)  # force the agent to reconnect with the new token
    command = generate_docker_command(settings, token, server.engine_url, request)
    _, derived = tunnel_ws_url_with_source(settings, request)
    model_count = await _model_count(db, server)
    return ServerCreated(
        **_to_out(
            server,
            model_count,
            owner_active=await _owner_active(db, server),
            route_matrix=await load_matrix(db, server.id),
        ).model_dump(),
        tunnel_token=token,
        docker_command=command,
        router_url_from_request=derived,
        router_url_warning=PUBLIC_URL_DERIVED_WARNING if derived else None,
    )


@router.post("/{server_id}/revoke", response_model=ServerOut)
async def revoke_server(
    server_id: RowId,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> ServerOut:
    """Invalidate a tunnel server's token and cut its agent off — a kill switch that creates nothing.

    The stored hash is cleared and the status set offline, so the agent cannot reconnect until its
    owner mints a fresh token, and a live socket is closed now rather than at the next handshake. This
    stays an administrator's lever on purpose (#243 A): it stops a misbehaving or abusive server without
    negotiating with its owner, because it invalidates a credential instead of issuing one — the
    opposite of `regenerate-token`, which is owner-only. It leaves `enabled` alone, so the server is still
    configured and appears in the list; `disable` is the routing switch and `revoke` is the connection one
    (#245). Owner-or-admin, 410 on a tombstone; a direct server has no token to revoke. An admin's revoke
    is recorded and announced to the owner (#243 D).
    """
    server = await _get_owned(server_id, user, db)
    server.tunnel_token_hash = None  # old token no longer authenticates
    server.status = ServerStatus.offline
    db.add(server)
    await db.commit()
    await db.refresh(server)
    await _close_live(server_id)
    # #243 D: revocation is deliberately still an admin lever — it stops a server without taking it
    # over — so it is recorded, and the owner learns their machine was switched off.
    await record_edit(db, server, user, [], source=EDIT_SOURCE_REST, action="revoked its tunnel token: its agent can no longer connect")
    return _to_out(
        server,
        await _model_count(db, server),
        owner_active=await _owner_active(db, server),
        route_matrix=await load_matrix(db, server.id),
    )


def _enable_needs_owner(server: Server, user: User) -> None:
    """#194: putting a server back into rotation is the owner's decision, not the admin's.

    Ownership gates *reads* (``_get_owned``) and this gates the one direction that spends
    someone else's resources. An admin may take a server **off** the cluster — disable,
    un-share, revoke, delete — because that protects the fleet and needs no consent from the
    owner; turning it on adds load to a machine whose owner was not part of the decision, so
    every enable surface (REST ``/enable``, the PATCH ``enabled`` field, the SSR switch)
    refuses a non-owner. Disable stays allowed for an admin.
    """
    if server.owner_id != user.id:
        raise HTTPException(
            status_code=403,
            detail="Only the server's owner can enable it. An admin may disable or un-share a "
                   "server the router should not use, but re-enabling spends its owner's "
                   "resources.",
        )


async def _set_enabled(server_id: int, user: User, db: AsyncSession, enabled: bool) -> ServerOut:
    """Flip the manual on/off switch (#33), which **cuts** rather than drains (#406).

    Disabling gates routing via eligibility, ends the machine's hold on its parked waiters, and ends its
    conversation residency; the request already running keeps its slot and finishes untouched. It does not
    drop the tunnel socket (#245), and re-enabling restores candidacy without re-admitting anything — the
    waiters the cut released each got their answer at the instant of the switch.
    Only the owner may re-enable (#194 — an admin may disable a foreign server, never enable
    it), and enabling is refused while the server's owner account is inactive (#142's "no user,
    no server" kept as a guard after #292 removed the cascade write: whoever suspended an account
    must not put its fleet back in rotation through this switch). Enabling is also refused while
    the private-engine URL switch is off and this row's engine URL aims at the private tier
    (#277), on every enable surface including this one: turning the switch off is a revocation,
    and an enable that ignored it would undo the revocation one switch at a time. The ownership
    check comes first: telling an admin to reactivate the owner would imply they could then enable
    it themselves."""
    server = await _get_owned(server_id, user, db)
    if enabled:
        _enable_needs_owner(server, user)
    if enabled and not await owner_account_active(db, server.owner_id):
        raise HTTPException(
            status_code=409,
            detail="Cannot enable this server: its owner's account is disabled. Reactivate the user first.",
        )
    if enabled:
        # #277: the other half of the same gate. An owner may hold their own switch off, but no
        # surface may put a row back whose engine URL the private-address switch now forbids — the
        # router would be dialing an address its own policy says it must not.
        refusal = await enable_refusal(db, server)
        if refusal is not None:
            raise HTTPException(status_code=409, detail=refusal)
    was_enabled = server.enabled
    server.enabled = enabled
    if enabled:
        # A row the guard had stopped is now the owner's decision, so the guard's claim on it ends.
        cleared_on_enable(server)
    db.add(server)
    await db.commit()
    await db.refresh(server)
    # #406: the switch is now a cut, not a gate. A real 1→0 ends this machine's hold on everybody —
    # its parked waiters are released and its conversation residency ends — while the request already
    # running on it finishes untouched. A real 0→1 reverses the flag only: the waiters the cut released
    # got their answer at the instant of the switch, so nothing is re-admitted here.
    if not enabled and was_enabled:
        take_out_of_service(
            server.id,
            reason="operator switch" if server.owner_id == user.id else "administrator")
    elif enabled and not was_enabled:
        return_to_service(server.id)
    # #328: an enable is a save, so it re-asks the engine the questions *Refresh models* asks. A row
    # that sat disabled got no fresh answer while it was off — its models, context lengths and route
    # verdicts are as old as the switch — and putting it back into rotation is when the operator wants
    # them current. The off direction asks nothing: no request routes to a disabled server, so a probe
    # would spend engine time (and on a single-model-mode card, a model swap) for nothing. A disabled row
    # gets nothing periodic while it is off — the health loop probes only an enabled server and is the
    # router's only periodic discovery caller (#937), which is why its model rows, context lengths and
    # route verdicts are as old as the switch — so #1044 ruled that the enable itself asks whenever the
    # engine can be asked: a direct row always, a tunnel row while its agent is connected and can answer,
    # and neither with the agent away, where there is nobody to ask.
    if enabled and not was_enabled and engine_can_be_asked_now(server):
        await discover_server(server_id, force_reprobe=True)
        await db.refresh(server)
    # #243 D: an admin switching a foreign server off is the one enable/disable direction they own
    # (#194), so it is recorded — an owner who sees `disabled` on their card can read who did it.
    # A repeated disable of an already-disabled server changed nothing, so it announces nothing.
    if not enabled and was_enabled:
        await record_edit(
            db, server, user, [], source=EDIT_SOURCE_REST, action="took it out of rotation: only its owner can put it back"
        )
    return _to_out(
        server,
        await _model_count(db, server),
        owner_active=await _owner_active(db, server),
        route_matrix=await load_matrix(db, server.id),
    )


@router.post("/{server_id}/enable", response_model=ServerOut)
async def enable_server(
    server_id: RowId,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> ServerOut:
    """Put the server back into rotation — the owner's decision, nobody else's (#194).

    An enable spends capacity on a machine whose owner was not part of the decision, so every enable
    surface refuses a non-owner, admin included, with 403; the directions that *remove* load — disable,
    un-share, revoke, delete — are administrator levers because they protect the fleet and need no
    consent. Also refused 409 while the owner's account is inactive (#142: deactivation cascades to their
    servers, and reactivating the account does not re-enable them — each server comes back deliberately).
    Enabling makes the server a routing candidate again without touching its agent, its models or its
    in-flight work, and without re-admitting anything: #406's cut released this machine's waiters, so the
    row becoming eligible again is what brings traffic. Already-enabled is accepted and changes
    nothing. A real 0→1 re-probes the engine whenever it can be asked (#328, #636, #1044): always for
    a direct server, and for a tunnel server whose agent is connected. A row that sat disabled got no
    fresh answer while it was off, so the response carries the answers this call just re-asked rather
    than the stale ones; with a tunnel agent away no probe is attempted and the enable succeeds on the
    cached list.
    """
    return await _set_enabled(server_id, user, db, True)


@router.post("/{server_id}/disable", response_model=ServerOut)
async def disable_server(
    server_id: RowId,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> ServerOut:
    """Take the server out of routing — owner or administrator (#194), and it is not a connection cut.

    Disabling flips the manual switch (#33), gates eligibility, and **cuts** what was already heading
    here (#406, reversing #124): no new request is routed, callers parked in this machine's queue are
    released — awarded another server where one can serve them, refused with `503 server_offline` where
    none can — and its conversation residency ends. The one thing preserved is the request already
    running: it keeps its slot and finishes without an error. A tunnel agent stays connected (#245 — the
    switch is about routing, not about the socket; `revoke` is the one that severs it), while the router
    asks that engine nothing while the switch is off: no health probe and no discovery pass, so its
    status, its `last_seen_at` and its model rows stop moving until something else asks (#937, ruling A).
    An admin may disable a server they
    do not own and cannot re-enable it, and the change is recorded as a server edit so the owner can read
    who did it and when (#243 D). Repeated disables of an already-disabled server change and announce
    nothing. Owner-or-admin to reach the row at all, 410 on a tombstone.
    """
    return await _set_enabled(server_id, user, db, False)


@router.post("/{server_id}/refresh", response_model=ServerOut)
async def refresh_server(
    server_id: RowId,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> ServerOut:
    """Force a full model re-probe now, on demand (#81).

    Discovery normally rides the health-check cadence and only enriches models it has not seen
    before. This forces a complete re-probe. What that rewrites, in full — the button used to promise
    less than it did (#239):

    - the engine family and version (#87), and context length and the engine-reported capabilities for
      **every** advertised model (#84, #85), so a window the engine published once cannot stay blank;
    - the server's **wire protocols** (#192): the probe battery re-runs and its answer replaces what
      is stored. This is now the only writer of that column — a hand-set protocol pin has been
      removed, so there is nothing here to overwrite (#239);
    - each model row's per-door ``embedding`` observation, re-derived from the origin's answers. A
      door this cycle cannot decide is **withdrawn** rather than kept, so a stale ``false`` stops
      excluding a door the engine regained. The operator's ``declared`` tags are untouched and still
      outrank the observation;
    - models the engine stopped advertising are tombstoned (#88), and ones that reappeared revive.

    What it deliberately leaves alone: model params (#150), cost columns (#162), the availability
    mode (#99), share scope, and the operator's declared capabilities — a re-probe asks the engine,
    it does not reset what a person set.

    Returns the refreshed server with its updated `model_count`: that count is what the server's
    availability mode makes routable (#99), so a disabled server reports 0. A 502
    ``Engine unreachable; refresh failed`` covers three different causes — a transport failure, a
    non-200 answer from ``/v1/models`` (a wrong engine key answers 401 there), and the nested-router
    refusal (#139), where the engine is reachable but was rejected. Only that last one moves the
    server here: it is set degraded and its cached models are tombstoned. A transport failure leaves
    the status untouched, because the health loop owns the degraded transition after enough
    consecutive failures (§11) and one blip must not flap a server out of routing.

    A 403 precedes every one of those when the server's owner account is deactivated (#292): the
    router does not contact a suspended account's engine at all, so answering 502 would describe a
    call that never happened and invite a retry against an address that cannot change on its own.
    """
    server = await _get_owned(server_id, user, db)
    if not await owner_account_active(db, server.owner_id):
        # #292: the router never dials a suspended account's engine — the health loop skips it and
        # discovery refuses it — so this must answer 403 rather than fall through to the 502 below.
        # A 502 here would say the engine did not answer, which is a claim about a machine nobody
        # contacted, and it would send a client retrying an address that cannot change on its own.
        raise HTTPException(
            status_code=403,
            detail="The account that owns this server is deactivated, so the router does not probe "
                   "its engine. An administrator has to reactivate the account first.",
        )
    if not await discover_server(server_id, force_reprobe=True):
        raise HTTPException(status_code=502, detail="Engine unreachable; refresh failed")
    await db.refresh(server)
    # #243 D: a forced re-probe by someone else rewrites the owner's rows — context lengths,
    # capabilities, tombstoned models, the observed protocol set — so it is recorded even though no
    # operator setting was edited.
    await record_edit(
        db, server, user, [], source=EDIT_SOURCE_REST, action="forced a model re-probe: the engine's answers rewrote its model rows"
    )
    return _to_out(
        server,
        await _model_count(db, server),
        owner_active=await _owner_active(db, server),
        route_matrix=await load_matrix(db, server.id),
    )


@router.post("/{server_id}/benchmark", response_model=BenchmarkOut)
async def benchmark_server_model(
    server_id: RowId,
    body: BenchmarkRequest,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> BenchmarkOut:
    """Measure what one model costs on this machine, now, on demand (#413).

    Three identical round trips of one fixed prompt, timed against this server:

    - **first answer** — the prompt with ``max_tokens: 1``. Pays any model load the engine had to do,
      plus a cold prefill of this prompt (traffic never put its prefix in the cache, because nobody
      sent it);
    - **resident answer** — the same request asked again immediately, paying neither. The difference
      between the two **is** the term #381's hand-over ruling has never had a number for: the load and
      the prefix cache a swap discards;
    - **generate answer** — the same prompt with a fixed output size, whose difference from the second
      is a decode rate measured on a job every machine is given the same way.

    The job's shape (prompt size, output size) is the router's settings, not the caller's, because a
    benchmark is only comparable across machines if every machine is asked the same question — which is
    what #411's calibration needs. Nothing about the prompt or the reply is stored, only its size and
    the timings.

    **Measured is not observed, and the response says so on its own row.** `observed_load_ms` is this
    pair's median load from live traffic as it stood at the moment of the run; the measured figures are
    what the machine said when nothing was waiting. Every figure the routing work spends a decision on
    is a figure *about* contention, so the two are returned side by side and never averaged.
    `start_state` (#397's vocabulary) is what decides whether the first answer includes a load at all.

    A press is a load, so the guards are part of the contract. It is refused with **422** for a model
    this server does not advertise — measuring a name the engine does not have would report a figure
    for nothing; **409** while the machine has anything in flight or queued, because it is the owner's
    traffic that would pay for the slot; and **429** once the machine has taken its bound of presses in
    the rolling 24 hours (#338 is the reason that bound exists). The pair is held on the warm gate's own
    probe lock, so same-model arrivals wait behind the run rather than being refused, and a run that
    real traffic interrupts mid-measurement is stored with `ok` false and a `note` saying so — its
    unfinished figures are not reported as a cost.

    A run that *reached* the engine and was answered 5xx is stored and returned as an incomplete
    measurement rather than an HTTP error: "the engine answered 500 in 20 ms" is a fact about this pair,
    and a caller who asked for a benchmark is the right reader of it. Refusals above store nothing,
    because a refused press costs no engine time and recording it would let a hammering loop exhaust
    the very budget that bounds engine minutes.

    A 403 precedes all of them when the owner account is deactivated (#292): the router does not dial a
    suspended account's engine, so every figure below would describe a call nobody made.
    """
    server = await _get_owned(server_id, user, db)
    if not await owner_account_active(db, server.owner_id):
        raise HTTPException(
            status_code=403,
            detail="The account that owns this server is deactivated, so the router does not ask its "
                   "engine anything. An administrator has to reactivate the account first.",
        )
    try:
        row = await benchmark.run_benchmark(db, server, body.model, user_id=user.id)
    except benchmark.BenchmarkRefused as refused:
        # The status code is the refusal's own, because the three answers differ: wait and ask again,
        # raise the bound, or stop asking about a model this machine does not serve.
        raise HTTPException(status_code=refused.status_code, detail=refused.message) from None
    await record_benchmark_press(db, server, user, body.model, source=EDIT_SOURCE_REST)
    return BenchmarkOut(
        id=row.id, requested_by=row.requested_by,
        server_id=row.server_id, model_id=row.model_id, at=row.at, ok=row.ok, status=row.status,
        note=row.note, prompt_chars=row.prompt_chars, output_tokens=row.output_tokens,
        start_state=row.start_state, observed_load_ms=row.observed_load_ms,
        first_answer_ms=row.first_answer_ms, resident_answer_ms=row.resident_answer_ms,
        generate_ms=row.generate_ms, prompt_tokens=row.prompt_tokens,
        completion_tokens=row.completion_tokens,
        **benchmark.derived(row),
    )


@router.delete("/{server_id}", status_code=204)
async def delete_server(
    server_id: RowId,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> Response:
    """Tombstone a server: it stops existing to routing, its history keeps existing (§16.8, 204).

    The row survives with `deleted_at` stamped so `ServerMetrics` and request attribution keep pointing
    at it, while the operational state goes: the tunnel token and stored engine key are wiped, the dial
    target is cleared, discovered model rows, share grants, connection pins and sticky response state are
    dropped, and the live agent socket is closed at once so queued and in-flight tunnel requests fail
    instead of lingering (#168). The friendly name stays on the tombstone so the history reads
    correctly, and the active-scoped name index releases it for reuse. No permanent purge exists in v1.

    Owner-or-admin; 204 again on an already-deleted server, so a retry is harmless, while PATCH and the
    action routes answer 410. Deleting an account tombstones its servers and profiles through this same
    path (#142, #168). An administrator deleting someone else's machine is the one foreign action its
    owner cannot see coming and cannot undo, so it is recorded and announced (#243 D) and
    `GET /{id}/edits` stays readable afterwards.
    """
    server = await _get_owned(server_id, user, db, include_deleted=True)
    refusal = federated_delete_refusal(server)
    if refusal is not None:
        raise HTTPException(status_code=409, detail=refusal)
    await tombstone_server(db, server.id)  # #168 gap 1: tombstone now also closes the live tunnel socket
    await db.commit()
    # #243 D: deletion is an admin lever an owner cannot undo and cannot see coming, so it is the
    # most important foreign action to record. The row survives the tombstone (analytics keeps the
    # server), and `/edits` stays readable with `include_deleted`, so this is findable afterwards.
    await record_edit(db, server, user, [], source=EDIT_SOURCE_REST, action="deleted the server (tombstone)")
    return Response(status_code=204)
