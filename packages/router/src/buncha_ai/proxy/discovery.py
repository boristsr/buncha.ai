"""Model discovery (§6.6, §6.9) — GET /v1/models per server, cached in ServerModel.

Triggered on tunnel connect / direct-server creation and on the health-check cadence
(§11). Load-state is normalized to ready/loading/unloaded (decision D3) from what the
engine actually said — its own statement on the list entry, or its native endpoint, read
on every cycle for the families that publish one (#227). A cycle that observes no verdict
leaves the stored one alone; §6.9's `ready` default is only ever applied to a row the
router has just created. On the engine-fingerprint cadence (#87) a cycle also
(re-)detects the engine family, refuses nested routers (#139), records the wire protocols
the origin answers (#192), what each of those doors cannot carry (#64), and infers
single-model mode from the evidence this cycle saw (#255); ordinary cycles leave those
verdicts cached — and leave any admin protocol override or declared capability tag pinned.

A refused `GET /v1/models` no longer ends a cycle by itself (#523): when the engine family was detected
and its adapter can name models from an endpoint the engine *does* answer, or states the one model that
family ships, the cycle continues on those ids and stamps them `ServerModel.source = inferred` so each
row says which side made it. An engine this router cannot classify, or one that refused for any reason
other than an absent route — a 401 is a credential problem, not a missing model list — still refuses the
server, which is the #139 lesson about not dressing up a misconfiguration as a catalog.
"""
from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime

import httpx
from sqlmodel import select

from ..auth.account_state import account_may_route
from ..capabilities import merge_probe_observations
from ..db import get_session_factory
from ..engine_keys import EngineKeyUnreadable
from ..logging_config import get_logger, redact_url
from ..models import (
    EDIT_SOURCE_INFERENCE,
    INFERENCE_ACTOR_NAME,
    ConnectMode,
    EngineType,
    ModelStatus,
    Server,
    ServerEdit,
    ServerModel,
    ServerModelSource,
    ServerStatus,
    User,
    utcnow,
)
from ..notify import ServerStatusChanged, emit, restart
from ..peering.catalog import (
    CATALOG_PATH,
    HEALTH_CAUSE_PEER_CATALOG,
    PEER_CATALOG_UNANSWERED,
    catalog_request_headers,
)
from ..peering.identity import load_identity
from ..reasoning import SOURCE_DECLARED, levels_from_template_caps, levels_json, parse_levels
from ..routing.metrics import metrics_registry
from ..routing.scheduler import scheduler_registry
from ..routing.warmth import invalidate_server, note_native_residency
from ..tunnel.registry import registry
from .body_limit import read_bounded
from .engine_enrich import enrich_models
from .engine_fingerprint import fingerprint_engine
from .engine_models import infer_advertised_models
from .engine_state import load_state_from
from .engines import (
    LOADED,
    InferredModels,
    KnownBand,
    ProbeCache,
    adapter_for,
    enriches,
    normalize_capabilities,
    routes_known_at,
)
from .protocols import ANTHROPIC, OPENAI, detect_protocols, probe_door_capabilities
from .route_gaps import GAP_FORGOT_REFRESH, GAP_FORGOT_VERSION, route_gaps
from .route_matrix import detect_routes, load_rows, probed_rows, settled_rows, store_matrix
from .single_model import single_model_verdict
from .upstream_clients import client_for

_READY = {"ready", "loaded", "running", "online"}
_LOADING = {"loading", "warming", "starting", "partial"}
_UNLOADED = {"unloaded", "evicted", "not loaded", "not-loaded", "cold", "offloaded"}

# How many models one engine may make this router store (#949). The read is capped in bytes; this is the
# cap on the rows a catalog becomes, because the cost of a model is per model: the write below, the
# enrichment fan-out on families that ask `/api/show` once per id, and every routing table that reads them.
# Real hosts are dozens of models; the number is a guard against a host inventing one hundred thousand,
# not a limit anyone legitimate reaches.
MAX_ADVERTISED_MODELS = 1000


def _raw_load_state(entry: dict) -> str | None:
    """The load-state field an OpenAI ``/v1/models`` entry carries itself, or None if it has none.

    Some engines (Strata) report a dict like ``{"value": "loaded"}`` instead of a bare string.
    """
    raw = entry.get("status") or entry.get("state") or entry.get("load_state")
    if isinstance(raw, dict):
        raw = raw.get("value") or raw.get("state")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def _status_from_native(raw: str | None) -> ModelStatus | None:
    """One engine-side load-state string as a verdict, or None when it says nothing.

    The None answer matters as much as the others (#227): an unrecognized spelling is not
    evidence the model is resident, and the old best-effort default of `ready` (§6.9) written
    from such a value is exactly what erased a verdict the router had already read. Discovery
    applies §6.9's default only where there is no stored verdict to keep — a row it has just
    created.
    """
    if raw is None:
        return None
    s = raw.strip().lower()
    if s in _READY:
        return ModelStatus.ready
    if s in _LOADING:
        return ModelStatus.loading
    if s in _UNLOADED:
        return ModelStatus.unloaded
    return None


def _observed_status(
    model_id: str, entry: dict, native: dict[str, str] | None, enrich: dict | None
) -> ModelStatus | None:
    """What this cycle actually observed about this model's load state, or None if nothing.

    Three sources, in order of directness: the engine's own statement on the OpenAI list entry
    (an explicit statement always wins, #103), the native load-state read the health cycle makes
    on families that publish it (#227 rule 1 — LM Studio's ``/api/v0/models``, Ollama's
    ``/api/ps``), and enrichment's `state`, which only the cycles that enrich produce.

    None is the case this ticket is about: a model list that carries no load field says nothing
    about residency, and writing §6.9's `ready` default from it used to overwrite a cold verdict
    an earlier cycle had read from the engine. Same rule #218 applies to the context window.
    """
    stated = _raw_load_state(entry)
    if stated is not None:
        verdict = _status_from_native(stated)
        if verdict is not None:
            return verdict
    if native is not None and model_id in native:
        return _status_from_native(native[model_id])
    if enrich is not None and enrich.get("state"):
        return _status_from_native(str(enrich["state"]))
    return None


def reasoning_for_cycle(stored: str | None, template_caps: object) -> str:
    """What this discovery cycle leaves in `ServerModel.reasoning_levels_json` (#502).

    Three states, and the difference between them is the whole point of the column:

    * an operator's ``declared`` blob is **never** rewritten, whatever the engine now says. #64's
      precedence is declared > engine-read, and a health cycle that quietly overwrote a declaration with
      the empty answer of an engine that publishes nothing would make that column useless on exactly the
      deployment that needs it (oMLX reports no capability data at all, #64 comment 5206).
    * a cycle that learned nothing — no `template_caps`, or one carrying only the boolean flags — keeps
      the stored blob as it was. Absence is *nothing learned*, not *this model takes no levels*, which is
      the same discipline #218 applies to a context length the OpenAI list omits.
    * a cycle that read a menu stores it as ``engine-read``.

    A new row passes `stored` as None and gets an empty blob when the engine answered nothing, which is
    what *unknown* looks like on a row.
    """
    if parse_levels(stored).source == SOURCE_DECLARED:
        return stored or "{}"
    learned = levels_from_template_caps(template_caps)
    if learned is None:
        return stored or "{}"
    return levels_json(learned.levels, learned.default, learned.rejected, learned.source or "")


def _context_length(entry: dict) -> int | None:
    """Best-effort context length from an OpenAI ``/v1/models`` entry (#84).

    Engines spell it many ways and sometimes nest it, so scan the common top-level keys, a few
    nested objects, and the Ollama-style ``<arch>.context_length`` model_info map. Engines that
    expose nothing here are enriched from their native endpoint instead (see engine_enrich).
    """
    for key in ("context_length", "max_context", "max_context_length", "n_ctx", "max_model_len", "max_position_embeddings", "context"):
        val = entry.get(key)
        if isinstance(val, int):
            return val
    # Strata nests the window under ``meta.n_ctx``; LM Studio/others nest it under properties/
    # parameters/details. Scan each nested object for the same spellings.
    for nested_key in ("properties", "parameters", "details", "meta"):
        nested = entry.get(nested_key)
        if isinstance(nested, dict):
            for key in ("context_length", "max_context", "max_context_length", "n_ctx", "num_ctx"):
                val = nested.get(key)
                if isinstance(val, int):
                    return val
    model_info = entry.get("model_info")
    if isinstance(model_info, dict):
        for key, val in model_info.items():
            if key.endswith(".context_length") and isinstance(val, int):
                return val
    return None


# #523: the refusals that mean "this engine has no model list" as opposed to "something else is wrong".
# 404/405/501 are a framework's answer for a path nothing is mounted at — which is the shape Kokoro's and
# the Parakeet shim's engines give, and the only shape for which inventing a catalog is a reading of the
# engine rather than a guess about it. A 401 or 403 is a credential question: #139's whole existence is
# the lesson that a refused model list can mean a key problem, and writing rows over one would hide the
# misconfiguration behind a plausible-looking catalog. A 5xx is an engine failing, not refusing. A 200
# with an empty `data` is an answer — "I have none" — and the engine's own answer outranks anything the
# router can say about it, so that cycle keeps zero models.
_MODELS_ROUTE_ABSENT = frozenset({404, 405, 501})


def _models_route_absent(status: int) -> bool:
    """Whether this response says the engine does not serve ``GET /v1/models`` at all (#523)."""
    return status in _MODELS_ROUTE_ABSENT


# #739: the vocabulary shared by every log line that records a health-related status flip. An
# operator asking "when did this machine's health change, and why?" greps for one event,
# `server_health_changed`, and each name below says which mechanism wrote the status. The details
# each mechanism holds — the failure count and threshold, the WebSocket close code — ride on the
# same line so the answer is never split across lines that age out separately.
HEALTH_CAUSE_PROBE_FAILURES = "probe_failures"
HEALTH_CAUSE_DISCOVERY_RECOVERY = "discovery_recovery"
HEALTH_CAUSE_NESTED_REFUSED = "nested_router_refused"
HEALTH_CAUSE_TUNNEL_LINK_UP = "tunnel_link_up"
HEALTH_CAUSE_TUNNEL_LINK_DOWN = "tunnel_link_down"
HEALTH_CAUSE_EXPLICIT_WRITE = "explicit_write"


def log_health_change(
    change: ServerStatusChanged, *, cause: str, logger_name: str = "discovery", **context: object
) -> None:
    """Record one real health-status transition as one line (#739).

    Called from the three places that write a status the router routes on — `set_server_status`,
    the recovery inside `discover_server`, and the tunnel endpoint's `_set_status` — at the moment
    a `ServerStatusChanged` payload exists, which is the code's own definition of "a real flip":
    a write of the status a server already had records nothing, here or on the bus.

    This line is the **record**; the announcement is negotiated separately. #703's restart mutes
    are about who gets *notified*, and a muted flip still happened, so it still gets this line.
    That is what makes a restart readable rather than silent: the lines are there, and their
    `cause` (and a tunnel close code of 1012) says why nobody was paged.
    """
    get_logger(logger_name).info(
        "server_health_changed",
        server_id=change.server_id,
        server_name=change.server_name,
        old_status=change.old_status,
        new_status=change.new_status,
        cause=cause,
        **context,
    )


async def set_server_status(
    server_id: int, status: ServerStatus, *, cause: str = HEALTH_CAUSE_EXPLICIT_WRITE,
    **context: object,
) -> None:
    """Write a server's status; a real flip gets its #739 record and, unless muted, its #110 event.

    `cause` names the mechanism making this write for the log line, and `context` carries what
    that mechanism knows (failure count, threshold). Callers that flip a server as a verdict —
    the health loop, the nesting guard — pass their own cause; the default reads "an explicit
    write with no richer story", which is what a test or a future admin action is until it names
    itself.
    """
    factory = get_session_factory()
    change: ServerStatusChanged | None = None
    async with factory() as session:
        server = await session.get(Server, server_id)
        # #973: a tombstone keeps the status its deletion wrote. The health loop filters tombstones, so
        # anything reaching here on a deleted row is racing one, and the live test saw what that race
        # leaves behind: `GET /servers/26` answered `deleted: true` beside `status: online`, a row no
        # listing can make sense of. Skipping the write also skips the #110 event — a server that no
        # longer exists is not a fleet event — and the cascade has already failed its in-flight work.
        if server is not None and server.deleted_at is None:
            old_status = server.status
            server.status = status
            if status == ServerStatus.online:
                server.last_seen_at = utcnow()
            session.add(server)
            await session.commit()
            if old_status != status:
                change = ServerStatusChanged(
                    server_id=server_id, server_name=server.name,
                    old_status=old_status.value, new_status=status.value,
                )
    if change is not None:  # #110: a real status flip is a notification event (emit outside the session)
        log_health_change(change, cause=cause, **context)  # #739: the record, before any announcement talk
        if restart.muted_by_restart(change):
            # #703: the discovery cycle is putting back online a machine this process inherited — the
            # router restarted, the machine did not. The write stands, only the announcement is quiet.
            get_logger("discovery").info(
                "notify_status_muted_after_restart", server_id=server_id,
                old_status=change.old_status, new_status=change.new_status,
                cause="inherited_at_startup",
                rule="a flip the router itself caused is not a fleet event (#703)",
            )
        else:
            emit(change)
        if status in (ServerStatus.degraded, ServerStatus.offline):
            # #406: the status the router publishes is the status it routes on, so a flip to
            # non-routable is the moment a parked waiter's fate is decided. Every machine whose health
            # cycle fails, whatever its connect mode, comes through here — and until now the only
            # release path was the tunnel socket closing, which a dead **direct** engine never does.
            # The re-home half of #406 is still open: a waiter with another live machine in its
            # `allowed` set keeps waiting for the award that can take it there. What this does is end
            # the waits with nowhere to go, instead of 600 s from now.
            failed, kept = scheduler_registry.release_unreachable(
                server_id, ConnectionError(f"server went {status.value}"))
            if failed or kept:
                get_logger("discovery").info(
                    "waiters_released", server_id=server_id, status=status.value,
                    failed=failed, kept=kept)


async def publish_model_status(server_id: int, model_id: str, status: ModelStatus) -> bool:
    """Persist one model's load verdict as observed outside discovery (#227 rule 4).

    The warm / residency path (`routing/warmth.py`) reads the engine's native state and its
    probes between health cycles, so it is the only component that can see a model load or get
    swapped out inside those seconds — the case #103 exists for. It hands the observation here
    rather than writing the row itself, so `ServerModel.status` keeps exactly two writers and
    neither of them invents a verdict: discovery writes what a cycle observed, warmth writes
    what a read or a dispatch observed. A tombstoned row (#88) is left alone: it is not routed,
    and resurrecting its status would present a verdict for a model the engine no longer
    advertises.

    Returns whether the stored row actually changed, which is how the caller can tell a
    repeated observation from a real transition.
    """
    changed = await publish_model_statuses(server_id, {model_id: status})
    return bool(changed)


async def publish_model_statuses(
    server_id: int, statuses: Mapping[str, ModelStatus]
) -> list[str]:
    """Persist a group of load verdicts for one server in **one** session (#530 F4).

    Same two writers, same no-invented-verdict rule as `publish_model_status`; the difference
    is only how many pool checkouts an observation costs. Warmth's observations arrive in
    groups: a native read covers every model the engine reports, and a swap on a single-model
    engine is one verdict for the model that arrived plus one for every rival it pushed out.
    With the per-row writer each of those cost a session of its own, so the served path paid
    `len(models)` checkouts and `len(models)` SELECTs per native read — measured at 6.9 %
    inclusive on the tunnel arm, on a fleet whose machines advertise up to fourteen models.

    The row comparison still happens per row, so a group in which nothing moved writes nothing
    and costs one SELECT. Returns the model ids whose stored verdict actually changed, which is
    how a caller tells a repeated observation from a real transition.
    """
    if not statuses:
        return []
    factory = get_session_factory()
    changed: list[str] = []
    async with factory() as session:
        rows = (
            await session.exec(
                select(ServerModel).where(
                    ServerModel.server_id == server_id,
                    ServerModel.model_id.in_(tuple(statuses)),
                    ServerModel.deleted_at.is_(None),  # #88: a tombstone is left alone
                )
            )
        ).all()
        for row in rows:
            want = statuses[row.model_id]
            if row.status == want:
                continue
            row.status = want
            session.add(row)
            changed.append(row.model_id)
        if changed:
            await session.commit()
    return changed


async def _refuse_nested_router(
    server_id: int, engine_type: str | None, engine_version: str | None
) -> None:
    """#139: persist a nested-router verdict. Cache the ``llm_router`` fingerprint (the engine
    badge then explains why the server routes nothing, and later cycles skip the detection
    probes), tombstone every live model of this server (#88 semantics — analytics keep their
    attribution) so the nesting can neither route nor be advertised, and hold the server
    degraded. ``discover_server`` returns False around this so the health loop counts each
    refusal as a failed probe and grows the backoff until the operator fixes the engine URL or
    sets Server.allow_nested_router. ``engine_type`` is None on cached cycles (the verdict came
    from the stored fingerprint, already on the row).
    """
    factory = get_session_factory()
    async with factory() as session:
        server = await session.get(Server, server_id)
        if server is None or server.deleted_at is not None:
            # #973: a deleted server has no models left to tombstone and no row to stamp a fingerprint
            # on, so the verdict is dropped rather than written onto a tombstone.
            return
        if engine_type is not None:
            server.engine_type = engine_type
            server.engine_version = engine_version
            server.engine_detected_at = utcnow()
        for row in (
            await session.exec(
                select(ServerModel).where(
                    ServerModel.server_id == server_id, ServerModel.deleted_at.is_(None)
                )
            )
        ).all():
            row.deleted_at = utcnow()
            session.add(row)
        session.add(server)
        await session.commit()
    invalidate_server(server_id)  # learned warmth for a refused nesting is meaningless
    # #110: emits the status-change event; #739: the cause names the nesting guard, not a probe.
    await set_server_status(server_id, ServerStatus.degraded, cause=HEALTH_CAUSE_NESTED_REFUSED)


async def _refuse_peer_catalog(server_id: int, http_status: int) -> None:
    """#1191: fail closed on a peer whose catalog door did not answer.

    The same shape as :func:`_refuse_nested_router` because the same logic applies: a refusal that
    leaves the previous catalog in place routes on a claim nobody can currently back. The verdict
    tombstones every live model of this peer's row (#88 semantics — analytics keep their
    attribution) so the peer holds nothing — including ids ingested before the door existed, which
    were read from that router's ``/v1/models`` and may have been depth-2 — and holds the server
    degraded while the cause names the peer's catalog (:data:`HEALTH_CAUSE_PEER_CATALOG`) rather
    than a probe count, because the operator's fix is an upgrade on the other side, not a wiring
    check here. The HTTP status rides the #739 record as the detail the cause holds: a `404` is the
    router behind the release that added the door, a `401` is an identity this side no longer
    recognises, and the sentence an operator reads is the same either way. ``discover_server``
    returns False around this so the health loop counts each refusal as a failed probe and grows
    the backoff. Recovery is the ordinary path: the first cycle the door answers re-ingests, and a
    tombstoned row that reappears is live again (#88).
    """
    factory = get_session_factory()
    async with factory() as session:
        server = await session.get(Server, server_id)
        if server is None or server.deleted_at is not None:
            # #973: a deleted peer's cascade has already emptied the row — no models left to
            # tombstone and no status to flip — so the verdict is dropped rather than written.
            return
        for row in (
            await session.exec(
                select(ServerModel).where(
                    ServerModel.server_id == server_id, ServerModel.deleted_at.is_(None)
                )
            )
        ).all():
            row.deleted_at = utcnow()
            session.add(row)
        await session.commit()
    invalidate_server(server_id)  # warmth learned for models a closed door cannot answer is meaningless
    # #110: emits the status-change event; #739: the cause names the peer's catalog, not a probe.
    await set_server_status(
        server_id, ServerStatus.degraded,
        cause=HEALTH_CAUSE_PEER_CATALOG, http_status=http_status,
    )


# #139's outcome, and the one wording every surface that announces it uses. Three surfaces used to
# describe one refusal differently — the card's tag, the REST payload's two booleans, and the config
# import's silence — and only the card ever said it (#296).
NESTED_REFUSED = "refused"
NESTED_ALLOWED = "allowed"
NESTED_REFUSED_NOTICE = (
    'This engine_url is another buncha.ai instance, so this server takes no traffic. '
    'Point it at a real engine, or tick “Allow nested router” to route it anyway.'
)
NESTED_ALLOWED_NOTICE = (
    'This engine_url is another buncha.ai instance, and “Allow nested router” is on, so the '
    "nesting is routed exactly as its engine advertises its models."
)


def nested_router_verdict(server: Server) -> str | None:
    """#139's outcome for this row, in the words an action can state: `refused`, `allowed`, or None.

    None is not a verdict: the endpoint has never been fingerprinted, so nothing is known about what
    runs there. It is reported rather than folded into `allowed` for the same reason `stored_protocols`
    reports an empty protocol set as unknown (#239) — a caller that reads absence as "fine" scripts a
    fleet of servers that route nothing. Refusal is derived, never stored: the fingerprint plus the
    gate is the whole answer, so there is no second verdict to keep in step with either the row or the
    discovery cycle that wrote it.
    """
    if server.engine_type != EngineType.llm_router.value:
        return None
    return NESTED_ALLOWED if server.allow_nested_router else NESTED_REFUSED


def nested_router_notice(verdict: str | None) -> str | None:
    """The sentence to show for a verdict, or None when there is nothing to say."""
    if verdict == NESTED_REFUSED:
        return NESTED_REFUSED_NOTICE
    if verdict == NESTED_ALLOWED:
        return NESTED_ALLOWED_NOTICE
    return None


async def discover_server(server_id: int, *, force_reprobe: bool = False) -> bool:
    """Fetch and cache a server's models. Returns True on a successful probe (even if
    the engine advertises zero models), False on transport failure or a non-200.

    Success → server marked online. A failed probe does NOT change status here; the
    health loop owns the degraded transition after `health_failure_threshold`
    consecutive failures (§11), so a single blip does not flap a server out of routing.

    On the first successful probe (or when ``force_reprobe`` is set) the engine is also
    fingerprinted (#87) and cached on the server, so later cycles skip the extra probes.

    A server whose engine endpoint fingerprints as another buncha.ai is *refused* (#139):
    the fingerprint is cached, cached models are tombstoned and the server held degraded —
    unless ``Server.allow_nested_router`` explicitly allows the nesting. A refusal counts as
    a failed probe, so the health loop's backoff applies to it too.

    #292 refuses the whole call for a server whose owner's account is deactivated or deleted: it
    answers False before dialling anything, leaving the row's status and cached models untouched.
    """
    log = get_logger("discovery")
    factory = get_session_factory()
    async with factory() as session:
        server = await session.get(Server, server_id)
        if server is None:
            return False
        # #292: a parked account's engine is never dialled. Discovery is a router-initiated request to
        # somebody's machine, and an account that may not produce work must not cause one on *any*
        # path — including this one, which the manual refresh and a tunnel agent's first connect both
        # reach directly, bypassing the health loop's own skip. Answering False without probing is the
        # honest result: nothing was contacted, so the server's status and cached models stay exactly
        # as they were. An account being deactivated says nothing about the machine, and pretending
        # otherwise would flap it out of routing for a state its owner did not cause.
        if not account_may_route(await session.get(User, server.owner_id)):
            log.info("discovery_owner_inactive_skipped", server_id=server_id)
            return False
        # #973: a tombstone is not dialled either, and for a reason the owner gate above does not cover.
        # The cascade has already emptied this row — `engine_url`, the tunnel token, every `ServerModel`
        # — so whatever answers this cycle is a machine the operator has cut off, and writing its answer
        # back says the fleet has a server it does not have. Answering False before the dial leaves the
        # `offline` status the deletion wrote exactly as it is, and logs that nothing was contacted.
        if server.deleted_at is not None:
            log.info("discovery_tombstoned_skipped", server_id=server_id)
            return False
        cached_engine = server.engine_type
        # #233: the stored verdict is also what decides whether a re-derivation *moved* the engine.
        cached_version = server.engine_version
        # A peer's catalog is read at the identity-gated door, so this router has to be able to prove
        # itself (#1190). The headers are built here, beside that proof, and the probe is refused
        # before dialling when it cannot sign: the boot pass mints an identity, so reaching here
        # without one means the database is older than that pass, and a probe that cannot say who is
        # asking would read a peer's answer as if it were this machine's own.
        peer_catalog_headers: dict[str, str] | None = None
        if server.peer_id is not None:
            peer_identity = await load_identity(session)
            if peer_identity is None:
                log.warning("discovery_peer_identity_missing", server_id=server_id,
                            hint="this router has no peering identity, so it cannot ask a peer for "
                                 "its catalog; restart to mint one (#1177 §2)")
                return False
            peer_catalog_headers = catalog_request_headers(peer_identity)
        need_fingerprint = force_reprobe or cached_engine in (None, EngineType.unknown.value)
        cached_rows = (
            await session.exec(select(ServerModel).where(ServerModel.server_id == server_id))
        ).all()
        known_ids = {sm.model_id for sm in cached_rows}
        # #218: rows the router has never managed to fill in. Enrichment used to run only for
        # models the router had not seen before, so a row created while its engine's native
        # endpoint had no answer — or created before the enricher knew the family — kept a NULL
        # context length for the rest of its life. LM Studio publishes `max_context_length` on
        # /api/v0/models and nothing on /v1/models, which is exactly the dash the Models page
        # showed for every model on both LM Studio hosts.
        missing_context = {
            sm.model_id for sm in cached_rows if sm.effective_context_length() is None
        }
        # #132: a server that was not online has a possibly restarted engine behind it.
        # Whatever it now advertises is unproven until the engine's native load state (or
        # a warm probe) says otherwise — recovery must not manufacture `ready` from the
        # mere fact that the model list answered.
        recovering = server.status != ServerStatus.online
        # #139: the explicit nested-router override, read together with the other gates.
        allow_nested = server.allow_nested_router

    # #529: the cycle rides the server's shared client. A health cycle is the router's own unadmitted
    # traffic, which is what `PROBE_HEADROOM` in `transport.upstream_limits` exists for: a probe that had to
    # queue behind inference on a saturated machine would time out and be written up as a sick engine. The
    # handle is acquired here and given back in the `finally` at the end of the probe, and nothing between
    # the two — a `ProbeCache` construction and a set of local bindings — can raise.
    try:
        handle = await client_for(server)
    except EngineKeyUnreadable:
        # #247: this router cannot read the server's stored credential, so no probe can reach the
        # engine. `decrypt_failed` is already logged naming the server; answering False is the
        # honest probe result and hands the server to the health loop's degraded path, which is
        # how it stops being a routing candidate. Before this the exception escaped into the
        # health cycle's broad `except`, so discovery died without saying why.
        return False
    except httpx.InvalidURL as exc:
        # #260: the stored URL cannot be parsed by the transport at all. `validate_engine_url` now
        # refuses this shape on every save surface, so reaching here means the row predates that fix
        # or was written straight into the database — the guard's own docstring says it does not
        # apply to rows you insert directly. A probe that can never succeed is a failed probe:
        # answer False, let the health loop degrade the server, and say which one. The message names
        # only the offending host or port — httpx quotes that and not the URL, so a row carrying
        # credentials in its userinfo (#275) cannot echo them into the log here.
        log.warning("discovery_undialable_url", server_id=server.id, error=str(exc))
        return False
    client = handle.client
    # One native-GET cache for this cycle (#227): LM Studio's `/api/v0/models` is what engine
    # detection, enrichment and the load-state read all want, and they are the same body when they
    # happen milliseconds apart. Sharing it keeps a cycle at one fetch per native endpoint instead
    # of one per step. The protocol battery below speaks a different wire and keeps its own cache.
    probe = ProbeCache(client)
    engine_type: str | None = None
    engine_version: str | None = None
    router_signals: list[str] = []
    protocols: frozenset[str] | None = None
    # #64: per-door capability observations, set only on a fingerprint cycle. None means "no probe
    # ran this cycle", which is what keeps ordinary health cycles from rewriting a row's overlay.
    door_caps: dict[str, dict[str, bool]] | None = None
    # #197: this cycle's battery answer — `(verdicts, signals)`, set only when the battery ran. None means
    # the battery did not run (an ordinary health cycle, or a nested router), which is what keeps an
    # ordinary cycle from rewriting — or inventing — a verdict it never asked for. It stays in memory until
    # the write transaction below, so a cycle that fails before that point leaves the stored rows alone.
    route_findings: tuple[dict[str, str], dict[str, list[str]]] | None = None
    # Whether this cycle's battery carried the server's engine key, and when it ran. Read here rather than
    # at the write, because both are facts about the probe, not about the commit.
    route_authenticated = False
    route_probed_at: datetime | None = None
    # #329: the shipped support-matrix band this cycle's fingerprint matched, held beside the battery's
    # answer so the write can merge the two. None when the family ships nothing, when the version matches
    # no band, or when the operator forced a re-probe — in every case the battery asked everything.
    band: KnownBand | None = None
    entries: list = []
    # #523: the ids this cycle got from the family rather than from the engine's own model list. The
    # write below stamps `ServerModel.source` from this set, so a row says which side made it.
    inferred_ids: set[str] = set()
    enrichment: dict[str, dict] = {}
    # #227: the engine's native load verdicts for this cycle — None when the family publishes none
    # (or the native read could not answer), which is what leaves stored statuses alone below.
    load_states: dict[str, str] | None = None
    try:
        # A peer's catalog is read at `/peering/v1/catalog`, not at `/v1/models` (#1190): the wire
        # listing answers what a caller may request, which on a router includes what it federates from
        # somebody else, and ingesting that would make federation depth 2. The identity headers prove
        # who is asking, so the answer is the peer relationship's own and not a public read.
        if server.peer_id is not None:
            resp = await read_bounded(client, "GET", CATALOG_PATH, headers=peer_catalog_headers)
        else:
            resp = await read_bounded(client, "GET", "/v1/models")
        body_ok = resp.status_code == 200
        if body_ok:
            entries = resp.json().get("data", [])
        # A model row is a claim this router then routes against, and one host can name as many ids as
        # it likes (#949). The body cap above bounds the bytes; this bounds the rows, because the work a
        # catalog triggers is per model — the write below, and Ollama's `/api/show` fan-out in the
        # enrichment step, one POST per new id. Truncating is the same honest failure
        # `engine_models.MAX_INFERRED_MODELS` chose: the ids the engine really listed stay, the log says
        # how many did not, and the operator can see the count rather than a silently short catalog.
        if len(entries) > MAX_ADVERTISED_MODELS:
            log.warning(
                "discovery_model_list_truncated", server_id=server_id,
                total=len(entries), kept=MAX_ADVERTISED_MODELS,
                hint="this engine advertises more models than the router will store; the rest are not "
                     "routed and a later cycle tombstones them",
            )
            entries = entries[:MAX_ADVERTISED_MODELS]
        # The ids this origin advertised on this cycle, computed once: the fingerprint block below
        # needs them to choose a probe model (#310) and the enrichment step needs the same set.
        advertised_ids = [str(e["id"]) for e in entries if isinstance(e, dict) and e.get("id")]
        if need_fingerprint:
            # #139: fingerprint even when /v1/models refused — a router upstream answers 401
            # here unless engine_api_key is one of its client keys, and the buncha_ai
            # fingerprint is what names the misconfiguration instead of leaving the server
            # looking merely offline.
            engine_type, engine_version, router_signals = await fingerprint_engine(client, entries, probe)
            # #233: the route-gap memory is probe-owned in the same sense as the two columns below —
            # it is an engine's answer about its own route table, which changes when its deployment
            # changes and never between those events. Nothing on this table ages out on a clock (the
            # maintainer's decision on #233 replaced the 15-minute timeout): this cycle is what drops
            # it, and the reason says which kind of re-derivation this was. A detected family or version
            # that differs from the stored one means the deployment moved and its route table may have
            # moved with it; a re-probe that found the same engine means an operator pressed *Refresh
            # models*, or a tunnel agent reconnected and re-read its engine, and the memory goes because
            # it was asked to. Ordinary health cycles never fingerprint a known engine, so a steady
            # server keeps its gaps and stops paying for the round trip.
            engine_moved = engine_type != cached_engine or engine_version != cached_version
            dropped = route_gaps.forget(
                server_id,
                reason=GAP_FORGOT_VERSION if engine_moved else GAP_FORGOT_REFRESH,
            )
            if dropped:
                log.info(
                    "discovery_gap_memory_cleared", server_id=server_id, dropped=dropped,
                    reason=GAP_FORGOT_VERSION if engine_moved else GAP_FORGOT_REFRESH,
                    engine_type=engine_type, engine_version=engine_version,
                    stored_engine=cached_engine, stored_version=cached_version,
                )
            # #192: the same cycle records which *wire protocols* the origin itself answers.
            # Routing is same-protocol pass-through, so this set decides which clients may
            # use this server at all (the eligibility filter's protocol half). The probes are
            # inference-free (method and validation replies only), and gating them on the
            # engine-fingerprint cadence is what makes an ordinary health cycle leave the answer
            # alone: re-derivation happens exactly when the engine verdict itself is re-derived
            # (#239 — this column has no other writer, so nothing can be quietly overwritten).
            # Nested routers are skipped: their models route through the outer router's own
            # OpenAI surface (#139).
            if engine_type != EngineType.llm_router.value:
                # #163 Phase 2: the battery probes Anthropic-wire paths. When the server has a
                # stored engine key, that probe must carry it the way a Messages-speaking engine
                # expects (x-api-key too), or a keyed Anthropic engine would 401 the battery and
                # never claim the protocol. Without a stored key the Anthropic probes ride the same client
                # as the OpenAI ones. Since #529 that keyed battery client is itself cached — one per
                # (server, wire) — so a fingerprint cycle costs no construction at all.
                battery_handle = (await client_for(server, ANTHROPIC)
                                  if server.engine_api_key_enc else None)
                battery = battery_handle.client if battery_handle is not None else client
                try:
                    protocols, protocol_signals = await detect_protocols(battery)
                    # #64: the same battery, aimed at what each door *cannot* carry. It rides this
                    # cadence for the same reason the protocol claim does — an origin's routing
                    # surface changes when its deployment changes, and never between those events —
                    # and it stays inference-free (one empty-body POST, answered before any model is
                    # resolved). An undecidable answer records nothing.
                    door_caps, cap_signals = await probe_door_capabilities(battery, protocols)
                    # #197: the same cadence, aimed at the router's *other* routed surfaces — the
                    # route half of the capability matrix comment 8074 asks for. Each door's
                    # surfaces are probed on that door's own credential shape, because comment 4925's
                    # live evidence is that a keyed origin answers 401 to the wrong header and a 401
                    # says nothing about the route. One OPTIONS and one generation-free POST per
                    # path, so the whole battery stays inference-free and rides this gate rather than a
                    # timer. #310 names one model in that body, because an engine that resolves the
                    # model before its route schema answers the probe about the *model* instead, and
                    # #197's empty body left every LM Studio surface unreadable.
                    #
                    # The id must be one this engine **already has loaded**. Measured on `box-d-lms`
                    # on 2026-11-04: naming the first advertised id loaded it — that model went
                    # `unloaded` → `ready` during the battery, and LM Studio's own `/api/v0/models`
                    # agreed afterwards. A probe that spends a load breaks #197's first rule, and on a
                    # single-model host it can evict someone's resident model for a fact the operator
                    # only wanted to know. The native load-state read costs nothing here (#227): on a
                    # fingerprint cycle LM Studio's `/api/v0/models` is already this cycle's cached
                    # body. A family that publishes no load state yields None, and an engine with
                    # nothing resident names nothing: both keep #197's empty body, which still proves
                    # LM Studio's absent paths, because its refusal quotes the *path* and not a model.
                    probe_states = await load_state_from(
                        client, engine_type, advertised_ids=advertised_ids, probe=probe)
                    probe_model = next(
                        (m for m in advertised_ids if probe_states and probe_states.get(m) == LOADED),
                        None,
                    )
                    # #329: what this router ships about the family it just fingerprinted, applied *before*
                    # the battery runs. The engine's own answer always outranks the shipped claim — see
                    # `route_matrix.settled_rows` — and a forced re-probe skips the table entirely, because
                    # *Refresh models* is the operator's way of saying "ask this engine again". Nothing
                    # else in the router decides this: the band is keyed on the family and version this
                    # very cycle derived, so a fingerprint that moved to an unmeasured version costs the
                    # full battery instead of inheriting a stale claim (#329's scope 4).
                    band = None if force_reprobe else routes_known_at(engine_type, engine_version)
                    known_routes = sorted(band.settled()) if band is not None else []
                    route_verdicts, route_signals = await detect_routes(
                        {OPENAI: client, ANTHROPIC: battery},
                        authenticated=bool(server.engine_api_key_enc),
                        probe_model=probe_model,
                        skip_routes=known_routes,
                    )
                finally:
                    if battery_handle is not None:
                        await battery_handle.release()
                log.info(
                    "discovery_protocols", server_id=server_id,
                    protocols=sorted(protocols), signals=protocol_signals,
                )
                log.info(
                    "discovery_capability_probe", server_id=server_id,
                    doors=dict(sorted(door_caps.items())), signals=cap_signals,
                )
                # Held in memory until the write transaction below, which is what keeps the battery's
                # answer tied to the fingerprint that produced it: a cycle that fails between the probes
                # and the commit leaves the previous answer stored rather than half-replaced (#332 moved
                # the durable form to rows, and rows have no size bound to refuse — see #308's answer for
                # why that failure mode was the reason to move).
                route_findings = (route_verdicts, route_signals)
                route_authenticated = bool(server.engine_api_key_enc)
                route_probed_at = utcnow()
                log.info(
                    "discovery_route_matrix", server_id=server_id,
                    verdicts=dict(sorted(route_verdicts.items())),
                    signals={k: v for k, v in sorted(route_signals.items()) if v},
                    authenticated=bool(server.engine_api_key_enc),
                    # #310: which resident id the battery spoke to, or None when nothing was safe to
                    # name. "Every route unreadable because the engine would not name a model",
                    # "unreadable because nothing here is resident", and "unreadable for some other
                    # reason" are three different operator actions, and only this line tells them apart.
                    probe_model=probe_model,
                    # #329: the routes this cycle did *not* ask. Naming them on the same line as the
                    # verdicts the battery produced is what lets an operator reconcile a card that says
                    # `images (known)` with the requests this machine actually spent: these are the
                    # surfaces the shipped support matrix answered, so they are the ones that cost
                    # nothing. Empty means the table settled nothing and the battery asked all nine.
                    settled_without_probe=known_routes,
                )
        effective_engine = engine_type if engine_type is not None else cached_engine
        # #139: fresh detection or stored fingerprint — this server's engine endpoint is
        # another buncha.ai; the override is the operator's explicit word that it is intended.
        nested_router = effective_engine == EngineType.llm_router.value
        refused_nested = nested_router and not allow_nested
        # #523: the engine refused the model list, and a **detected family** may name its models on the
        # endpoint it does answer. This runs after the fingerprint on purpose — on the cycle that first
        # classifies an endpoint, the family is what makes the read possible, and an engine the router
        # cannot classify (`openai` floor, `unknown`, a transport failure) supplies nothing and the cycle
        # refuses the server exactly as it did before this branch existed. The engine's own list always
        # outranks this: the branch cannot run on a cycle where `GET /v1/models` answered, and a later
        # cycle that does answer tombstones anything it no longer lists (#88).
        # #1190/#1191: a peer whose catalog door did not answer is a verdict, not an engine with no
        # models. Nothing is ingested and nothing is inferred from another door: the alternative is
        # reading `GET /v1/models`, whose answer on a router includes the ids it federates from a third
        # one, which is the depth-2 state the door exists to prevent. The verdict fails closed (#1191's
        # ruling A): the ids the row already holds go with the refusal, and the row reads degraded with
        # the cause naming the peer's catalog instead of the probe count.
        if not body_ok and server.peer_id is not None:
            log.warning("discovery_peer_catalog_refused", server_id=server_id,
                        status=resp.status_code, hint=PEER_CATALOG_UNANSWERED)
            await _refuse_peer_catalog(server_id, resp.status_code)
            return False
        inferred: InferredModels | None = None
        if not body_ok and not refused_nested and _models_route_absent(resp.status_code):
            inferred = await infer_advertised_models(client, effective_engine, probe)
            if inferred is not None:
                advertised_ids = list(inferred.models)
                inferred_ids = set(advertised_ids)
                # A row is written from an entry, so the synthetic ones carry the OpenAI shape and nothing
                # the engine did not say: no context length, no capabilities, no load verdict. Everything
                # the next steps can learn (the native load-state read, enrichment) is learned from the
                # engine afterwards, exactly as it is for a model the engine did list.
                #
                # What this cannot supply is the one proof a real model list came with for free. #197's
                # registry keeps `chat` out of the battery because a cycle that read `/v1/models` has
                # proven the chat floor by construction; an inferred catalog has no such proof, so a text
                # request naming one of these ids can reach an engine that does not mount
                # `/v1/chat/completions` at all, and fails at the origin. That is #239's rule for a
                # surface nobody read rather than a new hazard, and the shipped bands bound it — both
                # audio families enter this branch with their other routed surfaces already proven absent.
                entries = [
                    {"id": model_id, "object": "model", "owned_by": effective_engine or "unknown"}
                    for model_id in advertised_ids
                ]
                # A fingerprint cycle says it at info because that is when the operator is watching; an
                # ordinary health cycle reaching the same answer is this server's steady state, and
                # printing it every `health_check_interval_s` would bury the lines that mean something.
                (log.info if need_fingerprint else log.debug)(
                    "discovery_models_inferred", server_id=server_id, engine=effective_engine,
                    models=len(advertised_ids), evidence=inferred.evidence,
                    status=resp.status_code,
                )
        if not body_ok and not refused_nested and inferred is None:
            if nested_router:  # allowed nesting that cannot list models is almost always a key problem
                log.warning(
                    "discovery_nested_router_unreachable", server_id=server_id, status=resp.status_code,
                    hint="nested router explicitly allowed, but /v1/models did not answer: engine_api_key "
                         "must be a client key (sk-lr-...) of the upstream router",
                )
            log.warning(
                "discovery_bad_status", server_id=server_id, status=resp.status_code,
                # #523: an engine that was classified but names its models nowhere the router can read is
                # a different fix from an engine that answered 404 at everything. Without this the row
                # reads as a dead machine while its tunnel is healthy.
                hint=None if adapter_for(effective_engine) is None else (
                    f"engine family {effective_engine} was detected but supplies no model ids, and "
                    f"GET /v1/models answered {resp.status_code}: this server cannot be routed until "
                    "its engine advertises a model"
                ),
            )
            return False
        # Enrich context length + capabilities (#84, #85) from the engine's native endpoint, but
        # only for models we have not already cached (or all of them on a forced reprobe), so a
        # steady server is not re-probed every health cycle. On a recovery (#132) every model
        # is re-read: the native state is the only proof a rediscovered model is actually
        # loaded, and a rebooted engine advertises everything as available while hosting nothing.
        adapter = adapter_for(effective_engine)
        # #218: a cached row with no context length is re-read on an ordinary cycle too, not only
        # on a recovery or a forced reprobe. Families that answer every model in one native GET
        # pay one extra request per cycle for such a row, and stop paying once the value lands.
        # Families that fan out per model (Ollama's /api/show) stay on new-model-only: a window the
        # engine never publishes would otherwise cost one POST per model per health cycle forever,
        # and "Refresh models" already forces the full read.
        to_enrich = advertised_ids if force_reprobe or recovering else [
            m for m in advertised_ids
            if m not in known_ids
            or (m in missing_context and adapter is not None and not adapter.enrich_fanout)
        ]
        # #192 Seam A: whether the family enriches is derived from the adapter registry —
        # no hand-maintained engine set. Families whose adapter fans out per model (Ollama's
        # /api/show) bound the fan-out to the new models; the other families answer everything
        # in a single call and use the full advertised set.
        if to_enrich and adapter is not None and enriches(adapter):
            ids_for_engine = to_enrich if adapter.enrich_fanout else advertised_ids
            enrichment = await enrich_models(client, effective_engine, ids_for_engine, probe)
        # #227 rules 1 and 2: the native load-state read is its own step and runs on every cycle
        # whose family publishes one. Enrichment is the expensive half — Ollama's context length
        # and capability flags come from `/api/show` per model (`enrich_fanout`) — so it keeps its
        # new-models-only cadence above; load state is one request per server (LM Studio's
        # `/api/v0/models`, Ollama's `/api/ps`) covering all of its models at once. That is what
        # keeps a verdict current between cycles instead of surviving only until the next
        # enrichment run. A family with no `load_state` adapter (vLLM, oMLX, hosted
        # OpenAI-compatible) yields None without touching the wire, so those servers pay nothing.
        load_states = await load_state_from(
            client, effective_engine, advertised_ids=advertised_ids, probe=probe)
        # #366: hand the same answer to the warmth module. The read exists to keep `ServerModel.status`
        # current, but #333's swap guard and #344's eviction shadow read warmth's residency cache, and
        # that cache used to be filled only by an admission — so a machine nobody routed to looked like
        # it held nothing, and a load that really was a swap paid no cap. Nothing new is asked here.
        note_native_residency(server_id, load_states)
    except Exception as exc:  # transport offline / engine unreachable
        log.warning("discovery_failed", server_id=server_id, error=str(exc))
        return False
    finally:
        # The cycle's own client goes back on every path, including this block's broad `except`: a cycle
        # that died halfway is the common case, and a holder it left behind would keep a retired entry
        # open forever (#529).
        await handle.release()

    # #139: a router behind engine_url is unsupported nesting — queues and timeouts stack,
    # health checks double, and `server/model` ids arrive inside model ids. Without the
    # override the server is refused: the fingerprint is cached (the engine badge then
    # explains why nothing routes, and later cycles refuse from the cache without probing),
    # models learned earlier are tombstoned, and the status is held degraded. Returning
    # False makes the health loop count the refusal as a failed probe, so its backoff grows
    # instead of hammering the nested instance at full cadence.
    if refused_nested:
        log.warning(
            "discovery_nested_router", server_id=server_id,
            # Without credentials (#275): the row may predate the guard that now refuses
            # `user:password@host`, and this line is written on every health cycle that refuses a
            # nested router, so a stored password would be printed repeatedly.
            engine_url=redact_url(server.engine_url),
            signals=router_signals or ["cached"], models=len(entries),
        )
        await _refuse_nested_router(server_id, engine_type, engine_version)
        return False
    if router_signals:  # allowed override: warn once per fingerprint cycle, not per health cycle
        log.warning(
            "discovery_nested_router_allowed", server_id=server_id, signals=router_signals,
            models=len(entries),
            hint="nesting a buncha.ai as an engine is unsupported (allow_nested_router is set): "
                 "queues, timeouts and model ids stack across the two routers",
        )

    async with factory() as session:
        # #973: the deletion and this probe are separate transactions, and the deletion can land in the
        # seconds between the read above and this one. Re-read the row rather than trusting the copy
        # loaded before the dial, because what follows is not only the status flip: the cascade *deletes*
        # this server's model rows, and the upsert below would create them again as live rows for a
        # server that no longer exists. A cycle that finds a tombstone here writes nothing, exactly as it
        # refuses before dialling.
        target = await session.get(Server, server_id)
        if target is None or target.deleted_at is not None:
            log.info("discovery_tombstoned_write_skipped", server_id=server_id)
            return False
        existing = {
            sm.model_id: sm
            for sm in (
                await session.exec(select(ServerModel).where(ServerModel.server_id == server_id))
            ).all()
        }
        seen: set[str] = set()
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            model_id = entry.get("id")
            if not model_id:
                continue
            model_id = str(model_id)
            seen.add(model_id)
            ctx = _context_length(entry)
            caps = normalize_capabilities(entry.get("capabilities"))
            template_caps: object = None
            enrich = enrichment.get(model_id)
            if enrich:
                if enrich.get("context_length") is not None:
                    ctx = enrich["context_length"]
                if enrich.get("capabilities"):
                    caps = enrich["capabilities"]
                # `template_caps` (#501) is the engine's `chat_template_caps` for *this* model, and #502
                # gives it the column it was held out of. It stays out of `caps`, which is boolean: "which
                # thinking levels does this template take" is a list, and a list squeezed to a flag is a
                # guess. None here means the engine said nothing, which is not the same as a menu of none,
                # so a cycle that learns nothing leaves a stored blob alone rather than clearing it.
                template_caps = enrich.get("template_caps")
            # #103 + #227 rule 3: a status is written only when this cycle observed one. LM Studio
            # reports per-model load state on its native endpoint and omits it from the OpenAI
            # list, so a cycle that reads neither used to compute §6.9's `ready` default from the
            # entry and store it — erasing the cold verdict the warm guard reads (#103's intent,
            # which held only while enrichment was running). `_observed_status` is now the single
            # place that decides whether a verdict exists, and it prefers the engine's own
            # statement on the entry over the native read.
            verdict = _observed_status(model_id, entry, load_states, enrich)
            meta = json.dumps(entry)
            row = existing.get(model_id)
            if row is None:
                # A row that does not exist yet has no stored verdict to preserve, so it starts
                # from whatever this cycle observed and otherwise from §6.9's best-effort default
                # — the same default #132 leaves in force for engines that publish no load state,
                # where the warm guard's probe (#103 Tier 2), not this column, is what shields a
                # cold engine and `invalidate_server` is what makes a restarted engine unproven.
                session.add(ServerModel(
                    server_id=server_id, model_id=model_id, meta_json=meta,
                    context_length=ctx, capabilities_json=json.dumps(caps),
                    capability_overlay_json=(
                        merge_probe_observations(None, door_caps) if door_caps is not None else "{}"
                    ),
                    reasoning_levels_json=reasoning_for_cycle(None, template_caps),
                    status=verdict or ModelStatus.ready,
                    source=(ServerModelSource.inferred if model_id in inferred_ids
                            else ServerModelSource.advertised),
                    updated_at=utcnow(),
                ))
            else:
                row.meta_json = meta
                # #218: a cycle that learned nothing must not erase what an earlier one learned.
                # The OpenAI list carries no window for LM Studio, so an ordinary cycle computed
                # None here and wrote it over the enriched value — the stored context length
                # could not survive its first health cycle. Same rule as the capabilities below:
                # write only when this cycle actually observed something.
                if ctx is not None:
                    row.context_length = ctx
                if verdict is not None:
                    row.status = verdict
                if caps:  # only overwrite when we actually learned something
                    row.capabilities_json = json.dumps(caps)
                # #502: the levels follow their own rule rather than #218's, because the two failure
                # shapes differ. A context length this cycle omitted was once known and must survive; a
                # menu this cycle did not read may never have been read at all, and what protects the
                # stored answer in both cases is the same thing — write only what this cycle learned, and
                # never over an operator's declaration, which `reasoning_for_cycle` decides.
                row.reasoning_levels_json = reasoning_for_cycle(
                    row.reasoning_levels_json, template_caps)
                if door_caps is not None:
                    # #64: only a fingerprint cycle rewrites the observation scope, and only the
                    # keys the probe owns — the operator's `declared` tags and their own door words
                    # survive every cycle (#239 says why the cadence, not the cycle, owns this: a
                    # forced refresh is the one action that re-derives, so it is the one an operator
                    # can be told about). The serializer is key-stable, so an unchanged verdict does
                    # not churn the row.
                    row.capability_overlay_json = merge_probe_observations(
                        row.capability_overlay_json, door_caps)
                row.deleted_at = None  # reappeared after a tombstone (#88): live again
                # #523: provenance follows the engine. An id the router supplied last cycle becomes an
                # advertised row the moment the engine lists it, and an id the engine has stopped listing
                # while the family still names it becomes an inferred one — so the column always describes
                # the most recent cycle that wrote this row, never whichever one created it.
                row.source = (ServerModelSource.inferred if model_id in inferred_ids
                              else ServerModelSource.advertised)
                row.updated_at = utcnow()
                session.add(row)

        # A model the engine no longer advertises is tombstoned, not deleted (#88): the row is
        # kept for analytics and its stored context/cost/capabilities, but it stops being routed
        # or presented. Already-tombstoned rows are left alone.
        for model_id, row in existing.items():
            if model_id not in seen and row.deleted_at is None:
                row.deleted_at = utcnow()
                session.add(row)

        server = await session.get(Server, server_id)
        recovery: ServerStatusChanged | None = None
        if server is not None:
            if server.status != ServerStatus.online:  # #110: a recovery to online is a status event
                recovery = ServerStatusChanged(
                    server_id=server_id, server_name=server.name,
                    old_status=server.status.value, new_status=ServerStatus.online.value,
                )
            server.status = ServerStatus.online
            server.last_seen_at = utcnow()
            if engine_type is not None:
                server.engine_type = engine_type
                server.engine_version = engine_version
                server.engine_detected_at = utcnow()
            if protocols is not None:
                # #192: only a fingerprint cycle records protocols, and then it records the
                # full probed set explicitly (sorted so the stored JSON is stable). Ordinary
                # cycles leave the column — and with it any admin pin — untouched.
                server.protocols_json = json.dumps(sorted(protocols))
            if route_findings is not None:
                # #197: the same rule one dimension over. The battery's answer replaces every row it
                # *asked* about — a surface the origin has since dropped cannot keep a stale `supported`
                # from an earlier cycle — and an ordinary health cycle leaves the rows exactly as they
                # were, which is what stops a badge from flickering between two cycles. There is no pin
                # to preserve and no clock to reset. Written through `route_matrix.store_matrix`, the
                # matrix's only writer (#239's rule) and inside this transaction, so the answer commits
                # with the fingerprint that produced it (#332's rows).
                #
                # #329 adds the two inputs this merge needs: this cycle's stored rows, read in the same
                # transaction so a concurrent cycle cannot answer a route between the read and the delete,
                # and the shipped band the fingerprint matched. `settled_rows` applies the precedence —
                # this origin's recorded word first, the table second, silence last — so nothing here
                # overwrites an engine's own answer with an assumption.
                matrix_verdicts, matrix_signals = route_findings
                await store_matrix(
                    session, server_id,
                    settled_rows(
                        await load_rows(session, server_id),
                        probed_rows(
                            matrix_verdicts, matrix_signals,
                            authenticated=route_authenticated, probed_at=route_probed_at,
                        ),
                        band, authenticated=route_authenticated,
                    ),
                )
            if engine_type is not None and server.single_model_human_set_at is None:
                # #255: the single verdict from the evidence this cycle holds — the family just
                # detected, the size of the advertised set, and the load-state read taken above.
                # It runs on fingerprint cycles only (first configuration, and a forced refresh,
                # which is the one act that re-asks the engine), and never while a human has
                # stamped the field: `single_model_human_set_at` means "this value is mine", and
                # inference stops touching the flag forever. The marker and the evidence sentence
                # are written even when the verdict turns nothing on, so the card can explain the
                # absence of a verdict instead of leaving it to look like a failed inference.
                sm_verdict = single_model_verdict(engine_type, len(seen), load_states)
                evidence = sm_verdict.evidence
                if server.single_model_mode and not sm_verdict.turn_on:
                    # The flag is on from an earlier verdict, and this cycle's evidence does not
                    # support it. Inference never turns the flag off (6766's one-way rule), so the
                    # honest thing is to say the contradiction plainly rather than store a
                    # sentence that reads "stays off" beside a flag that is on.
                    evidence += (" — the flag is already on from an earlier verdict, and "
                                 "inference never turns it off; only you can lower it (#255)")
                server.single_model_inferred_at = utcnow()
                server.single_model_evidence = evidence
                if sm_verdict.turn_on and not server.single_model_mode:
                    server.single_model_mode = True
                    # An inferred write must be attributable (#255): the row kind names the
                    # router as the actor and carries the evidence. The owner made no edit and
                    # no admin made one — reading their admission shape change with nobody named
                    # is exactly what this row prevents. No notification rides it: #243's event
                    # announces an *administrator* acting, and this is nobody acting.
                    session.add(ServerEdit(
                        server_id=server.id,
                        actor_id=None,
                        actor_name=INFERENCE_ACTOR_NAME,
                        changes_json=json.dumps(
                            [f"turned single-model mode on: {sm_verdict.evidence}"]),
                        source=EDIT_SOURCE_INFERENCE,
                    ))
                log.info(
                    "discovery_single_model_verdict", server_id=server_id,
                    engine=engine_type, single_model_mode=server.single_model_mode,
                    evidence=evidence,
                )
            session.add(server)
        await session.commit()

    if recovery is not None:
        # #132: a server back online may have a restarted engine behind it. Drop every
        # learned warmth verdict for it before the next arrival can trust a pre-outage
        # "proven warm" flag and dispatch into a cold engine past the guard (#103).
        invalidate_server(server_id)
        # #739: a cycle that answered is the recovery mechanism, whatever state the row was in
        # before it. The record is written before the #703 mute is consulted, because the mute
        # is about the notification, not about whether the transition happened.
        log_health_change(recovery, cause=HEALTH_CAUSE_DISCOVERY_RECOVERY)
        if restart.muted_by_restart(recovery):
            # #703: this return-to-online is the router's own restart, not a recovery — but the
            # warmth above still had to be dropped, because the engine really was re-probed.
            log.info(
                "notify_status_muted_after_restart", server_id=server_id,
                old_status=recovery.old_status, new_status=recovery.new_status,
                cause="inherited_at_startup",
                rule="a flip the router itself caused is not a fleet event (#703)",
            )
        else:
            emit(recovery)

    # #1111: a successful discovery/health probe clears the dispatch-path engine trip. The probe
    # proved the machine answers again; the next arrival is its retry, not a wait for the deadline.
    runtime = metrics_registry.peek(server_id)
    if runtime is not None:
        runtime.clear_trip(reason="probe", reset_streak=False)
    log.info(
        "discovery_ok", server_id=server_id, models=len(seen),
        engine=engine_type or (server.engine_type if server else None),
    )
    return True


def engine_can_be_asked_now(server: Server) -> bool:
    """Whether a probe started this moment could reach this server's engine.

    A direct server is dialled by the router itself, so it can always be asked. A tunnel server is
    reached through its agent, so the question is the agent's: with the socket up, a probe travels
    the same path an inference request does and the engine answers; with it down there is nobody to
    ask, and `discover_server` would spend its timeouts learning what the registry already knows.

    #636 is why this is a question at all rather than a `connect_mode` check. The admin save paths
    (#328) gated their forced re-probe on `connect_mode == direct`, which read "we do not dial a
    tunnel engine from a save" when what it meant was "we cannot dial one while its agent is away":
    an operator who loaded a model on a tunnel host and saved the row kept routing on the cached
    list until they pressed *Refresh models*, even with the agent connected and able to answer now.
    """
    if server.connect_mode != ConnectMode.tunnel:
        return True
    return registry.is_online(server.id)


async def run_discovery_cycle() -> int:
    """Discover every reachable server once (tunnel: only if online; direct: always).
    Returns the number of servers probed successfully."""
    log = get_logger("discovery")
    factory = get_session_factory()
    async with factory() as session:
        servers = (await session.exec(select(Server).where(Server.deleted_at.is_(None)))).all()
    total = 0
    for server in servers:
        if not engine_can_be_asked_now(server):
            continue
        try:
            if await discover_server(server.id):
                total += 1
        except Exception as exc:  # pragma: no cover - defensive
            log.warning("discovery_cycle_error", server_id=server.id, error=str(exc))
    return total
