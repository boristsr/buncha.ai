"""Client-key self-service API (§10.1, §10.2): create / list / revoke sk-lr-… keys.

Keys are high-entropy, shown once, stored as SHA-256. Revoking clears the auth cache
so the key stops authenticating immediately.
"""
from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy import func
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..auth.account_state import admin_authority_holds
from ..auth.deps import require_active_account, require_user
from ..auth.keys import evict_client_key
from ..auth.tokens import generate_client_key, hash_token, key_prefix
from ..config import get_settings
from ..db import session_scope
from ..models import ClientKey, RequestLog, User, utcnow
from ..schemas.admin import (
    KeyCreate,
    KeyCreated,
    KeyIdentified,
    KeyIdentify,
    KeyOut,
    KeySnippetsOut,
    KeyUpdate,
)
from .login_guard import charge_key_identify, refund_key_identify
from .row_id import RowId
from .snippets import (
    base_netloc,
    client_base_url,
    key_config_view,
    model_context,
    pinned_params,
    render_snippets,
    validated_base_override,
    validated_model_override,
)

router = APIRouter(prefix="/admin/api/v1/keys", tags=["admin-keys"])


async def last_used_by_key(db: AsyncSession, key_ids: list[int]) -> dict[int, datetime]:
    """Newest ``RequestLog.ts`` per key id (§10.1). Derived from the request log rather than
    a stored column, so there is no write on the hot request path. Shared by the REST and web
    key views. Empty map for keys that have never been used."""
    if not key_ids:
        return {}
    rows = (await db.exec(
        select(RequestLog.key_id, func.max(RequestLog.ts))
        .where(RequestLog.key_id.in_(key_ids))
        .group_by(RequestLog.key_id)
    )).all()
    return {kid: ts for kid, ts in rows if kid is not None}


async def owner_names_by_key(db: AsyncSession, key_ids: list[int]) -> dict[int, str]:
    """Username per key id, for the Keys page's owner column (#821).

    An admin's `/keys` lists every account's keys — `_list_keys` drops its `user_id` filter for an
    admin — so the page has to say *whose* key each row is or it cannot label the table honestly.
    A plain account never reaches this: its query already filters to its own rows, and the page
    keeps that view's own heading.

    Read-only and derived, like `last_used_by_key` above: no stored column and no write on the
    request path. Missing ids are absent rather than blank, so a key whose account was deleted
    renders as the page's own "gone" wording instead of an empty cell.
    """
    if not key_ids:
        return {}
    rows = (await db.exec(
        select(ClientKey.id, User.username)
        .join(User, User.id == ClientKey.user_id)
        .where(ClientKey.id.in_(key_ids))
    )).all()
    return {kid: name for kid, name in rows if kid is not None}


def _to_out(record: ClientKey, last_used_at: datetime | None = None) -> KeyOut:
    return KeyOut(
        id=record.id, name=record.name, key_prefix=record.key_prefix,
        priority=record.priority, privacy_mode=record.privacy_mode,
        created_at=record.created_at, revoked_at=record.revoked_at,
        last_used_at=last_used_at, waiting_bound=record.waiting_bound,
    )


@router.post("", response_model=KeyCreated, status_code=201)
async def create_key(
    payload: KeyCreate,
    user: User = Depends(require_active_account),
    db: AsyncSession = Depends(session_scope),
) -> KeyCreated:
    """Mint a client key — the ``sk-lr-…`` credential that calls the OpenAI-compatible ``/v1`` proxy.

    The plaintext `key` appears once in the response and is stored only as SHA-256, so it cannot be
    recovered: a lost key is revoked and replaced, never looked up. Any **active** logged-in account
    may mint one, and it belongs to that account: which servers and virtual profiles it may reach is
    what that account owns or has been shared, decided per request (#10.3). A deactivated account is
    refused 403 (#292) — its existing keys are already refusing inference, so minting one would hand
    out a credential that cannot work, and revoking what it holds stays available. `priority` (low / medium / high) bounds
    the queue rank: a request's `x-priority` header orders it **inside** that tier and can never lift it
    above the tier its credential carries (#402), which is why the two together are nine dispatch levels,
    and the lower rank goes first when a server's slots are saturated (§6.1) — it never preempts a request
    already running. The fourth `KeyPriority` member, `anonymous`, is rejected here with a 422: it is the
    tier a
    request with *no* credential queues on (#208), so minting it onto a key would hand that key the
    keyless queue position its own credential exists to avoid. `privacy_mode` confines the key to servers its own owner runs, so a prompt on that key never
    crosses to somebody else's hardware. Neither is a choice stuck at minting: `PATCH /{key_id}` writes
    the confinement (#748) and the queue tier (#823), each by the key's owner, so an owner who chose the
    wrong one edits the row instead of revoking the key and re-handing every client a new secret. `GET /{key_id}/snippets` turns this key into ready-to-paste client configs (#123) that
    describe *this* key — the ids it can actually route (#350) — without ever re-printing the secret.
    """
    # #342: naming an exception to the waiting bound is the router's decision, not the key owner's — a
    # bound an account can lift for itself protects nobody — so only an admin may set it. It is refused
    # rather than dropped: a client that tried to name its own exception should hear that it did not.
    if payload.waiting_bound is not None and not admin_authority_holds(user):
        raise HTTPException(
            status_code=403,
            detail="A key's waiting-bound exception is admin-only. Omit `waiting_bound` to inherit the "
                   "router-wide queue_per_key_depth.",
        )
    raw = generate_client_key()
    record = ClientKey(
        user_id=user.id,
        name=payload.name,
        key_hash=hash_token(raw),
        key_prefix=key_prefix(raw),
        priority=payload.priority,
        privacy_mode=payload.privacy_mode,
        waiting_bound=payload.waiting_bound,
    )
    db.add(record)
    await db.commit()
    await db.refresh(record)
    return KeyCreated(
        **_to_out(record).model_dump(), key=raw,
    )


async def identify_own_key(db: AsyncSession, user_id: int, raw: str) -> ClientKey | None:
    """Hash the pasted value and match it against the caller's own keys — nothing else (#793).

    One query, and the owner predicate is inside it: a value belonging to another account misses
    exactly like a value that was never a key, which is the ruling's ownership clause and its
    uniform failure in the same shape — there is no second path for the door to answer differently
    along. No state filter either: a revoked key matches like a live one, because the answer is a
    name and a revoked key's story stays available wherever the key is still visible (#356/#449).
    The value itself goes only into the hash; it reaches no log line and no table (#704's method).
    """
    stmt = select(ClientKey).where(
        ClientKey.user_id == user_id,
        ClientKey.key_hash == hash_token(raw),
    )
    return (await db.exec(stmt)).first()


@router.post("/identify", response_model=KeyIdentified)
async def identify_key(
    payload: KeyIdentify,
    user: User = Depends(require_active_account),
    db: AsyncSession = Depends(session_scope),
) -> KeyIdentified:
    """Paste a key you hold, get its name back — the deliberate lookup #793's ruling asked for.

    A key's value is shown once and cannot be re-read (#675), so an operator who lost the mint
    response had only the printed prefix on the snippets page to compare by eye. This answers the
    question with the **name** and nothing of the value, which satisfies #675's rule instead of
    bending it. The ruling (2026-12-14, comment 24473) settled the shape: full-value match only;
    one identical "No such key." for everything that is not the caller's own live-or-revoked key,
    with no timing difference, so the door is not an oracle over the key table; the pasted value
    reaches no log line, no error message and no table; and the bound follows the failed-sign-in
    guard's pattern — per account, charged before the lookup, refunded on a match. The page door
    (`POST /keys/identify`) answers and refuses with the same words (#60).
    """
    retry_after = charge_key_identify(user.id)
    if retry_after is not None:
        raise HTTPException(
            status_code=429,
            detail=f"Too many key lookups. Try again in {retry_after} seconds.",
            headers={"Retry-After": str(retry_after)},
        )
    record = await identify_own_key(db, user.id, payload.key)
    if record is None:
        # One answer for every miss — a value that was never a key, another account's key, an empty
        # box — and the token stays charged: only misses cost (#793's ruling).
        raise HTTPException(status_code=404, detail="No such key.")
    refund_key_identify(user.id)
    return KeyIdentified(name=record.name)


@router.patch("/{key_id}", response_model=KeyOut)
async def update_key(
    key_id: RowId,
    payload: KeyUpdate,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> KeyOut:
    """Change what may change on a key: its waiting-bound exception, its privacy confinement, and
    (#823) its queue tier.

    Each field has its own door, and the doors differ on purpose (#748's revised ruling, 2026-12-14).

    `waiting_bound` is `queue_per_key_depth`'s exception (#342): a key that legitimately needs more than
    the router-wide number — a heavy client the operator knows and wants served — gets it here rather
    than the bound being switched off for everybody, which is the way a bound gets worked around.
    **Admin-only** (#710): a bound an account lifts for itself protects nobody. `waiting_bound: 0`
    un-bounds that one key; `waiting_bound: null` puts it back under the router-wide number.

    `privacy_mode` is the field #748's ruling made editable (#342 had it fixed at minting). It decides
    which servers the key may reach. **Owner-only**: the key's owner changes it in both directions, and
    an administrator may not change another account's key — a confinement edited by anyone but its
    owner is edited by someone the setting does not bind, and the owner is the only account whose
    interest the confinement serves. The page's warning on the private→shared direction is the
    compensating control for the one direction that widens. The route takes the field whether the
    change widens or narrows: an owner tightening a shared key back to private is the safer direction,
    and refusing only the widening half would leave no way back from a mistake in the other one.

    `priority` is the field #823's ruling made editable (#342 had it fixed at minting, and #823 shipped
    the page half on 2026-12-14). It decides the tier a request queues on when a server's slots are
    contended; it never routes and never preempts what is already running (#402). **Owner-only**, on the
    same reasoning as the confinement and as the page's own route: an administrator raising another
    account's tier is spending a queue position they are not competing for, and the account whose other
    keys sit in that queue is the key's owner. The mint door's validation is applied here rather than a
    new one — three tiers, and #208's keyless tier is not one of them, refused by `KeyUpdate` so both
    doors say one sentence. A revoked key is **written anyway**, unlike the page, which refuses: the page
    refuses because a green flash would read as a save that mattered (#660), and this route cannot flash
    — it returns the row, `revoked_at` included, so the answer already says that tier ranks nothing.
    Refusing here would make the two doors disagree about what is legal rather than about how to say it.

    A caller who neither owns the key nor administers never reaches the field gates — the lookup above
    answers 404, which is the honest answer for a credential that is not theirs. An admin reaches the
    body, because the waiting bound is the admin's to write on any key, and is refused 403 on another
    account's confinement.

    The key's own cache entry is dropped after any write, so a change takes effect on the key's next
    call instead of after the 60 s lookup cache ages out — the bound and the confinement are both read
    from the cached principal, so a change that waited for the TTL would look like it did not take. Only
    this key's entry: a write about one credential has no business discarding every other account's
    (#449). `PATCH` and not `PUT`: the row's remaining fields — its name, its timestamps, and above all
    the secret, which #675 keeps un-editable and un-re-readable — have no update route here, and this
    route must not look like it writes them.
    """
    record = await db.get(ClientKey, key_id)
    if record is None or (record.user_id != user.id and not admin_authority_holds(user)):
        raise HTTPException(status_code=404, detail="Key not found")
    fields = payload.model_fields_set & {"waiting_bound", "privacy_mode", "priority"}
    if not fields:
        return _to_out(record)
    # #710, unchanged by #748: the waiting-bound exception is admin-only — a bound an account lifts for
    # itself protects nobody. Opening the route to owners must not leak this field, and the refusal is
    # the create route's own sentence rather than a new one.
    if "waiting_bound" in fields and not admin_authority_holds(user):
        raise HTTPException(
            status_code=403,
            detail="A key's waiting-bound exception is admin-only. Omit `waiting_bound` to inherit the "
                   "router-wide queue_per_key_depth.",
        )
    # #748's revised ruling (2026-12-14): the confinement is owner-only. An admin may not edit another
    # person's key; the owner is the only account whose interest the setting serves.
    if "privacy_mode" in fields and record.user_id != user.id:
        raise HTTPException(
            status_code=403,
            detail="Only the key's owner may change its privacy confinement.",
        )
    # #823: the tier is the owner's to set, from either door. A 403 rather than a silent drop, because a
    # client that named the field should hear that it did not move — the rule #342 set for the bound
    # beside it, applied to a field an administrator has no business ranking for someone else.
    if "priority" in fields and record.user_id != user.id:
        raise HTTPException(
            status_code=403,
            detail="Only the key's owner may change its queue priority.",
        )
    if "waiting_bound" in fields:
        record.waiting_bound = payload.waiting_bound
    if "priority" in fields:
        # `priority: null` names nothing the row can hold — a key always queues on some tier — and the
        # validator has already refused the one enum member that is not an entitlement, so the null is
        # what is left to refuse. Same sentence shape as the confinement's, for the same reason (#745).
        if payload.priority is None:
            raise HTTPException(
                status_code=422,
                detail="`priority` has no cleared state: a key queues on a tier. Omit the field to leave "
                       "the tier unchanged.",
            )
        record.priority = payload.priority
    if "privacy_mode" in fields:
        # #748: unlike `waiting_bound`, whose `null` is a value (clear the exception, inherit again), the
        # confinement has no cleared state — a key is private or it is shared — so an explicit
        # `privacy_mode: null` names nothing the row can hold. Refuse it with the sentence instead of
        # writing NULL into a NOT NULL column: #745's rule is one validation source and a refused post
        # that says why, and a 500 from a NULL write would say neither. The check sits inside the field
        # block — keyed on `"privacy_mode" in fields` alone it does not narrow the value, and the
        # assignment below would see `bool | None` (the review's mypy error) — so the refusal and the
        # narrowing live in the same block.
        if payload.privacy_mode is None:
            raise HTTPException(
                status_code=422,
                detail="`privacy_mode` has no cleared state: a key is private or it is shared. Omit the "
                       "field to leave the confinement unchanged.",
            )
        record.privacy_mode = payload.privacy_mode
    db.add(record)
    await db.commit()
    evict_client_key(record.key_hash)
    await db.refresh(record)
    return _to_out(record)


@router.get("", response_model=list[KeyOut])
async def list_keys(
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
    deleted: str = Query("all", pattern="^(all|active|deleted)$"),
) -> list[KeyOut]:
    """The client keys the caller owns — all of them for an admin — with no secret attached.

    `?deleted=all|active|deleted` filters on revocation; revoked keys stay listed with `revoked_at`
    rather than disappearing, because the point of the list is auditing what is still live. `key_prefix`
    is the only fragment ever exposed, enough to recognise a key a client is holding. `last_used_at` is
    derived from the newest request-log row for the key rather than a stored column, so nothing is
    written on the hot request path — a key that has never authenticated a `/v1` call reports null, which
    is how an unused credential is spotted. `priority` and `privacy_mode` are reported so a caller can
    tell which keys confine traffic to their own hardware.
    """
    stmt = select(ClientKey).order_by(ClientKey.id)
    if deleted == "active":
        stmt = stmt.where(ClientKey.revoked_at.is_(None))
    elif deleted == "deleted":
        stmt = stmt.where(ClientKey.revoked_at.is_not(None))
    if not admin_authority_holds(user):
        stmt = stmt.where(ClientKey.user_id == user.id)
    rows = (await db.exec(stmt)).all()
    last_used = await last_used_by_key(db, [r.id for r in rows])
    return [_to_out(r, last_used.get(r.id)) for r in rows]


@router.get("/{key_id}/snippets", response_model=KeySnippetsOut)
async def key_snippets(
    key_id: RowId,
    request: Request,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
    base_url: str | None = Query(
        None, description="Override the public base URL the snippets call /v1 on (http/https). "
                          "Must name this router's own host (#450) and carry no whitespace, quote or "
                          "shell character (#952); anything else is 422, never used as typed.",
    ),
    model: str | None = Query(None, description="Concrete model id to bake in; default is a placeholder. "
                          "Letters, digits and `. _ : / @ + -` with optional spaces, at most 256 "
                          "characters: a quote or shell character is 422, because the cards are pasted "
                          "into a shell and a config file (#952)."),
    include_params: bool = Query(
        False,
        description="Inject the model's pinned generation params (#150) into snippets that support "
                    "per-model options (OpenCode/Codex/generic example); off by default.",
    ),
    include_models: bool = Query(
        False,
        description="Write the ids this key can address into OpenCode's `models` block (#350). "
                    "OpenCode does not discover models for a custom OpenAI-compatible provider, so "
                    "without this its picker has nothing to offer. Off by default, which keeps every "
                    "snippet byte-identical to #123.",
    ),
) -> KeySnippetsOut:
    """Ready-to-paste client configs for this key (#123): OpenCode, Codex CLI, Claude Code,
    Open WebUI and a generic OpenAI-compatible block. Snippets reference the key only through
    ``BUNCHA_AI_API_KEY`` — the secret was shown once at creation and is never re-read here, so a
    revoked key still renders its snippets (with ``revoked`` set) and they will not authenticate.
    ``?base_url=`` replaces the base clients call /v1 on; otherwise it is the ``public_url``
    setting, this request's own host, or a localhost fallback. A value that is not an absolute
    http(s) URL, or that names a host other than the one this router would print, is 422 rather than
    used as typed: the snippets are copy-pasted with a key in them, so the router refuses to vouch for
    somebody else's machine (#450). Its **path** is held to the same rule the agent command uses (#951),
    because Claude Code prints ``export ANTHROPIC_BASE_URL=<base>`` with no quotes around it: a path
    carrying whitespace, a quote or an expansion character is a shell argument, not a URL.
    ``?model=`` bakes a concrete ``server/model`` id
    into the snippets — with no model the config prints the ``MODEL_ID`` placeholder. An id outside the
    catalog is still printed (#123's contract), but only if it is an id at all: the cards put the model
    inside a double-quoted assignment, a JSON string and a TOML string, so a quote or a shell character
    there ends the quoting context and the reader pastes a second command (#952).
    ``include_params`` additionally embeds that model's pinned generation params (#150) in the three
    renderings that carry per-model options: OpenCode's ``models.<id>.options``, Codex's two keys it
    understands with the rest as a comment, and the generic curl body. That lookup needs the
    qualified id, un-tombstoned rows, and a server **this key** may route to — the authorized set
    eligibility resolves for the key, not the caller's own servers (#350), so a model shared to the
    key's owner still receives its pins. A bare model id, or a virtual profile id, renders plain
    snippets with no note that nothing was injected.
    ``include_models`` writes every id this key addresses into OpenCode's ``models`` block (#350):
    OpenCode discovers nothing for a custom OpenAI-compatible provider, so that block is the only
    thing its picker can offer, and the flags in it are the router's own capability verdict (#64) —
    an id here is an id this key answers for on ``GET /v1/models``. A key that is not the caller's is 404.

    The four cards whose format has a comment slot also name the baked model's context window
    (#709): ``# context window: 131072 tokens — the figure GET /v1/models reports for this id``. It
    is independent of both flags, and it is absent when no engine reported a window — silence, not a
    ``0`` a client would read as "takes no prompt". OpenCode's two cards carry no such line: they are
    JSON with no comment slot, and their ``limit`` wants an output ceiling the router never learns.
    """
    record = await db.get(ClientKey, key_id)
    if record is None or (record.user_id != user.id and not admin_authority_holds(user)):
        raise HTTPException(status_code=404, detail="Key not found")
    own_base = client_base_url(get_settings(), request)
    try:
        override = validated_base_override(base_url, allowed_netloc=base_netloc(own_base))
        chosen_model = validated_model_override(model)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    base = override or own_base
    # Resolved from the key row, not the caller: a config describes the credential it is generated
    # for, so an admin browsing someone else's key sees what *that key* can route to (#350).
    principal, catalog = await key_config_view(db, record)
    params = await pinned_params(db, principal, chosen_model) if include_params else None
    try:
        tools = render_snippets(base, chosen_model, params, catalog if include_models else None,
                                # Read off the whole catalog, not the gated one: the window is a fact
                                # about the model the snippet names, not part of the picker list (#709).
                                context=model_context(catalog, chosen_model))
    except ValueError as exc:
        # The renderer's own grammar caught the base this route derived — a `public_url` setting that is
        # not a printable address (#952). Answering with the rule is honest; printing a card that
        # executes on paste is not.
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return KeySnippetsOut(
        key_id=record.id,
        key_name=record.name,
        key_prefix=record.key_prefix,
        revoked=record.revoked_at is not None,
        base_url=base,
        tools=tools,
    )


@router.delete("/{key_id}", status_code=204)
async def revoke_key(
    key_id: RowId,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> Response:
    """Revoke a client key so it stops authenticating against ``/v1`` (204, no body).

    A revocation rather than a deletion: the row survives with `revoked_at` stamped, so the request
    history attributed to that key keeps its attribution (§16.8) and the key stays visible in the list.
    Owner-or-admin — somebody else's key answers 404 to a non-admin, as does an unknown id. This key's own
    entry is dropped from the process's lookup cache here, so the cut takes effect on the next call instead
    of after the cache ages out; the other accounts' entries stay, because revoking your own key is not a
    reason to make every other caller re-read theirs (#449). The snippets for a revoked key still render,
    with `revoked` set, and will not authenticate (#123).
    """
    record = await db.get(ClientKey, key_id)
    if record is None or (record.user_id != user.id and not admin_authority_holds(user)):
        raise HTTPException(status_code=404, detail="Key not found")
    record.revoked_at = utcnow()
    db.add(record)
    await db.commit()
    evict_client_key(record.key_hash)
    return Response(status_code=204)
