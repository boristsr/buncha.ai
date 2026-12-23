"""#243: what an administrator may change on a server they do not own, and what that leaves behind.

#194 settled the rule — an admin may take a server **off** the router or the cluster to protect the
fleet, but may not take **control** of someone else's machine, because that machine's owner was not
part of the decision. This module is that rule in one place, applied by every surface that writes a
server row: the REST PATCH, the SSR settings form, and the bulk config import. The answer of record
(maintainer, 2026-10-29) is:

- **A — the connection belongs to the owner.** `engine_url`, the stored engine API key and
  `regenerate-token` are owner-only: re-pointing an engine or minting a working credential for
  someone's agent is deciding what the router talks to on their hardware. `revoke` stays an admin
  lever — it is the credential-free kill switch, so a misbehaving server can always be stopped
  without negotiating with its owner. Delete stays admin-allowed for the same reason.
- **B2 — labels belong to the operator.** `name` and `display_name` remain admin-editable: they are
  how a fleet gets identified, and renaming changes nothing about what the server does or exposes.
- **C3 — an admin may only reduce a foreign server.** Lowering `max_concurrent`, hiding models,
  making the node less preferred, enabling single-model mode, closing the nested-router gate, and
  disabling are accepted. Raising a limit, revealing models the owner hid, making it more preferred,
  or opening the nesting gate are refused — an admin saying "more of this machine is available"
  spends resources its owner never authorised. `0` on `max_concurrent` is no limit at all (#697),
  so it counts as the *widest* value: capping an unlimited foreign machine is a reduction and
  passes, and setting a capped one to unlimited is a widening and is refused. Wire protocols are
  not part of either list: #239 took them off the edit surface entirely, so no actor can propose a
  dialect at all.
- **D — an accepted foreign edit is recorded and announced.** `record_edit` writes who, when and
  what into the `serveredit` table and emits ``server_edited_by_admin`` on the notification bus, so
  an owner can see that somebody else changed their server. That is what makes C3's reductions
  explainable instead of mysterious.

Refusals are explicit rather than silently clamped: a scripted caller (an agent, a bulk import) has
to learn that its change did not land. Silence would leave an operator believing a limit is 8 while
the engine is running at 1.

Fields the 2026-10-29 answer did not order stayed ungated here until the 2026-10-30 review answered
them: per-model generation defaults (`/model-params`) remain owner-or-admin — they change generation
quality, not how a machine is used — and now record an edit like any other foreign change. Per-model
pricing was ordered strictly: `PRICE_RULE` below makes a row's owner the only actor who may set it,
which is why this module carries that sentence even though prices live on model rows, not server rows.
Per-model **capability overlays** were answered on 2026-10-31 (#273): kept owner-or-admin, applied and
recorded, because a refusal would make a backup restore impossible while a record makes it explainable.
`CAPABILITY_RULE` below says that in one wording; unlike the two sentences above it describes a right
rather than refusing one, because there is nothing on that surface to refuse.
"""
from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from math import inf
from typing import Any, Literal, cast

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..capabilities import DECLARED_SCOPE, PROTOCOLS_SCOPE
from ..logging_config import get_logger, redact_url
from ..models import (
    EDIT_SOURCES,
    ModelAccessMode,
    NodeType,
    Server,
    ServerEdit,
    ServerModel,
    ServerUser,
    ShareScope,
    User,
    edit_source_label,
    utcnow,
)
from ..notify import ServerEditedByAdmin, emit
from ..proxy.eligibility import model_is_available
from ..proxy.stream_upstream import family_statement, stream_to_upstream_enabled
from ..share_windows import describe as describe_schedule

log = get_logger("server_authority")

# How much traffic a node type asks of the engine, most-demanding first (#206's scoring: `fast`
# attracts high-priority requests, `auto` is classified from measured throughput, `slow` attracts
# low-priority ones). Monotonic-down means an admin may only move a foreign server this way.
NODE_PREFERENCE: dict[NodeType, int] = {NodeType.fast: 2, NodeType.auto: 1, NodeType.slow: 0}


def _cap_effective(max_concurrent: int) -> float:
    """The demand a `max_concurrent` value places on the machine, for wider/narrower compares.

    `0` means no router-side limit (#697), so it is `inf`: wider than every number, and the only
    way the "admin may only reduce" rule reads correctly against it.
    """
    return inf if max_concurrent == 0 else float(max_concurrent)


def _cap_words(max_concurrent: int) -> str:
    """How a cap reads in a sentence a person is sent: `4`, or `unlimited (0)`."""
    return "unlimited (0)" if max_concurrent == 0 else str(max_concurrent)

OWNER_ONLY_FIELDS = "engine URL, engine API key"

# One sentence, one wording, so the REST detail, the SSR flash and the import log cannot drift.
_REDUCTION_RULE = (
    "An administrator may only reduce a server they do not own: lower its concurrency, "
    "hide its models, make it less preferred, or disable it. Raising what the cluster asks of "
    "someone else's machine is its owner's decision."
)

_OWNER_ONLY_RULE = (
    f"Only the server's owner may change its {OWNER_ONLY_FIELDS}. An admin may stop the "
    "server instead — disable, revoke its token, or delete it — without touching its credentials."
)

_TOKEN_RULE = (
    "Only the server's owner may mint a fresh tunnel token. It is the credential their own "
    "agent authenticates with, so an admin issuing a new one silently disconnects the owner's "
    "container and takes over their connection. To stop a server without taking it over, disable "
    "it or revoke its token — revocation invalidates the current token without producing a new one."
)

# Per-model pricing is ordered too, and strictly (#243's "A, strict" answer): the server's owner
# writes, an administrator gets no extra pricing rights, and the read side stays fleet-wide so cost
# reporting can see which models are unpriced. One sentence, so the REST refusal, the page's flash
# and the config import's skip log cannot drift.
PRICE_RULE = (
    "Only the server's owner may price a model on it. A price decides what a routed request is "
    "charged and how a virtual strategy's cost tie-break ranks the row, so it belongs to the owner of "
    "that machine. An administrator may read every price and write the rows on servers they own; to "
    "stop a server without repricing it, disable it or take it out of rotation."
)

# The third foreign write onto a model row: the capability overlay (#64). The 2026-10-31 answer on
# #273 kept it owner-or-admin rather than strict like a price, and the reasoning is the opposite of
# the price case — some writes legitimately cross the owner boundary (restoring a backup is the one
# the maintainer names), so the control is a visible record rather than a refusal: a refusal would
# make a restore impossible, a record makes it explainable afterwards.
#
# This sentence therefore *describes* the right instead of refusing one — there is nothing on either
# capability surface to refuse — and it exists so the REST docstring, the import section's log line
# and the guide cannot each invent their own explanation of why an administrator's write is allowed
# and then announced.
CAPABILITY_RULE = (
    "A model's capability overlay may be written by its server's owner or by an administrator. "
    "A declared tag outranks the engine's own answer and a door's observation in routing precedence, so "
    "it changes what the cluster asks of that machine — which is why an administrator's write lands in "
    "the server's edit history and is announced to its owner instead of passing unnoticed. Rights stay "
    "open deliberately: re-importing a fleet's document has to be able to put those declarations back, "
    "and the trail is what makes a restore explainable after the fact."
)

# What `?restore=true` on the bulk import means (#286, the maintainer's answer A). One sentence so the
# route's docstring, the OpenAPI schema, the log line and the two guides cannot word the exception four
# ways — this is the documented door around #243's owner boundary, and a reader of any of those surfaces
# has to get the same statement of what it lifts and what it still refuses.
RESTORE_RULE = (
    "A config import with ?restore=true re-applies a document across the owner boundary: it "
    "raises a foreign server's concurrency, reveals hidden models, opens the nested-router gate, "
    "prefers a node and writes prices the owner boundary otherwise reserves for the server's owner. It is a "
    "query parameter, never a document field, so the permission does not travel inside the artifact it "
    "loosens. It does not imply ?acknowledge_posture=true, does not re-point an engine URL or "
    "touch an engine key, mints no tunnel token on an update, and never widens sharing. Every foreign "
    "row it writes is recorded with source 'config_restore' and announced to the owner."
)

# The three price columns, in the order a trail sentence reads them (#286). Named here rather than in
# `config_io` because the history wording and the analytics page must call the same thing by the same
# name, and because this module already owns `PRICE_RULE` — the rule a restore lifts.
PRICE_FIELDS: tuple[tuple[str, str], ...] = (
    ("cost_in_per_mtok", "in"),
    ("cost_cached_in_per_mtok", "cached in"),
    ("cost_out_per_mtok", "out"),
)


def token_mint_refusal(server: Server, actor_id: int) -> str | None:
    """A refusal when a non-owner asks for a brand-new tunnel token (`regenerate-token`).

    #243's answer splits *stopping* from *taking over*: revoke is an admin lever because it leaves
    the server unable to connect, while regeneration mints a credential and hands out the Docker
    command to run it — that is operating someone else's machine, and it also drops the owner's
    live agent.
    """
    if server.owner_id == actor_id:
        return None
    return _TOKEN_RULE

@dataclass(frozen=True)
class ServerChanges:
    """A proposed edit to one server, in the shape all three write surfaces agree on.

    `None` means "this field is not being touched" — REST PATCH semantics. The SSR form uses
    replace semantics, so it builds this with every field it renders set; the bulk import sets only
    the keys present in the entry. A field the caller echoes back unchanged is not a change, which
    is what keeps a read-modify-write round trip working (#194's precedent on `enabled`).
    """

    name: str | None = None
    display_name: str | None = None
    engine_url: str | None = None
    max_concurrent: int | None = None
    node_type: NodeType | None = None
    single_model_mode: bool | None = None
    # Conversation residency enforcement (#439). Runs through the same reduce-only gate as the other
    # directional knobs: switching it on spends *other callers' waiting time* on this machine, so a
    # non-owner may switch it off and not on.
    residency_enabled: bool | None = None
    # Stream-to-upstream lever (#434) in the column's own three states: a boolean is the operator's
    # override, the string `"default"` hands the decision back to the engine family's statement, and
    # ``None`` is REST's "not being touched". The gate below resolves the first two against the server's
    # engine family before judging them, because what it refuses is the outcome — a non-streamed request
    # that starts going upstream as a stream — and a handed-back default can produce that outcome as
    # surely as `true` does. Direction follows #439 rather than #98: turning the lever on asks the engine
    # to answer differently, not to do more work, and which answer is right for this machine is the
    # owner's call.
    stream_to_upstream: bool | Literal["default"] | None = None
    allow_nested_router: bool | None = None
    model_access_mode: ModelAccessMode | None = None
    model_selection: list[str] | None = None
    share_scope: ShareScope | None = None
    share_user_ids: list[int] | None = None
    # #693: the sharing schedule in its stored JSON form, already validated by the surface that parsed
    # it (`share_windows`), because the #141 gate this field travels behind compares *minutes* and needs
    # one canonical reading of what was proposed. `None` is "not being touched"; `"[]"` is a real write,
    # and it is the widest one the field can hold, since no schedule means shared around the clock.
    share_windows_json: str | None = None
    # The manual on/off switch (#33). Not checked by `foreign_edit_refusal`: #194's
    # ``_enable_needs_owner`` owns the one direction that spends resources (0→1), and it is
    # called by the enable surfaces. Carrying the field here keeps the audit line complete.
    enabled: bool | None = None
    # The stored engine credential. Only REST and SSR can carry it; the config import never does,
    # because secrets are not part of an exported config (§10.2).
    upstream_api_key: str | None = None

    def touches_credential(self) -> bool:
        """True when the caller is setting or clearing the engine API key.

        A credential is never read back, so any value here — including the empty string that
        clears it — is a real change rather than an echo. Clearing it is refused too: an admin who
        cannot read a server's key has no business wiping it.
        """
        return self.upstream_api_key is not None


async def _available_ids(
    db: AsyncSession, server: Server, *, mode: ModelAccessMode | None, selection: list[str] | None
) -> set[str]:
    """The models this server makes routable now, or would make routable after the edit.

    `mode`/`selection` of ``None`` mean "keep the server's current values". The check reuses
    ``model_is_available`` — the same function routing uses — against a detached view of the two
    fields it reads, so the availability rule is never re-implemented here and cannot drift from it.
    """
    ids = (
        await db.exec(
            select(ServerModel.model_id).where(
                ServerModel.server_id == server.id, ServerModel.deleted_at.is_(None)
            )
        )
    ).all()
    view = _ModeView(
        model_access_mode=mode if mode is not None else server.model_access_mode,
        model_selection_json=(
            json.dumps(selection) if selection is not None else server.model_selection_json
        ),
    )
    return {mid for mid in ids if model_is_available(cast(Server, view), mid)}


@dataclass(frozen=True)
class _ModeView:
    """The two server fields ``model_is_available`` reads (see ``_available_ids``)."""

    model_access_mode: ModelAccessMode
    model_selection_json: str


def credential_refusal(
    server: Server,
    actor_id: int,
    *,
    engine_url: str | None = None,
    touches_key: bool = False,
) -> str | None:
    """A refusal when a non-owner touches the engine's address or its credential (answer A).

    Each argument is the *proposed* value; ``None`` means the caller is not touching that field. An
    unchanged echo is not a touch — an agent that GETs a server and PATCHes the same body back must
    still get its narrowing edits through, which is #194's precedent on `enabled`.

    Wire protocols are not here, because no caller can propose them: #239 took the pin off the edit
    surface, so there is no value for this rule to judge.
    """
    if server.owner_id == actor_id:
        return None
    if (engine_url is not None and engine_url != server.engine_url) or touches_key:
        return _OWNER_ONLY_RULE
    return None


def reduction_refusal(
    server: Server,
    actor_id: int,
    *,
    max_concurrent: int | None = None,
    node_type: NodeType | None = None,
    single_model_mode: bool | None = None,
    allow_nested_router: bool | None = None,
    residency_enabled: bool | None = None,
    stream_to_upstream: bool | Literal["default"] | None = None,
) -> str | None:
    """A refusal when a non-owner's change would ask *more* of their machine (answer C3).

    The six fields are the run-the-engine knobs that have a direction. Lowering concurrency, making
    a node less preferred, enabling single-model mode, closing the nested-router gate, switching
    residency enforcement *off* and switching the stream-to-upstream lever *off* all reduce what the
    cluster asks or spends, so they pass; anything in the other direction is named in the refusal.
    """
    if server.owner_id == actor_id:
        return None
    widening: list[str] = []
    # #697: a ceiling of 0 is *no ceiling*, so it is the widest value the field can hold.
    # Narrowing an unlimited foreign machine to a number passes (that is a reduction); setting a
    # capped machine to 0 is exactly the widening this check exists to refuse — it would spend
    # every slot the owner never authorised.
    if max_concurrent is not None and _cap_effective(max_concurrent) > _cap_effective(
        server.max_concurrent
    ):
        widening.append(
            f"max_concurrent would rise from {_cap_words(server.max_concurrent)} "
            f"to {_cap_words(max_concurrent)}"
        )
    if node_type is not None:
        before = NODE_PREFERENCE[server.node_type or NodeType.auto]
        after = NODE_PREFERENCE[node_type]
        if after > before:
            widening.append(
                f"node type {server.node_type.value} → {node_type.value} asks the cluster to send "
                "it more traffic"
            )
    if single_model_mode is not None and not single_model_mode and server.single_model_mode:
        widening.append("turning off single-model mode admits more concurrent models")
    if residency_enabled is not None and residency_enabled and not server.residency_enabled:
        # #439: the direction is the opposite of the other four. Enforcement does not ask the machine
        # for more work — it makes arriving callers wait for a conversation the router is protecting,
        # which spends the *owner's* other traffic. Switching it off is a reduction; switching it on
        # for somebody else's box is not an administrator's call to make.
        widening.append("turning on conversation residency makes other callers wait longer")
    if stream_to_upstream is not None:
        # #434, same shape as #439's rule two lines above. Turning the lever on does not spend more of
        # the engine's capacity — it asks that engine to answer differently, streaming an answer the
        # caller did not ask to stream. Whether that is the right thing for *this* machine is what the
        # per-family probe exists to find out, and it is the owner's call either way. The proposal is
        # resolved through the engine family before it is judged: `"default"` is not a no-op here,
        # because handing the decision back can switch the lever on for a family a probe has turned on.
        wanted = (family_statement(server.engine_type)[0]
                  if stream_to_upstream == "default" else bool(stream_to_upstream))
        if wanted and not stream_to_upstream_enabled(server):
            widening.append("turning on stream-to-upstream changes how the owner's engine is asked")
    if allow_nested_router is not None and allow_nested_router and not server.allow_nested_router:
        widening.append("opening the nested-router gate makes a refused engine routable")
    if not widening:
        return None
    return f"{_REDUCTION_RULE} This edit: {'; '.join(widening)}."


async def availability_refusal(
    db: AsyncSession,
    server: Server,
    actor_id: int,
    *,
    mode: ModelAccessMode | None = None,
    selection: list[str] | None = None,
) -> str | None:
    """A refusal when a non-owner's #99 change would reveal models the owner had hidden.

    Compared as sets of *currently routable* models rather than as mode names, because the modes do
    not line up in order: moving from `blocklist` (all routable) to `allowlist` with two ids is a
    reduction, while moving the other way with the same selection is a widening. Anything that makes
    a model routable that is not routable now is refused.
    """
    if server.owner_id == actor_id or (mode is None and selection is None):
        return None
    now = await _available_ids(db, server, mode=None, selection=None)
    after = await _available_ids(db, server, mode=mode, selection=selection)
    revealed = sorted(after - now)
    if not revealed:
        return None
    listed = ", ".join(revealed[:5]) + (" …" if len(revealed) > 5 else "")
    return (
        f"{_REDUCTION_RULE} This edit: model availability would expose {len(revealed)} hidden "
        f"model(s): {listed}."
    )


async def split_import_changes(
    db: AsyncSession, server: Server, actor_id: int, changes: ServerChanges, *, restore: bool = False
) -> tuple[ServerChanges, list[str]]:
    """Partition a bulk-config entry into what an admin may apply to a foreign server (#243).

    The config import is additive and idempotent (§10.2): refusing the whole entry because one field
    is out of bounds would make an exported fleet fail to re-import forever. So the allowed fields
    are kept and the refused ones are named — the same shape #141 already uses to skip a widening
    share change while applying the rest. The refusal sentences are the ones the REST surface answers
    with, so an import log and an agent's 403 cannot drift apart.

    The two #99 fields travel as a pair: mode and selection only mean something together, and
    checking them separately could let a widening selection through under an unchanged mode.

    `restore` (#286, the maintainer's answer A on this ticket) lifts the monotonic-down gate and the
    availability gate: a config document is what an operator re-applies when they broke a
    configuration, and a restore that could only lower a foreign server would leave the broken half of
    the fleet broken while the request history, users and keys stay intact — which is the trade the
    maintainer accepted for a backup, on condition the write is loud. What it does **not** lift is the
    credential gate below: an engine URL and an engine key decide what the router talks to on somebody
    else's hardware, an export never carried either, and a restore repairs configuration rather than
    credentials. #141's share rule is likewise untouched — it is a different rule, about who may read
    the server, and widening it is not a repair of anything.
    """
    if server.owner_id == actor_id:
        return changes, []

    keep: dict[str, Any] = {
        "name": changes.name,
        "display_name": changes.display_name,
        "share_scope": changes.share_scope,
        "share_user_ids": changes.share_user_ids,
        # #693: kept here, narrowed at the same call site as `share_scope` — #141's schedule rule is
        # that same sharing gate with a minute-level test, and the import already skips (and logs) a
        # widening `share_scope` rather than refusing the entry, so the schedule follows the shape the
        # field's own rule lives in instead of inventing a third one.
        "share_windows_json": changes.share_windows_json,
        "enabled": changes.enabled,
        "engine_url": changes.engine_url,
        "upstream_api_key": changes.upstream_api_key,
        "max_concurrent": changes.max_concurrent,
        "node_type": changes.node_type,
        "single_model_mode": changes.single_model_mode,
        "residency_enabled": changes.residency_enabled,
        "allow_nested_router": changes.allow_nested_router,
        "model_access_mode": changes.model_access_mode,
        "model_selection": changes.model_selection,
    }
    refused: list[str] = []

    credential = credential_refusal(
        server,
        actor_id,
        engine_url=changes.engine_url,
        touches_key=changes.touches_credential(),
    )
    if credential is not None:
        refused.append(credential)
        for field in ("engine_url", "upstream_api_key"):
            keep[field] = None

    if restore:
        # Everything the reduce-only gate would have refused is kept, including the #99 pair: the
        # caller said this document is the state they want back. The refusals above stay refused.
        return ServerChanges(**keep), refused

    # Checked field by field, so one over-reach does not take the entry's other reductions with it.
    for field in ("max_concurrent", "node_type", "single_model_mode", "allow_nested_router",
                  "residency_enabled", "stream_to_upstream"):
        reason = reduction_refusal(server, actor_id, **{field: getattr(changes, field)})
        if reason is not None:
            keep[field] = None
            refused.append(reason)

    availability = await availability_refusal(
        db, server, actor_id, mode=changes.model_access_mode, selection=changes.model_selection
    )
    if availability is not None:
        keep["model_access_mode"] = None
        keep["model_selection"] = None
        refused.append(availability)

    return ServerChanges(**keep), refused


async def foreign_edit_refusal(
    db: AsyncSession, server: Server, actor_id: int, changes: ServerChanges
) -> str | None:
    """An explanation when a non-owner actor's edit goes beyond an administrator's authority.

    ``None`` means the edit is allowed: the actor owns the server, or every field they touched is
    either a label (B2), a narrowing (C3), or unchanged. Several refusals are reported together — a
    caller that is both re-pointing the engine and raising the limit should learn both in one answer,
    not discover them one round trip at a time.

    Sharing is *not* checked here: #141's ``sharing_widen_check`` owns it, is shared with the import
    path, and already carries its own wording.
    """
    problems = [
        reason
        for reason in (
            credential_refusal(
                server,
                actor_id,
                engine_url=changes.engine_url,
                touches_key=changes.touches_credential(),
            ),
            reduction_refusal(
                server,
                actor_id,
                max_concurrent=changes.max_concurrent,
                node_type=changes.node_type,
                single_model_mode=changes.single_model_mode,
                allow_nested_router=changes.allow_nested_router,
                residency_enabled=changes.residency_enabled,
                stream_to_upstream=changes.stream_to_upstream,
            ),
            await availability_refusal(
                db, server, actor_id, mode=changes.model_access_mode, selection=changes.model_selection
            ),
        )
        if reason is not None
    ]
    return " ".join(problems) if problems else None


async def snapshot(db: AsyncSession, server: Server) -> dict[str, Any]:
    """The fields an audit line describes, captured *before* the write happens.

    Includes the live grant ids (#141's rows) so an admin narrowing sharing reads back as what they
    actually did — "dropped 2 user(s)" — rather than a bare count that changes on every submit.
    """
    grants = (
        await db.exec(select(ServerUser.user_id).where(ServerUser.server_id == server.id))
    ).all()
    return {
        "owner_id": server.owner_id,
        "name": server.name,
        "display_name": server.display_name,
        "engine_url": server.engine_url,
        "max_concurrent": server.max_concurrent,
        "node_type": server.node_type.value,
        "single_model_mode": server.single_model_mode,
        "residency_enabled": server.residency_enabled,
        # #434: both halves of the lever's state, because the audit line is about the outcome. A row
        # whose column is NULL and whose family default is off, handed back to the family, changed
        # nothing an owner can observe; a `true` that turns the verdict on did.
        "stream_to_upstream": server.stream_to_upstream,
        "stream_to_upstream_effective": stream_to_upstream_enabled(server),
        # Read by `describe()` to resolve a `"default"` proposal against this row's engine family: the
        # audit line has to say what the save left in place, and NULL means whatever that family says.
        "engine_type": server.engine_type,
        "allow_nested_router": server.allow_nested_router,
        "model_access_mode": server.model_access_mode.value,
        "model_selection": json.loads(server.model_selection_json or "[]"),
        "share_scope": server.share_scope.value,
        "share_user_ids": sorted(grants),
        # #693: the stored blob, compared as text by `describe()` and described as a schedule line. It is
        # not in ENGINE_ANSWER_FIELDS: when a machine is offered changes nothing about what it answers.
        "share_windows_json": server.share_windows_json,
        "enabled": server.enabled,
        "has_engine_key": server.engine_api_key_enc is not None,
        # Compared by `engine_answers_may_have_moved` (#328), never described: an audit line says
        # "replaced the engine key", and the ciphertext is not something to copy into an edit row.
        # Not a secret leak in this dict — `snapshot()` is in-process, pre-write, and unexported.
        "engine_key_ciphertext": server.engine_api_key_enc,
    }


# What the engine can answer differently (#328): the fields whose value decides which routes exist,
# what the engine mounts, whether a request is admitted, and whether the router may dial what it
# found. Everything else on a server row is attributional — a label, who is granted access, whose
# priority a key carries — and a save of one of those must not ask the engine anything.
#
# `node_type` is deliberately absent: it is the router's own guess about the hardware, and
# #255's inference reads it out of the engine's answers rather than the other way round.
# `model_selection` is in the comparison but not in this tuple, because it is compared as a set
# (see `engine_answers_may_have_moved`), and `enabled` is compared as a direction.
ENGINE_ANSWER_FIELDS: tuple[str, ...] = (
    "engine_url",
    "engine_key_ciphertext",
    "max_concurrent",
    "single_model_mode",
    "allow_nested_router",
    "model_access_mode",
)


def engine_answers_may_have_moved(before: dict[str, Any], server: Server) -> bool:
    """Whether an accepted edit changed something only the engine can answer (#328).

    Compared against the pre-write snapshot rather than against which fields were *sent*: both
    surfaces echo unchanged values back (the page posts every control, a read-modify-write REST
    payload names every field), so "the key was in the payload" is not "the key was changed". This
    is the condition that drives the forced re-probe on both surfaces, and it is why an
    ordinary Save of a row nobody touched still costs the engine nothing.

    #319 is why the engine key is in here: a verdict gathered without a key is acted on as
    configured, so putting a key on afterwards changes what is true about the server while the
    stored route matrix still holds the keyless answers, and clearing it is the same event in the
    other direction. The **ciphertext** is compared rather than a set/cleared flag, because
    *swapping* one key for another is the same kind of change — and unlike every other field here,
    a credential can never be echoed back by a round trip: no read returns it, so naming it is
    always a deliberate act. Fernet's randomised output means re-typing the same key re-probes as
    well, which is the safe direction: an operator who retypes a key is asking about that engine.

    `enabled` is not a value comparison, because the two directions are not the same event: an
    enable means the operator wants this machine serving again, and a row that sat disabled got no
    fresh answer while it was off. A disable is not a question for the engine — nothing routes to
    it — so asking would spend #328's stated cost (nine route probes, and on a single-model card a
    model swap) to learn something no request will use.
    """
    after = {
        "engine_url": server.engine_url,
        "engine_key_ciphertext": server.engine_api_key_enc,
        "max_concurrent": server.max_concurrent,
        "single_model_mode": server.single_model_mode,
        "allow_nested_router": server.allow_nested_router,
        "model_access_mode": server.model_access_mode.value,
        "model_selection": json.loads(server.model_selection_json or "[]"),
    }
    if any(before.get(field) != after[field] for field in ENGINE_ANSWER_FIELDS):
        return True
    # The selection is a set, not a sequence: the settings form resubmits it sorted, while a REST
    # payload or an older row may hold it in discovery order. Comparing it as ordered would make an
    # ordinary Save look like an edit and ask the engine nine questions for nothing — the same
    # set-vs-sequence rule `describe()` already applies to the audit sentence.
    if sorted(map(str, before["model_selection"])) != sorted(map(str, after["model_selection"])):
        return True
    return not before["enabled"] and server.enabled


def describe(before: dict[str, Any], changes: ServerChanges) -> list[str]:
    """Human-readable "what changed", from the pre-write snapshot and the proposed edit.

    Written to be read by the server's owner, who was not in the room: each entry names the setting
    and its old and new value, not a column name and a blob.
    """
    out: list[str] = []
    if changes.name is not None and changes.name != before["name"]:
        out.append(f"renamed '{before['name']}' to '{changes.name}'")
    if changes.display_name is not None and (changes.display_name or None) != before["display_name"]:
        label = changes.display_name or "(none)"
        out.append(f"display label '{before['display_name'] or '(none)'}' to '{label}'")
    if changes.engine_url is not None and changes.engine_url != before["engine_url"]:
        # Reported without credentials (#275), mirroring how the engine API key above is reported as
        # "replaced"/"cleared" rather than echoed. A row written before the guard refused userinfo
        # (`http://user:password@engine.host`, which httpx sends as Basic auth) still exists, and this
        # sentence is copied into `serveredit.changes_json`, shown on the server's edit page, and put
        # on the notification bus — so echoing the stored URL would publish that password to all three.
        out.append(
            f"engine URL '{redact_url(before['engine_url'] or '')}' to "
            f"'{redact_url(changes.engine_url)}'"
        )
    if changes.max_concurrent is not None and changes.max_concurrent != before["max_concurrent"]:
        out.append(
            f"max concurrent {_cap_words(before['max_concurrent'])} "
            f"to {_cap_words(changes.max_concurrent)}"
        )
    if changes.node_type is not None and changes.node_type.value != before["node_type"]:
        out.append(f"node type {before['node_type']} to {changes.node_type.value}")
    if changes.single_model_mode is not None and changes.single_model_mode != before["single_model_mode"]:
        out.append(f"single-model mode {'on' if changes.single_model_mode else 'off'}")
    if changes.residency_enabled is not None and changes.residency_enabled != before["residency_enabled"]:
        # #439, phrased for the owner who was not in the room: this is the setting that makes other
        # callers wait for a conversation, so "on" needs saying in those words and not as a flag.
        out.append(
            "conversation residency enforcement on (other callers may wait for a protected "
            "conversation)" if changes.residency_enabled else "conversation residency enforcement off"
        )
    if changes.allow_nested_router is not None and changes.allow_nested_router != before["allow_nested_router"]:
        out.append(f"nested-router gate {'open' if changes.allow_nested_router else 'closed'}")
    # #434: the audit line names the position the row was put in and what that leaves in force,
    # because the two are not the same sentence here. `"default"` is a real edit — it hands the decision
    # back — and what it leaves depends on this row's engine family, so the effect is resolved against the
    # snapshot rather than guessed from the spelling. The *comparison*, though, is between positions, and
    # `"default"` and a NULL column are one position: the select every card starts on must be able to echo
    # an untouched row without announcing a change nobody made.
    proposed_stream = (before["stream_to_upstream"] if changes.stream_to_upstream is None
                       else None if changes.stream_to_upstream == "default"
                       else bool(changes.stream_to_upstream))
    if (changes.stream_to_upstream is not None
            and proposed_stream != before["stream_to_upstream"]):
        stream_position = ("the engine family's default" if changes.stream_to_upstream == "default"
                           else "on" if changes.stream_to_upstream else "off")
        stream_verdict = (family_statement(before.get("engine_type"))[0]
                          if changes.stream_to_upstream == "default"
                          else bool(changes.stream_to_upstream))
        effect = ("a non-streamed caller gets the stream reassembled" if stream_verdict
                  else "the engine is asked for one body")
        out.append(f"stream-to-upstream set to {stream_position} — {effect}")
    if changes.model_access_mode is not None and changes.model_access_mode.value != before["model_access_mode"]:
        out.append(f"model availability {before['model_access_mode']} to {changes.model_access_mode.value}")
    if changes.model_selection is not None and sorted(map(str, changes.model_selection)) != sorted(
        map(str, before["model_selection"])
    ):
        hidden = [m for m in changes.model_selection if m not in before["model_selection"]]
        restored = [m for m in before["model_selection"] if m not in changes.model_selection]
        if hidden:
            out.append(f"hid {len(hidden)} model(s): {', '.join(map(str, hidden[:5]))}")
        if restored:
            out.append(f"made {len(restored)} model(s) routable again: {', '.join(map(str, restored[:5]))}")
    if changes.share_scope is not None and changes.share_scope.value != before["share_scope"]:
        out.append(f"share scope {before['share_scope']} to {changes.share_scope.value}")
    if changes.share_user_ids is not None:
        # The owner is never stored as a grantee (they always have access), so comparing with them
        # removed is what the write actually does — otherwise a form that echoes the owner's id back
        # would claim a grant was added.
        wanted = {u for u in changes.share_user_ids if u != before["owner_id"]}
        current = set(before["share_user_ids"])
        for verb, ids in (("removed", sorted(current - wanted)), ("added", sorted(wanted - current))):
            if ids:
                out.append(f"{verb} {len(ids)} share grant{'s' if len(ids) != 1 else ''}")
    if changes.share_windows_json is not None and (
        changes.share_windows_json != (before["share_windows_json"] or "[]")
    ):
        # #693: named as the schedule rather than as a blob, because this line is what the owner reads
        # on their history card to work out who opened their machine up. Both sides are described, so a
        # narrowing says "Mon-Fri 09:00-17:00 UTC became Mon-Wed 09:00-17:00 UTC" rather than naming a
        # field the owner has to decode.
        out.append(
            "sharing schedule "
            f"{describe_schedule(before['share_windows_json'])} became "
            f"{describe_schedule(changes.share_windows_json)}"
        )
    if changes.enabled is not None and changes.enabled != before["enabled"]:
        out.append("took the server out of rotation" if not changes.enabled else "enabled it")
    if changes.upstream_api_key is not None:
        out.append("engine API key " + ("cleared" if not changes.upstream_api_key else "replaced"))
    return out


def describe_param_changes(
    before: dict[str, Any], after: dict[str, Any], *, model: str
) -> list[str]:
    """What changed in one model's stored generation defaults, in words an owner can read (#243 D).

    Params are a free-form blob, so this compares the two stored mappings key by key rather than
    pretending to know the vocabulary: added, removed and retuned keys are named with their values, and
    an unchanged blob produces nothing — a re-submit that changed no value is not an event worth
    announcing, which is the same rule `record_edit` applies to a no-op server PATCH.

    The model id is carried in every sentence because a server's edit history mixes server-level
    changes with per-model ones: an owner reading the card has to be able to tell which model an
    administrator touched.
    """
    if before == after:
        return []
    if not after:
        return [f"cleared the generation defaults of model '{model}'"]
    if not before:
        listed = ", ".join(f"{k} {_print(v)}" for k, v in sorted(after.items())[:5])
        more = f" (+{len(after) - 5} more)" if len(after) > 5 else ""
        return [f"set the generation defaults of model '{model}': {listed}{more}"]
    changed = [
        f"{k} {_print(before[k])} → {_print(after[k])}"
        for k in sorted(before.keys() & after.keys()) if before[k] != after[k]
    ]
    added = [f"{k} {_print(after[k])}" for k in sorted(after.keys() - before.keys())]
    removed = [f"{k}" for k in sorted(before.keys() - after.keys())]
    parts: list[str] = []
    if changed:
        parts.append(f"changed model '{model}' defaults: {', '.join(changed[:5])}"
                     + (f" (+{len(changed) - 5} more)" if len(changed) > 5 else ""))
    if added:
        parts.append(f"added to model '{model}' defaults: {', '.join(added[:5])}")
    if removed:
        parts.append(f"removed from model '{model}' defaults: {', '.join(removed[:5])}")
    return parts


def _print(value: Any) -> str:
    """A stored param value rendered for a history line — compact JSON for anything structured."""
    if isinstance(value, str):
        return f"'{value}'"
    try:
        return json.dumps(value, separators=(",", ":"))
    except (TypeError, ValueError):  # a hand-edited blob must still be describable
        return str(value)


def describe_capability_changes(
    before: dict[str, Any], after: dict[str, Any], *, model: str
) -> list[str]:
    """What changed in one model's capability overlay, in words an owner can read (#273 D).

    One sentence per scope, because the two scopes are different claims of different weight:
    ``declared`` is the operator's word and outranks every observation when routing reads the row,
    while a door's map is something a probe saw on one wire. An owner reading their card has to see
    which of the two an administrator rewrote, and which door when it is a door.

    A scope that changed nothing contributes nothing, and an unchanged overlay contributes nothing at
    all — re-importing a document that already matches the fleet is not an event worth announcing,
    the same rule `describe_param_changes` and `record_edit` apply to a no-op. The model id is named
    in every sentence for the same reason as there: a server's trail mixes server-level changes with
    per-model ones, and "capability tags changed" on a three-model machine is not actionable.
    """
    if before == after:
        return []
    out = [_overlay_scope_sentence(
        before.get(DECLARED_SCOPE) or {}, after.get(DECLARED_SCOPE) or {},
        noun="declared capability tags", model=model)]
    doors_before = before.get(PROTOCOLS_SCOPE) or {}
    doors_after = after.get(PROTOCOLS_SCOPE) or {}
    for door in sorted(set(doors_before) | set(doors_after)):
        out.append(_overlay_scope_sentence(
            doors_before.get(door) or {}, doors_after.get(door) or {},
            noun=f"observed capability flags on the {door} door", model=model))
    return [line for line in out if line]


def _overlay_scope_sentence(
    before: dict[str, bool], after: dict[str, bool], *, noun: str, model: str
) -> str:
    """One overlay scope's difference as one sentence: what moved, what was added, what went away.

    Explicit `false` is said as `false` rather than as a removal, because the two mean different
    things to routing (#64): a stored `false` excludes the model from a request that needs that
    capability, while an absent key only ranks it last. An owner reading this line must be able to
    tell those apart, so a key that was dropped is named without a value and a key turned off is
    named with `false`.
    """
    if before == after:
        return ""
    if not after:
        return f"cleared the {noun} of model '{model}'"
    if not before:
        listed = ", ".join(f"{k} {_print(after[k])}" for k in sorted(after)[:5])
        more = f" (+{len(after) - 5} more)" if len(after) > 5 else ""
        return f"set the {noun} of model '{model}': {listed}{more}"
    changed = [f"{k} {_print(before[k])} → {_print(after[k])}"
               for k in sorted(before.keys() & after.keys()) if before[k] != after[k]]
    added = [f"{k} {_print(after[k])}" for k in sorted(after.keys() - before.keys())]
    removed = [f"{k}" for k in sorted(before.keys() - after.keys())]
    parts: list[str] = []
    if changed:
        parts.append(", ".join(changed[:5])
                     + (f" (+{len(changed) - 5} more)" if len(changed) > 5 else ""))
    if added:
        parts.append(f"added {', '.join(added[:5])}")
    if removed:
        parts.append(f"removed {', '.join(removed[:5])}")
    return f"changed the {noun} of model '{model}': " + "; ".join(parts)


def _price(value: float | None) -> str:
    """One price column as a history line says it (#286): `unpriced` is a fact, not a zero.

    A row with no stored number contributes nothing to the tie-breaker (§6.5), so saying `0` would
    describe a different server than the one the owner has: an unpriced model is priced by nobody,
    and a model priced at 0 was priced deliberately.
    """
    return "unpriced" if value is None else f"{value:g}"


def describe_price_changes(before: dict[str, float | None], after: dict[str, float | None],
                           *, model: str) -> list[str]:
    """What moved in one model's price, in words the owner can read (#286).

    A restore is the only way an administrator's write can reach a foreign row — #243 prices are
    strictly the owner's — so this sentence is what turns that lift from an invisible reprice into an
    attributable one: which of the three columns moved, from what to what, on which model. The unit is
    named once per sentence rather than after every number, because all three columns share it and an
    owner reading "in 0.5 → 1, cached in 0.1 → 0.2 USD/Mtok" still has to know what the numbers mean.

    A column the document did not name is not a change, and a row whose numbers already matched produces
    nothing at all: re-applying a document that matches the fleet is not an event worth announcing, the
    same rule `describe_param_changes` and `record_edit` apply to a no-op.
    """
    moved = [
        f"{label} {_price(before.get(key))} → {_price(after.get(key))}"
        for key, label in PRICE_FIELDS
        if before.get(key) != after.get(key)
    ]
    if not moved:
        return []
    return [f"changed model '{model}' prices: {', '.join(moved)} USD/Mtok"]


def params_applied_summary(model: str, moved: list[str]) -> list[str]:
    """One history line for "these defaults were pushed across a server" (#243 D).

    `moved` holds the models whose stored blob actually changed, so a server where the copy was
    already identical produces nothing rather than an event that changed nothing. Named in full up to
    five, because an owner reading the card needs to know which of their models an administrator
    overwrote.
    """
    if not moved:
        return []
    listed = ", ".join(moved[:5]) + (f" (+{len(moved) - 5} more)" if len(moved) > 5 else "")
    return [f"applied model '{model}' defaults to {len(moved)} other model(s): {listed}"]


BENCHMARK_ACTION_PREFIX = "benchmarked model"


async def record_benchmark_press(
    db: AsyncSession, server: Server, actor: User, model: str, *, source: str,
    now: datetime | None = None,
) -> bool:
    """Record a foreign administrator's benchmark press and batch the owner notification (#1038).

    An admin may benchmark a machine they do not own, and #243's shape applies: every press writes a
    durable `serveredit` row naming the actor and the model (an owner's own press writes nothing, as
    with any other edit), while the `server_edited_by_admin` announcement is batched to **one per
    server per rolling 24 hours** so a calibration sweep is not a notification storm. Returns whether
    this press emitted the announcement.
    """
    if server.owner_id == actor.id:
        return False
    from ..models import ServerEdit

    current = now or utcnow()
    since = current - timedelta(hours=24)
    recent = (
        await db.exec(
            select(ServerEdit.id).where(
                ServerEdit.server_id == server.id,
                ServerEdit.at >= since,
                ServerEdit.changes_json.like(f"%{BENCHMARK_ACTION_PREFIX}%"),
            ).limit(1)
        )
    ).first()
    announce = recent is None
    await record_edit(
        db, server, actor, [], source=source,
        action=f"{BENCHMARK_ACTION_PREFIX} '{model}'", announce=announce,
    )
    return announce


async def record_edit(
    db: AsyncSession,
    server: Server,
    actor: User,
    summary: list[str],
    *,
    source: str,
    action: str | None = None,
    announce: bool = True,
) -> None:
    """Record an administrator's accepted change to someone else's server, and announce it (#243 D).

    A no-op for an owner editing their own server: D exists for the case where the person who
    changed the server was not the person who owns it. `action` names something the field-by-field
    summary cannot express — revoke, delete, a forced re-probe.

    `source` is which surface the write arrived on (#285), required rather than defaulted so a new
    write path cannot add an anonymous trail row: the row is the owner's only evidence of what
    happened, and "an admin edited it" without the surface is the reading the ticket exists to kill.
    A value outside `models.EDIT_SOURCES` is refused here rather than stored, so the vocabulary stays
    machine-readable and a typo surfaces in the test that introduced it.

    The actor's username is copied into the row rather than joined: an account renamed or deleted
    later must not rewrite history, and the point of the record is who did it *then*. The notification
    is fire-and-forget (`emit` never raises): an owner who has notifications switched off still gets
    the durable row, and a broken bus must not fail the admin's write.

    `announce=False` writes the row and its log line without the per-server event (#299). One value
    exists for one reason: the account cascade stops a whole fleet with a single act, and that act
    already announces itself account-wide (#294's `account_deleted`), so emitting here would post one
    alert per machine for something that happened once — and the notification bus has a per-minute
    rate guard, so on a large account the later alerts would be dropped anyway while the rows are not.
    The row is still the owner's evidence, which is what #243 D is about; only the notice is shared.
    """
    if source not in EDIT_SOURCES:
        raise ValueError(
            f"unknown edit source {source!r}; the ledger accepts {', '.join(EDIT_SOURCES)}"
        )
    if server.owner_id == actor.id:
        return
    changes = list(summary)
    if action is not None:
        changes.append(action)
    if not changes:
        return  # a PATCH that changed nothing is not an event worth announcing
    row = ServerEdit(
        server_id=server.id,
        actor_id=actor.id,
        actor_name=actor.username,
        changes_json=json.dumps(changes),
        source=source,
    )
    db.add(row)
    await db.commit()
    log.warning(
        "admin_edited_foreign_server",
        server_id=server.id,
        server_name=server.name,
        actor_id=actor.id,
        actor_name=actor.username,
        source=source,
        changes=changes,
    )
    if not announce:
        return  # the durable row and the log line above are the whole record (#299)
    emit(
        ServerEditedByAdmin(
            server_id=server.id,
            server_name=server.name,
            actor_name=actor.username,
            changes=changes,
            source=source,
        )
    )


def _row_out(row: ServerEdit) -> dict[str, Any]:
    try:
        changes = json.loads(row.changes_json or "[]")
    except json.JSONDecodeError:  # a hand-edited row must not make the history unreadable
        changes = [row.changes_json]
    return {
        "id": row.id,
        "actor_name": row.actor_name,
        "source": row.source,
        # Rendered once here so the card and the trail page (#285) cannot word the same row twice.
        "source_label": edit_source_label(row.source),
        "at": row.at,
        "changes": [str(c) for c in changes],
    }


async def edit_history(db: AsyncSession, server_id: int, limit: int = 50) -> list[dict[str, Any]]:
    """The recorded administrator edits for one server, newest first."""
    rows = (
        await db.exec(
            select(ServerEdit)
            .where(ServerEdit.server_id == server_id)
            .order_by(ServerEdit.at.desc(), ServerEdit.id.desc())
            .limit(limit)
        )
    ).all()
    return [_row_out(row) for row in rows]


async def latest_edits(
    db: AsyncSession,
    server_ids: list[int],
    cutoffs: Mapping[int, datetime] | None = None,
) -> dict[int, dict[str, Any]]:
    """The most recent recorded edit per server, for the cards (one query, no N+1).

    `cutoffs` (#978) is the owner's dismiss stamp per server: a server whose newest edit is at or before
    its stamp contributes nothing, which is what makes the card's alert line clearable. Rows are never
    deleted — `edit_history` above is the trail page and the REST door, and it sees every row whatever
    the stamp says — and a later foreign edit is above the cutoff, so the line comes back on its own.
    """
    if not server_ids:
        return {}
    rows = (
        await db.exec(
            select(ServerEdit).where(ServerEdit.server_id.in_(server_ids)).order_by(
                ServerEdit.at.desc(), ServerEdit.id.desc()
            )
        )
    ).all()
    latest: dict[int, dict[str, Any]] = {}
    for row in rows:  # ordered newest-first, so the first row per server is the latest
        if row.server_id in latest:
            continue
        cutoff = cutoffs.get(row.server_id) if cutoffs else None
        if cutoff is not None and row.at <= cutoff:
            continue  # the owner dismissed everything up to this instant
        latest[row.server_id] = _row_out(row)
    return latest
