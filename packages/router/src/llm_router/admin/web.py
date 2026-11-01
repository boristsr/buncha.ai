"""Server-side-rendered auth pages: login, signup (gated), profile, dashboard stub (§10.1, §10.4)."""
from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import jinja2
from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import case, delete, func, or_
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from .. import email_validation
from ..account_rules import validate_username_password
from ..auth.account_state import (
    DISABLED_ADMIN_REFUSAL,
    account_may_route,
    write_refusal,
)
from ..auth.csrf import get_csrf_token, set_csrf_cookie, validate_csrf
from ..auth.deps import get_current_user
from ..auth.flash import clear_flash, peek_flash, set_flash
from ..auth.keys import KeyPrincipal, clear_key_cache
from ..auth.session_epoch import bump_session_epoch, current_epoch
from ..auth.sessions import clear_session_cookie, set_session_cookie
from ..auth.tokens import generate_client_key, generate_tunnel_token, hash_token, key_prefix
from ..capabilities import parse_flags, parse_overlay
from ..command import generate_docker_command
from ..config import REPO_URL, get_settings
from ..db import session_scope
from ..engine_key_migration import drain_stored_keys, key_usage, pending_count
from ..engine_keys import active_key_id, encrypt_engine_key
from ..genparams import (
    KNOWN_PARAM_FIELDS,
    ParamsError,
    build_params,
    stored_params,
)
from ..models import (
    EDIT_SOURCE_WEB,
    ClientKey,
    ConnectMode,
    EngineType,
    InviteCode,
    InviteUse,
    KeyPriority,
    ModelAccessMode,
    NodeType,
    PendingSignup,
    ProfileUser,
    Server,
    ServerModel,
    ServerStatus,
    ServerUser,
    ShareScope,
    User,
    VirtualProfile,
    VirtualStrategy,
    utcnow,
)
from ..monitor import analytics
from ..names import (
    MIN_USERNAME_LEN,
    SLUG_HINT,
    is_generated_name,
    is_slug,
    public_id,
    suggested_server_name,
)
from ..net import client_ip
from ..notify import UserRegistrationPending, emit
from ..proxy.advertised import advertised_entries, servers_at_door
from ..proxy.discovery import (
    NESTED_REFUSED,
    discover_server,
    nested_router_notice,
    nested_router_verdict,
)
from ..proxy.eligibility import (
    accessible_profiles,
    authorized_servers,
    inactive_owner_ids,
    is_live,
    model_is_available,
    resolve_candidates_full,
    selected_model_ids,
)
from ..proxy.engines import CAP_KEYS
from ..proxy.errors import OpenAIAPIError
from ..proxy.protocols import ANTHROPIC, OPENAI, parse_protocols, stored_protocols
from ..proxy.route_matrix import matrix_view
from ..proxy.ssrf import EngineUrlVerdict, note_insecure_transport, validate_engine_url
from ..security import (
    MIN_PASSWORD_LEN,
    hash_password,
    needs_rehash,
    new_invite_code,
    verify_login_password,
    verify_password,
)
from ..settings_runtime import (
    POSTURE_SETTINGS,
    RUNTIME_SETTINGS,
    SETTING_LABELS,
    SettingPolicyError,
    apply_runtime_settings,
    clear_runtime_setting,
    defaults,
    env_var_name,
    get_runtime_overrides,
    reset_runtime_settings,
)
from ..tunnel.registry import registry
from .account_lifecycle import SELF_DELETE_REFUSAL, delete_account, set_account_active
from .body_guard import MAX_ADMIN_BODY_BYTES, announced_body_too_large, human_body_limit
from .cascade import owner_account_active, tombstone_profile, tombstone_server
from .credential_revocation import invalidate_credentials, latest_revolutions
from .engine_policy import cleared_on_enable, enable_refusal
from .keys import last_used_by_key
from .login_guard import (
    charge_login_address,
    charge_signup_address,
    clear_sign_in_failures,
    record_sign_in_failure,
    record_sign_in_success,
    refund_login_address,
    refund_signup_address,
    sign_in_failure_total,
    sign_in_guard_rows,
    sign_in_penalty,
)
from .name_checks import email_taken, free_server_name, server_name_taken, username_taken
from .server_authority import (
    NODE_PREFERENCE,
    PRICE_RULE,
    ServerChanges,
    describe,
    describe_param_changes,
    edit_history,
    foreign_edit_refusal,
    latest_edits,
    params_applied_summary,
    record_edit,
    snapshot,
    token_mint_refusal,
)
from .sharing import sharing_widen_check
from .snippets import client_base_url, pinned_params, render_snippets, validated_base_override

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
# #228: the environment is built explicitly so the two trim flags can be set. Without them Jinja keeps
# the template source's own indentation and the newline after every block tag and writes both into the
# HTML — measured at 20-38% of every admin page's payload (`/servers` was 185 KB with 70 KB of it
# whitespace), bytes the browser parses for nothing. They only affect whitespace adjacent to a block tag,
# so no visible layout changes: the repo's block tags sit between elements and never inside `<pre>`,
# and text lines keep their own indentation. `tests/test_page_payload.py` is the payload guard.
# Starlette accepts a pre-built `Environment` rather than extra kwargs, hence constructing one here;
# autoescape stays on starlette's own default so escaping behaviour is unchanged.
templates = Jinja2Templates(env=jinja2.Environment(
    loader=jinja2.FileSystemLoader(str(TEMPLATES_DIR)),
    autoescape=jinja2.select_autoescape(),
    trim_blocks=True,
    lstrip_blocks=True,
))
# Exposed to every template so name/username inputs can show the same validation hint.
templates.env.globals["SLUG_HINT"] = SLUG_HINT
# #220: templates must know whether a server's name is a generated one before offering to roll it.
# The same predicate the submit paths use, so the control and the rule cannot disagree about what
# counts as "generated" (a hand-chosen name is never silently replaced).
templates.env.globals["is_generated_name"] = is_generated_name


def _iso_utc(dt: datetime | None) -> str:
    """ISO-8601 with an explicit UTC offset, so the browser can localize it (#40).

    Reads come back tz-aware UTC, but a naive value is treated as UTC defensively. Templates
    render timestamps as ``<time class="ts" datetime="...">``; a script in base.html rewrites
    each to the viewer's local time, falling back to the UTC text when JS is off.
    """
    if dt is None:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat()


templates.env.filters["iso_utc"] = _iso_utc


def _cap_words(flags: dict[str, bool]) -> str:
    """Capability flags in vocabulary order, a reported `false` rendered as `no <flag>` (#64).

    A `false` used to be dropped from the display as if it said nothing interesting. #64 made it
    load-bearing: an explicit false is what excludes a model from a request that needs that flag,
    while an absent key merely ranks it last. An operator reading this cell therefore has to see that
    the engine said **no** — which is a different statement from its saying nothing at all.
    """
    return ", ".join(flag if flags[flag] else f"no {flag}" for flag in CAP_KEYS if flag in flags)


def _cap_list(raw: str | None) -> str:
    """Render a ``ServerModel.capabilities_json`` blob — the engine-reported floor (#85) — as a short
    human list. An empty blob or a parse error renders as an empty string, so the template can fall
    back to an em dash."""
    return _cap_words(parse_flags(raw))


templates.env.filters["cap_list"] = _cap_list


def _cap_overlay_notes(raw: str | None) -> str:
    """Render a ``ServerModel.capability_overlay_json`` blob (#64) beside the engine's floor.

    Both scopes are named, because they mean different things and outrank the floor differently:
    ``declared`` is the operator's word about the model on every door, a ``protocols`` entry is what
    one wire was observed to do. A declared false reads as `no <flag>` for the same reason the
    floor's does — that exclusion is exactly what an operator added on purpose. An empty overlay
    renders as an empty string, so the template falls back to an em dash.
    """
    overlay = parse_overlay(raw)
    parts: list[str] = []
    if overlay.declared:
        parts.append(f"declared: {_cap_words(overlay.declared)}")
    for door in sorted(overlay.protocols):
        parts.append(f"{door}: {_cap_words(overlay.protocols[door])}")
    return " · ".join(parts)


templates.env.filters["cap_overlay_notes"] = _cap_overlay_notes


def _engine_label(raw: str | None) -> str:
    """Human label for a detected engine family (#91).

    The ``openai`` value is only the *floor* discovery falls back to when an endpoint answers
    ``/v1/models`` but no distinctive native probe matches — it means "speaks the OpenAI wire
    format", not "is OpenAI". So the UI renders it as **OpenAI-compatible** rather than over-claiming
    OpenAI. Every genuinely-detected family (strata, lmstudio, ollama, llama.cpp, vllm, omlx) passes
    through unchanged. This is display-only: the stored ``Server.engine_type`` value stays ``openai``
    for the admin API / MCP / routing, which match on that value. #139: the ``llm_router`` verdict
    (the endpoint *is* another router) renders as **LLM Router**; the server card pairs that family
    badge with a nested-router allowed/refused tag.
    """
    if not raw:
        return ""
    if raw == EngineType.llm_router.value:
        return "LLM Router"  # #139: the family badge; the card tag adds allowed/refused
    return "OpenAI-compatible" if raw == EngineType.openai.value else raw


templates.env.filters["engine_label"] = _engine_label


def _protocol_label(raw: str) -> str:
    """Human label for a wire-protocol name (#192) — the server-form checkboxes.

    Display-only: stored values and routing keep the lowercase protocol names. The label
    names the API dialect a client can actually use on this server — the OpenAI-compatible
    ``/v1`` surface or the Anthropic Messages ``/v1/messages`` surface.
    """
    if raw == OPENAI:
        return "OpenAI /v1"
    if raw == ANTHROPIC:
        return "Anthropic Messages"
    return raw


templates.env.filters["protocol_label"] = _protocol_label


def _status_label(raw) -> str:
    """Human label for a ``ServerStatus`` (#115).

    ``degraded`` means the health monitor cannot reach the engine at all — it is excluded from
    routing and auto-recovers once a probe succeeds. To an operator, **unreachable** states that
    plainly, where "degraded" reads like a reachable-but-sick server that might still serve.
    Display-only like ``engine_label``: stored values, badge CSS classes, filter chips, and the
    admin API keep the internal ``degraded``, so diagnostics stay precise (the badge title
    repeats the technical term). ``online``/``offline`` pass through. This axis is separate from
    ``enabled`` — an unreachable server may still be deliberately enabled and simply fail over.
    """
    if raw is None:
        return ""
    value = raw.value if isinstance(raw, ServerStatus) else str(raw)
    return "unreachable" if value == ServerStatus.degraded.value else value


templates.env.filters["status_label"] = _status_label


def _nsep(v) -> str:
    """Thousands-separated number (#112).

    Token totals and latency sums on the analytics/dashboard/requests tables run past four
    digits and become unreadable in dense aligned columns. Ints get separators on every group;
    floats keep up to ten fixed decimals (long enough to preserve the analytics-rounded values,
    short enough to hide binary representation noise) with trailing zeros trimmed; ``None``
    renders an em dash, so templates can write ``{{ x | nsep }}`` instead of repeating the
    ``if x is not none else '—'`` dance. Percentages keep their own formatting.
    """
    if v is None:
        return "—"
    if isinstance(v, int):  # bool is an int subclass and formats fine as 0/1
        return f"{v:,}"
    s = f"{float(v):,.10f}"
    return s.rstrip("0").rstrip(".")


templates.env.filters["nsep"] = _nsep


def _nfield(v) -> str:
    """A number as an `<input type="number">` value (#203).

    `nsep` is the display filter, but its thousands separators are not valid in a number input.
    This is the same number without them: ``None`` renders "" (blank means "unset"), floats keep
    their significant digits with trailing zeros trimmed, so a stored 0.0025 stays 0.0025 and a
    binary artifact like 0.10000000000000001 never leaks into the field.
    """
    if v is None:
        return ""
    return f"{float(v):.10f}".replace(",", "").rstrip("0").rstrip(".")


templates.env.filters["nfield"] = _nfield


def _money(v) -> str:
    """A price per million tokens rendered as money (#217).

    ``nsep`` separates thousands, which is what a token-count column needs. A price column needs a
    currency marker and a decimal depth that suits the values operators actually store here: a cached
    input price of $0.0025 is a real price, not a rounding artifact, and printing it as ``0.0025`` in
    a column of ``2``s is what made the costs page read as raw floats. At or above a dollar the value
    prints as cents with thousands separators; below a dollar it keeps up to four decimals, trimmed of
    trailing zeros but never fewer than two, so 0.1 shows as ``$0.10`` and 0.0025 as ``$0.0025``.
    ``None`` is the unset state and prints an em dash — an unpriced model must not read as free.

    Display only: the edit field carries the stored value verbatim, so no rounding here can change a
    price, and a sub-cent price stays exact through a save.
    """
    if v is None:
        return "—"
    value = float(v)
    if value >= 1:
        return f"${value:,.2f}"
    whole, _, frac = f"${value:,.4f}".rstrip("0").partition(".")
    return f"{whole}.{frac.ljust(2, '0')}"


templates.env.filters["money"] = _money

# #237: the username and password minimums each live in one constant (`names.MIN_USERNAME_LEN`,
# `security.MIN_PASSWORD_LEN`) and reach the templates as globals, so the `minlength` attributes and
# the "At least N characters" hints on the signup, Users and profile pages state the server's own
# rule instead of text kept in sync by hand.
templates.env.globals["MIN_USERNAME_LEN"] = MIN_USERNAME_LEN
templates.env.globals["MIN_PASSWORD_LEN"] = MIN_PASSWORD_LEN

router = APIRouter()


def render(request: Request, name: str, *, user: User | None = None,
           status_code: int = 200, **extra):
    token = get_csrf_token(request)
    flash = peek_flash(request)
    settings = get_settings()
    # Branding (#45) is injected into every page so base.html can show the instance name
    # before the project name and the landing page can link the repo, without each handler
    # having to pass it.
    context = {
        "csrf_token": token,
        "user": user,
        "flash": flash,
        "server_name": settings.server_name,
        "repo_url": REPO_URL,  # fixed constant, not a per-instance setting (#73)
        **extra,
    }
    response = templates.TemplateResponse(request, name, context, status_code=status_code)
    set_csrf_cookie(response, token)
    if flash:
        clear_flash(response)
    return response


async def _redirect(request: Request, url: str, *, category: str | None = None,
                    message: str | None = None) -> RedirectResponse:
    response = RedirectResponse(url, status_code=303)
    if category and message:
        set_flash(response, category, message)
    # keep a CSRF cookie available for the next form render
    set_csrf_cookie(response, get_csrf_token(request))
    return response


async def _refuse_suspended_write(request: Request, user: User, back: str):
    """Answer a create/mint form post from a suspended account with the refusal, not the write (#292).

    #292 moved enforcement out of authentication, so this is the page's half of the gate that
    `auth/deps.require_active_account` is the REST half of: the same sentence, because a browser and
    an API call describing one flag in different words is how an account ends up believing two
    different stories about why nothing worked. Editing, hiding, disabling, revoking and deleting are
    *not* gated, so this sits only on the routes that make a new thing.
    """
    refusal = write_refusal(user)
    if refusal is None:
        return None
    return await _redirect(request, back, category="error", message=refusal)


# --------------------------------------------------------------------------- login
@router.get("/login")
async def login_form(request: Request, user: User | None = Depends(get_current_user)):
    if user is not None:
        return RedirectResponse("/", status_code=303)
    return render(request, "login.html", error=None,
                  allow_public_signup=get_settings().allow_public_signup)


@router.post("/login")
async def login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    csrf_token: str = Form(...),
    db: AsyncSession = Depends(session_scope),
):
    """Credential check, wrapped in the failed-sign-in guard (#244).

    Two controls, both read per attempt so a Settings-page edit takes effect immediately:

    1. a **per-address bucket** (`login_ip_limit_per_min`) is charged *first*, because the work an
       attempt costs — a database read plus an argon2 verify — is what the cap bounds. A correct
       password refunds the token, so an office behind one NAT or one proxy exit never spends the
       bucket; only failures cost. Excess answers `429` + `Retry-After`.
    2. a **per-username delay** (`login_fail_threshold` / `_window_s` / `_backoff_max_s`) is waited
       *before* the lookup, so the penalty costs an attacker wall-clock time rather than only
       delaying the answer. It grows and ages out; it never locks an account, and a correct
       sign-in clears it.

    The response stays the generic one on a mismatch: neither the delay nor the wording says
    whether the username exists, so the guard adds no enumeration signal. The credential check is
    constant-cost on the same route (#261) — a name with no row is verified against a decoy hash,
    so the response time does not answer "does this username exist" either. Sign-up has its own
    per-address cap now (#290), reusing this module's bucket; what stays open there is answering
    identically for a username that already exists, which #290 records rather than assumes.
    """
    validate_csrf(request, csrf_token)
    username = username.strip()
    settings = get_settings()
    # Same trust-configurable address resolution as /v1's allow list and rate caps (#212).
    ip = client_ip(request, trust_forwarded_for=settings.trust_forwarded_for)

    retry_after = charge_login_address(ip)
    if retry_after is not None:
        response = render(
            request, "login.html",
            error=f"Too many sign-in attempts from this address. Try again in {retry_after} seconds.",
            status_code=429, username=username,
            allow_public_signup=settings.allow_public_signup)
        response.headers["retry-after"] = str(retry_after)
        return response

    delay = sign_in_penalty(username).delay_s
    if delay > 0:
        await asyncio.sleep(delay)

    user = (await db.exec(select(User).where(User.username == username))).first()
    # The verify always runs (#261): a name with no row is checked against a decoy hash, so the
    # answer's timing does not say whether the username exists. The result alone is never a reason
    # to sign in — `user is None` and a tombstoned row refuse whatever the verify returned, and
    # running the real verify on either keeps those paths the same cost too.
    #
    # #292: a *suspended* account signs in. An admin flipping one flag must not take somebody away
    # from their own machines — they need to see why their fleet stopped, revoke the tunnel token
    # still held by an agent, delete their keys, and reach self-deletion (#294 needs this route to
    # be reachable at all). What a suspension stops is producing work, and that is enforced at the
    # gates (`auth/account_state.py`), not here. A deleted row still refuses: `deactivate_user`
    # anonymized it and made its credentials inert.
    password_ok = verify_login_password(user.password_hash if user is not None else None, password)
    if user is None or user.deleted_at is not None or not password_ok:
        # Guessed names that are not accounts are recorded too: it is the same attack, and the
        # Users page showing them is how an operator sees a run that targets nothing real.
        record_sign_in_failure(username)
        return render(request, "login.html", error="Invalid username or password.",
                      status_code=401, username=username,
                      allow_public_signup=settings.allow_public_signup)
    refund_login_address(ip)
    record_sign_in_success(username)
    if needs_rehash(user.password_hash):
        user.password_hash = hash_password(password)
        db.add(user)
        await db.commit()
    response = RedirectResponse("/", status_code=303)
    set_session_cookie(response, user.id, await current_epoch(db))
    set_csrf_cookie(response, get_csrf_token(request))
    return response


@router.post("/logout")
async def logout_submit(request: Request, csrf_token: str = Form(...)):
    validate_csrf(request, csrf_token)
    response = await _redirect(request, "/login", category="info", message="Signed out.")
    clear_session_cookie(response)
    return response


# --------------------------------------------------------------------------- signup (gated)
@router.get("/signup")
async def signup_form(request: Request, user: User | None = Depends(get_current_user)):
    if user is not None:
        return RedirectResponse("/", status_code=303)
    return render(request, "signup.html", errors=[], field_errors={}, username="", email="",
                  code="",
                  # #294: the erasure sentence, from the same constant the Profile page renders, so an
                  # account learns what deleting itself means before it has anything to delete.
                  erase_consequence=SELF_DELETE_CONSEQUENCE,
                  allow_public_signup=get_settings().allow_public_signup,
                  signup_auto_approve=get_settings().signup_auto_approve)


@router.post("/signup")
async def signup_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    email: str = Form(default=""),
    code: str = Form(default=""),
    csrf_token: str = Form(...),
    db: AsyncSession = Depends(session_scope),
):
    """Sign-up, bounded per source address (#290).

    Sign-up is the router's remaining unauthenticated write path: it needs no credential and, with
    `allow_public_signup` on, creates account rows immediately — or approval requests when it is off.
    So the cap is on the address, not the username: no identity exists yet to count against.

    The address's token is taken *before* the form is validated, because the work a submission costs
    is what the cap bounds: a mail-server lookup, two uniqueness queries, an argon2 hash, and the row
    it can create. A submission that succeeds gives the token back, so several genuine applicants
    behind one office exit are never punished — only refusals cost. Over the cap the form re-renders
    `429` with `Retry-After`, which is a wait and not a lockout (#244's rule: the guard must never
    make the surface unusable for a real applicant).

    What this does **not** do is answer identically for a username that already exists. Making the
    form indistinguishable is a separate change with a UX cost — an applicant who typos their own name
    would get a vaguer error — so it stays an open question on #290 rather than being assumed here.
    """
    validate_csrf(request, csrf_token)
    username = username.strip()
    email_raw = (email or "").strip()
    code = code.strip()
    settings = get_settings()
    allow_public = settings.allow_public_signup
    auto_approve = settings.signup_auto_approve

    # Same trust-configurable address resolution as the login guard and /v1's caps (#212): a forged
    # `X-Forwarded-For` buys no fresh bucket unless the operator has chosen to trust it.
    ip = client_ip(request, trust_forwarded_for=settings.trust_forwarded_for)
    retry_after = charge_signup_address(ip)
    if retry_after is not None:
        # Only the username is redisplayed: the answer is about the address, not about what was
        # typed, and echoing back an invite code nobody is allowed to keep guessing is noise.
        response = render(
            request, "signup.html",
            errors=[f"Too many sign-up attempts from this address. Try again in {retry_after} seconds."],
            field_errors={}, username=username, email="", code="",
            erase_consequence=SELF_DELETE_CONSEQUENCE,
            allow_public_signup=allow_public, signup_auto_approve=auto_approve,
            status_code=429)
        response.headers["retry-after"] = str(retry_after)
        return response


    # Per-field messages drive inline hints on the form; general messages go in the top flash.
    field_errors: dict[str, str] = {}
    general: list[str] = []

    # One rule for every account-creating path (#246), and the wording is unchanged (#237) so the
    # inline hints users already read stay word-for-word the same.
    field_errors.update(validate_username_password(username, password))

    # Email: normalize (syntax), then — when enabled — verify the domain can actually
    # receive mail (MX). A DNS outage is indeterminate and accepted (fail open), so a
    # resolver problem never blocks a genuine signup.
    normalized = email_validation.normalize_email(email_raw)
    email = normalized or email_raw  # normalized for storage/uniqueness; raw for redisplay
    if normalized is None:
        field_errors["email"] = email_validation.EMAIL_HINT
    elif settings.email_check_deliverability:
        verdict = await email_validation.check_email_deliverability(email)
        if verdict == email_validation.UNDELIVERABLE:
            field_errors["email"] = email_validation.UNDELIVERABLE_HINT

    if "username" not in field_errors and await username_taken(db, username):
        field_errors["username"] = "That username is already taken."
    if "email" not in field_errors and await email_taken(db, email):
        field_errors["email"] = "That email address is already registered."

    # No code: an open signup request an admin approves on the Users page — unless public
    # signup has been closed, in which case a valid invite code is required.
    invite: InviteCode | None = None
    if not code:
        if not allow_public:
            general.append("Signup is invite-only right now — enter a valid invite code.")
        elif not auto_approve:
            pending = (
                await db.exec(select(PendingSignup).where(PendingSignup.username == username))
            ).first()
            if pending is not None:
                general.append("A signup request for that username is already pending approval.")
    else:
        # A valid invite code pre-approves the account: created immediately, valid for one sign-up.
        invite = await db.get(InviteCode, code)
        if invite is None:
            general.append("Invalid invite code.")
        elif invite.expires_at < utcnow():
            general.append("That invite code has expired.")
        elif invite.use_count >= invite.max_uses:
            general.append("That invite code has already been used.")

    errors = list(field_errors.values()) + general
    if errors:
        return render(request, "signup.html", errors=general, field_errors=field_errors,
                      username=username, email=email, code=code,
                      erase_consequence=SELF_DELETE_CONSEQUENCE,
                      allow_public_signup=allow_public, signup_auto_approve=auto_approve,
                      status_code=422)

    if not code and not auto_approve:
        db.add(PendingSignup(username=username, email=email, password_hash=hash_password(password)))
        await db.commit()
        # The request did what the form asked for, so the address gets its token back (#290): a
        # parked request is a real applicant, and the next one must not be squeezed for it.
        refund_signup_address(ip)
        # Notification bus (#110): a signup parked for admin approval is a bus event.
        emit(UserRegistrationPending(username=username))
        return await _redirect(
            request, "/login", category="success",
            message="Signup request submitted — an admin must approve it before you can sign in.",
        )

    # Active account created immediately: via a valid invite code, or public signup with
    # auto-approval enabled (#39).
    user = User(username=username, email=email, password_hash=hash_password(password), is_admin=False)
    db.add(user)
    await db.commit()
    await db.refresh(user)

    if invite is not None:
        invite.use_count += 1
        invite.used_by = user.id
        db.add(invite)
        db.add(InviteUse(code=invite.code, user_id=user.id))
        await db.commit()

    refund_signup_address(ip)  # the account exists, so the submission was not spam (#290)
    response = RedirectResponse("/", status_code=303)
    set_session_cookie(response, user.id, await current_epoch(db))
    set_csrf_cookie(response, get_csrf_token(request))
    set_flash(response, "success", f"Welcome, {username}!")
    return response


# --------------------------------------------------------------------------- profile
@router.get("/profile")
async def profile(request: Request, user: User | None = Depends(get_current_user),
                  db: AsyncSession = Depends(session_scope)):
    if user is None:
        return RedirectResponse("/login", status_code=303)
    # #288: an administrator can stop this account's tokens and keys without touching its password,
    # so the account has to be able to read that it happened — the notification is not a surface a
    # user who switched channels off can come back to, and the sign-out means they land here first.
    revoked = await latest_revolutions(db, [user.id] if user.id is not None else [])
    # #294: the erasure control is on this page, so so is the constraint that can stop it. A sole
    # administrator is told that here rather than after submitting, and everyone else sees the
    # consequence written out before the button that fires it.
    return render(request, "profile.html", user=user, errors=[],
                  revoked=revoked.get(user.id),
                  can_erase=await _has_other_admin(db, user),
                  erase_consequence=SELF_DELETE_CONSEQUENCE,
                  erase_refusal=LAST_ADMIN_SELF_REFUSAL)


@router.post("/profile/password")
async def profile_password(
    request: Request,
    current_password: str = Form(...),
    new_password: str = Form(...),
    confirm_password: str = Form(default=""),
    # A checkbox: the browser sends the field only when ticked, so presence is the tick (#288).
    # Unticked is the default, and that is the point — routine password hygiene must not stop
    # inference clients that were handed a key months ago.
    require_reauthentication: str | None = Form(default=None),
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    if user is None:
        return RedirectResponse("/login", status_code=303)
    validate_csrf(request, csrf_token)

    errors: list[str] = []
    if not verify_password(user.password_hash, current_password):
        errors.append("Current password is incorrect.")
    if len(new_password) < MIN_PASSWORD_LEN:
        errors.append(f"New password must be at least {MIN_PASSWORD_LEN} characters.")
    elif new_password != confirm_password:
        errors.append("New passwords do not match.")
    if errors:
        return render(request, "profile.html", user=user, errors=errors, status_code=422,
                      revoked=(await latest_revolutions(db, [user.id] if user.id is not None else [])).get(user.id),
                      can_erase=await _has_other_admin(db, user),
                      erase_consequence=SELF_DELETE_CONSEQUENCE,
                      erase_refusal=LAST_ADMIN_SELF_REFUSAL)

    user.password_hash = hash_password(new_password)
    # #276: the change is also the revocation. Every browser that signed in before this moment is
    # refused from its next request, which is why rotating a password is the recovery step for an
    # account someone else has reached. The caller's own cookie is stamped with it — signing in
    # again with the new password is the flow this page exists to end, not a regression.
    user.sessions_invalidated_at = utcnow()
    db.add(user)
    await db.commit()
    message = "Password updated. Sign in again to continue."
    if require_reauthentication is not None:
        # #288: the opt-in half. `actor=user` records nothing — an account retiring its own
        # credentials has nobody to announce it to — and the counts come back as the flash, because
        # "I ticked it" is not the same information as "here is what stopped".
        tokens, keys = await invalidate_credentials(db, user, actor=user)
        message += _reauthentication_note(tokens, keys)
    response = await _redirect(request, "/profile", category="success", message=message)
    clear_session_cookie(response)  # the cookie this request just made dead; stop sending it
    return response


def _reauthentication_note(tokens: int, keys: int) -> str:
    """What #288's tick actually stopped, spelled out — including when it stopped nothing.

    A tick that reports nothing reads like a failed change, and a tick that reports a number the
    operator cannot act on reads like a threat. The cache caveat is here for the same reason: a
    client key resolves through a 60-second cache, so a client that still works for a minute after
    the change is the documented window, not evidence that the revocation did not take.
    """
    if tokens == 0 and keys == 0:
        return (" No admin API token or client key was issued before this change, so nothing else "
                "stopped.")
    parts = []
    if tokens:
        parts.append(f"{tokens} admin API token{'s' if tokens != 1 else ''}")
    if keys:
        parts.append(f"{keys} client key{'s' if keys != 1 else ''}")
    return (f" Invalidated {' and '.join(parts)}. Scripts and inference clients stop with 401 until "
            "you mint new credentials; a key already cached can keep working for up to 60 seconds.")


# #294: what an account is told before it erases itself, and what the panel's copy repeats. One
# constant so the page, the confirmation and the flash after the act cannot tell three different
# stories about an irreversible thing. The drain sentence is the tombstone's real behaviour, not
# #124's disable semantics: tombstoning is a disappearance event, so a tunnel server's running and
# queued work ends with the socket (#168 gap 1), while a direct server's in-flight request is not
# cancelled by anything here and completes. Saying "everything drains" would promise a graceful
# finish the tunnel path does not have.
SELF_DELETE_CONSEQUENCE = (
    "Your keys are revoked, your servers and virtual profiles are tombstoned, and request history is "
    "kept. A request already running on a direct server finishes; work still running or queued on a "
    "tunnel server ends when its agent disconnects (#124). This cannot be undone, and an "
    "administrator cannot restore the account."
)

LAST_ADMIN_SELF_REFUSAL = (
    "This is the only active admin account, so it cannot be deleted — the router would be left with "
    "nobody who can administer it. Make another account an administrator first (#294)."
)


@router.post("/profile/delete")
async def profile_delete(
    request: Request,
    password: str = Form(default=""),
    # A checkbox: the browser sends the field only when ticked, so presence is the tick (#288's
    # shape). Unticked answers a refusal rather than running the cascade: the consequence is stated on
    # the page, and an act this final has to have been read.
    confirm: str | None = Form(default=None),
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """Erase this account from its own Profile page (#294), active or suspended.

    The page is the only place a suspended account can reach that can do this: #292 keeps the sign-in
    door open precisely so an account can reduce its own exposure, and the privacy right #294 exists
    for — deleting your own records — is the largest reduction there is. The cascade is #168's,
    unchanged and shared with the admin paths through `delete_account`, so an account erasing itself
    and an administrator deleting it cannot drift into two different meanings of "deleted".

    The password is re-checked before anything runs, and a wrong or missing one writes nothing. The
    cookie alone is not proof: it is the account's *access*, and this act has no undo. On success the
    caller's own session is cleared on the response — the cascade makes the account inert, but a
    response that left a live cookie in the browser would keep sending a credential that now fails on
    every request, which is #288's reason for clearing it after a password change and the same fact
    here — and the flash lands on the sign-in page, where the erased username is not printed.
    """
    if user is None:
        return RedirectResponse("/login", status_code=303)
    validate_csrf(request, csrf_token)
    if user.deleted_at is not None:
        return await _redirect(
            request, "/login", category="error", message="This account has already been deleted."
        )
    if confirm is None:
        return await _redirect(
            request, "/profile", category="error",
            message="Tick the confirmation: deleting an account cannot be undone (#294).",
        )
    if not verify_password(user.password_hash, password):
        return await _redirect(request, "/profile", category="error", message=SELF_DELETE_REFUSAL)
    if await _has_other_admin(db, user):
        facts = await delete_account(db, user, user)
        response = await _redirect(request, "/login", category="success", message=facts.message())
        clear_session_cookie(response)  # the account this cookie belongs to no longer exists
        return response
    return await _redirect(request, "/profile", category="error", message=LAST_ADMIN_SELF_REFUSAL)


# --------------------------------------------------------------------------- dashboard
# Last-hour graph geometry (#120). static/dashboard.js redraws the identical geometry from
# the live poll, so the two renderers must keep these constants in sync.
_GRAPH_W = 600
_GRAPH_H = 170
_GRAPH_BASE = 152.0  # bars grow upward from this baseline
_GRAPH_PLOT_H = 128.0
_GRAPH_LAT_H = 124.0  # latency line uses its own scale, just below the label row


def _hour_graph_svg(series: list[dict]) -> str:
    """Inline SVG of the last hour (#120): bars = requests per minute (red fraction stacked
    at the baseline = faults, amber fraction above it = route gaps, #234), dashed line = mean
    latency on its own scale. Rendered server-side so the graph exists without JavaScript; the
    polling script replaces it with the fresh series from the analytics dashboard endpoint.
    """
    n = len(series)
    if not n:
        return ""
    peak_count = max((b["count"] for b in series), default=0)
    max_lat = max((b["avg_latency_ms"] for b in series if b["avg_latency_ms"] is not None), default=0.0)
    scale = peak_count or 1  # avoid /0 when the hour is idle
    slot = _GRAPH_W / n
    bw = slot * 0.7
    parts = [f'<text class="graph-peak" x="2" y="14">peak {peak_count} req/min</text>']
    if max_lat:
        parts.append(
            f'<text class="graph-peak graph-peak-latency" x="{_GRAPH_W // 2}" y="14" '
            f'text-anchor="middle">latency ≤ {max_lat:.0f} ms</text>'
        )
    parts.append(f'<text class="graph-axis" x="{_GRAPH_W - 2}" y="14" text-anchor="end">last {n} min → now</text>')
    for i, b in enumerate(series):
        x = i * slot + (slot - bw) / 2
        eh = 0.0  # the fault slice's height: the gap slice stacks above it, so it needs a value
        if b["count"]:
            h = b["count"] / scale * _GRAPH_PLOT_H
            parts.append(
                f'<rect class="graph-count" x="{x:.1f}" y="{_GRAPH_BASE - h:.1f}" '
                f'width="{bw:.1f}" height="{h:.1f}" rx="1"/>'
            )
        if b["errors"]:
            eh = b["errors"] / scale * _GRAPH_PLOT_H
            parts.append(
                f'<rect class="graph-error" x="{x:.1f}" y="{_GRAPH_BASE - eh:.1f}" '
                f'width="{bw:.1f}" height="{eh:.1f}" rx="1"/>'
            )
        # #234: an engine's "no such route" answer is not a fault, so it no longer rides inside the
        # red slice. It gets its own slice stacked above the failures: a minute in which the fleet
        # was asked for a route nobody has stays visible instead of disappearing from the graph, and
        # it no longer reads as engine trouble.
        gaps = b.get("unsupported", 0)
        if gaps:
            gh = gaps / scale * _GRAPH_PLOT_H
            parts.append(
                f'<rect class="graph-gap" x="{x:.1f}" y="{_GRAPH_BASE - eh - gh:.1f}" '
                f'width="{bw:.1f}" height="{gh:.1f}" rx="1"/>'
            )
    lat_pts = [
        (i * slot + slot / 2, _GRAPH_BASE - b["avg_latency_ms"] / max_lat * _GRAPH_LAT_H)
        for i, b in enumerate(series)
        if b["avg_latency_ms"] is not None
    ] if max_lat else []
    if len(lat_pts) > 1:
        pts = " ".join(f"{x:.1f},{y:.1f}" for x, y in lat_pts)
        parts.append(f'<polyline class="graph-latency" fill="none" points="{pts}"/>')
    elif lat_pts:
        x, y = lat_pts[0]
        parts.append(f'<circle class="graph-latency-dot" cx="{x:.1f}" cy="{y:.1f}" r="2.5"/>')
    aria = f"Requests per minute, faults, route gaps, and mean latency over the last {n} minutes"
    return (
        f'<svg viewBox="0 0 {_GRAPH_W} {_GRAPH_H}" role="img" aria-label="{aria}">'
        + "".join(parts)
        + "</svg>"
    )


# Look-back the pages quote for *average* tokens/sec (#202). Fixed rather than user-selected so a
# column header can name the window it shows, and so the dashboard / servers / models pages all
# describe the same window. The Analytics page uses its own selectable window instead.
_SPEED_WINDOW_HOURS = 24
# The minimum served requests that make a rate worth showing (#202). One value for every page:
# the same em dash means the same thing wherever it appears. `speed_report`'s REST default
# matches, so a page and the endpoint agree on what "cold" means.
_SPEED_MIN_SAMPLES = 3
# The second gate, on the *content* of a sample (#216): a reply under
# `analytics.SPEED_MIN_TEXT_TOKENS` completion tokens is excluded from the decode and output rates
# entirely, because such a sample measures scheduling rather than generation. The pages quote the
# value so a reader can tell "too little traffic" from "traffic that never generated text".


async def _speed_report(db: AsyncSession, user: User) -> dict:
    """The pages' one windowed speed aggregation: `speed_report` over `_SPEED_WINDOW_HOURS`.

    `speed_report` (#86) is the single source of these averages — until #202 it was only reachable
    through REST. The ``min_samples`` gate is the shared `_SPEED_MIN_SAMPLES`: a group with too few
    served requests reports ``None`` rather than a one-sample number, so a page shows an em dash
    instead of ranking a cold model as fast. ``min_text_tokens`` is `analytics.SPEED_MIN_TEXT_TOKENS`
    (#216): a sample only counts towards a decode or output rate when the reply actually generated
    that many tokens. ``limit=None`` because a page needs every group, not the speed board's top-N
    (the same reason the model catalog passes None).
    """
    return await analytics.speed_report(
        db,
        since=utcnow() - timedelta(hours=_SPEED_WINDOW_HOURS),
        user_id=None if user.is_admin else user.id,
        min_samples=_SPEED_MIN_SAMPLES,
        limit=None,
        min_text_tokens=analytics.SPEED_MIN_TEXT_TOKENS,
    )


async def _speed_maps(
    db: AsyncSession, user: User
) -> tuple[dict, dict, dict]:
    """Average tokens/sec per (server, model) and per bare model, as lookup maps keyed for a row.

    Also returns the report body, so a page can build its own grouping without aggregating twice and
    can read the gates the numbers were computed with. Per-*server* speeds are not looked up here:
    #204 folds them into `analytics.server_rollup`, the one per-server stat set.
    """
    report = await _speed_report(db, user)
    by_server_model = {(r["server_id"], r["model"]): r for r in report["server_models"]}
    by_model = {r["model"]: r for r in report["models"]}
    return by_server_model, by_model, report


async def _model_speed_rows(db: AsyncSession, user: User) -> list[dict]:
    """Average tokens/sec for every advertised model, for the Dashboard (#216).

    The Dashboard's per-server table answers "how is this machine doing"; the question right below
    it — "what is this model doing" — previously needed a second page. Rows come from the advertised
    catalog rather than from `speed_report` alone, so a model that has served nothing in the window
    still appears as an explicit cold row: a missing row would read as "nothing to report" instead
    of "nothing measured yet", which is the confusion the ticket is about. The availability rules
    match the Models page (#99) and a tombstoned model is excluded (#88), so the Dashboard never
    offers a model the router would refuse. The figures are the report's per-(server, model) groups
    — the same averages the Servers and Models pages quote — ranked by traffic, then by id.
    """
    report = await _speed_report(db, user)
    principal = KeyPrincipal(
        key_id=0, user_id=user.id, priority=KeyPriority.medium,
        privacy_mode=False, is_admin=user.is_admin,
    )
    servers = await authorized_servers(db, principal)
    by_id = {s.id: s for s in servers}
    if not by_id:
        return []
    names = {s.id: s.name for s in servers}
    speed = {(r["server_id"], r["model"]): r for r in report["server_models"]}
    rows: list[dict] = []
    for sm in (
        await db.exec(select(ServerModel).where(ServerModel.server_id.in_(list(by_id))))
    ).all():
        server = by_id.get(sm.server_id)
        if server is None or sm.deleted_at is not None or not model_is_available(server, sm.model_id):
            continue
        sp = speed.get((sm.server_id, sm.model_id))
        rows.append({
            "public_id": public_id(names[sm.server_id], sm.model_id),
            "model_id": sm.model_id,
            "server": names[sm.server_id],
            "status": sm.status.value,
            # A model with no logged request has no groups at all: zero samples, no rates. The
            # template renders that as the cold state rather than as a zero speed.
            "samples": sp["samples"] if sp else 0,
            "decode_samples": sp["decode_samples"] if sp else 0,
            "output_samples": sp["output_samples"] if sp else 0,
            "prefill_tps": sp["prefill_tps"] if sp else None,
            "decode_tps": sp["decode_tps"] if sp else None,
            "output_tps": sp["output_tps"] if sp else None,
        })
    rows.sort(key=lambda r: (-r["samples"], r["public_id"]))
    return rows


@router.get("/")
async def dashboard(
    request: Request,
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    if user is None:
        # Public landing page (#45): anonymous visitors get the sales pitch + login / sign-up
        # entry points instead of being bounced straight to the login form.
        return render(request, "landing.html", user=None)
    since = utcnow() - timedelta(hours=24)
    scope = None if user.is_admin else user.id  # admins see everything (§10.1)
    # #204: one per-server stat set (live queue state + EWMA + the 24 h aggregates) from
    # `analytics.server_rollup`, rendered by the shared component. The window matches the tiles
    # above so a column and a tile reading the same thing cannot report different numbers.
    servers = await analytics.server_rollup(
        db, since=since, user_id=user.id, is_admin=user.is_admin, min_samples=_SPEED_MIN_SAMPLES
    )
    recent = await analytics.recent_activity(db, user_id=scope, limit=15)
    stats = await analytics.summary(db, since=since, user_id=scope)
    # #120: live tiles + last-hour graph. Totals are summed over the servers this viewer can
    # see (same scope as the server table), mirroring what GET /admin/api/v1/analytics/dashboard
    # returns to the polling script. A server shared with the viewer carries no live figures
    # (#206), so it contributes nothing: for a non-admin the tiles mean "on your servers".
    live_series = await analytics.minute_series(db, minutes=60, user_id=scope)
    # #270: live realtime sockets, per key. They are not scheduler state — an idle session holds no
    # slot and queues nothing — so they render beside the two live tiles rather than inside them.
    live_realtime = await analytics.realtime_session_rows(db, user_id=user.id, is_admin=user.is_admin)
    # id → name for every server (including tombstoned ones) so recent activity can label
    # a server by name even after it is deleted; friendly names are not unique, so the id
    # is always shown alongside.
    server_names = dict((await db.exec(select(Server.id, Server.name))).all())
    # #216: per-model averages on the Dashboard itself. Until now the page's only speed table was
    # per-server, so "what is this model doing" meant loading the Models page.
    model_speeds = await _model_speed_rows(db, user)
    return render(
        request, "dashboard.html", user=user,
        servers=servers, recent=recent, stats=stats, server_names=server_names,
        model_speeds=model_speeds,
        speed_hours=_SPEED_WINDOW_HOURS, speed_min_samples=_SPEED_MIN_SAMPLES,
        speed_min_text_tokens=analytics.SPEED_MIN_TEXT_TOKENS,
        live_active=sum(s["active"] for s in servers if s["active"] is not None),
        live_queued=sum(s["queued"] for s in servers if s["queued"] is not None),
        live_realtime=sum(r["sessions"] for r in live_realtime),
        live_realtime_keys=live_realtime,
        graph_svg=_hour_graph_svg(live_series),
    )


# --------------------------------------------------------------------------- analytics
@router.get("/analytics")
async def analytics_page(
    request: Request,
    window: int = 24,
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    if user is None:
        return RedirectResponse("/login", status_code=303)
    window = max(1, min(window, 24 * 30))  # clamp the window to 1 hour .. 30 days
    since = utcnow() - timedelta(hours=window)
    scope = None if user.is_admin else user.id
    stats = await analytics.summary(db, since=since, user_id=scope)
    series = await analytics.usage_over_time(db, since=since, user_id=scope)
    by_model = await analytics.usage_by_model(db, since=since, user_id=scope)
    by_user = await analytics.usage_by_user(db, since=since, user_id=scope)
    by_key = await analytics.usage_by_key(db, since=since, user_id=scope)
    routing = await analytics.routing_report(db, since=since, user_id=scope)
    routing_models = await analytics.routing_by_model(db, since=since, user_id=scope)
    # #204: the same per-server stat set the dashboard and the Servers page render — the page's
    # own selectable window is what it measures, and the component puts that window in every label.
    # `usage_by_server` and `routing_by_server` stay on the REST surface for agents, but the page
    # no longer splits one server across two tables with different vocabularies.
    server_rows = await analytics.server_rollup(
        db, since=since, user_id=user.id, is_admin=user.is_admin, min_samples=_SPEED_MIN_SAMPLES
    )
    # #125: failure breakdown by error class over the same window as every other table here.
    error_classes = await analytics.errors_by_class(db, since=since, user_id=scope)
    # #133: out-of-queue refusals per model/profile — the refusal rate the error timeline
    # motivates but cannot attribute by itself.
    refusals = await analytics.refusals_by_model(db, since=since, user_id=scope)
    return render(
        request, "analytics.html", user=user, window=window,
        stats=stats, series=series, by_model=by_model, by_user=by_user, by_key=by_key,
        routing=routing, routing_models=routing_models,
        server_rows=server_rows, speed_min_samples=_SPEED_MIN_SAMPLES,
        speed_min_text_tokens=analytics.SPEED_MIN_TEXT_TOKENS,
        error_classes=error_classes, refusals=refusals,
    )


# --------------------------------------------------------------------------- request log (§11)
@router.get("/requests")
async def requests_page(
    request: Request,
    window: int = 24,
    errors_only: bool = False,
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    if user is None:
        return RedirectResponse("/login", status_code=303)
    window = max(1, min(window, 24 * 30))
    since = utcnow() - timedelta(hours=window)
    scope = None if user.is_admin else user.id
    requests = await analytics.recent_requests(
        db, since=since, user_id=scope, limit=100, errors_only=errors_only
    )
    return render(
        request, "requests.html", user=user, window=window, requests=requests,
        errors_only=errors_only,
    )


# --------------------------------------------------------------------------- servers (§10.1, §10.3)
def _apply_deleted(stmt, column, deleted: str):
    """Filter a listing to active-only, deleted-only, or all (default) rows."""
    if deleted == "active":
        return stmt.where(column.is_(None))
    if deleted == "deleted":
        return stmt.where(column.is_not(None))
    return stmt


def _norm_deleted(value: str) -> str:
    """Clamp a query-string filter to one of all/active/deleted."""
    return value if value in ("all", "active", "deleted") else "all"


def _norm_status(value: str) -> str:
    """Clamp the live-server filter to one of all/online/offline (#95).

    Tombstones no longer belong to this filter: the servers page always lists
    them in its own collapsed section, so the row filter went away with the
    obsolete "Deleted" chip. "Offline" groups degraded servers too.
    """
    return value if value in ("all", "online", "offline") else "all"


def _norm_enabled(value: str) -> str:
    """Clamp the enabled/disabled filter to one of all/enabled/disabled (#114).

    Orthogonal to the status chip: `enabled` is an operator setting (the server's
    routing-eligibility gate), `status` is observed health — one filter bar that
    conflated them could not express "show me the servers I turned off".
    """
    return value if value in ("all", "enabled", "disabled") else "all"


async def _list_servers(user: User, db: AsyncSession) -> list[Server]:
    """All accessible servers, live and tombstoned; the template splits them (#95)."""
    stmt = select(Server).order_by(Server.id)
    if not user.is_admin:
        # Show servers the user can access: their own plus any shared to them
        # (scope=all, or a specific ServerUser grant). Management is gated in the template.
        granted = (
            select(ServerUser.server_id)
            .where(ServerUser.server_id == Server.id, ServerUser.user_id == user.id)
            .exists()
        )
        stmt = stmt.where(or_(
            Server.owner_id == user.id,
            Server.share_scope == ShareScope.all,
            granted,
        ))
    return list((await db.exec(stmt)).all())


async def _server_models_map(db: AsyncSession, servers: list[Server]) -> dict[int, list[ServerModel]]:
    ids = [s.id for s in servers]
    out: dict[int, list[ServerModel]] = {}
    if not ids:
        return out
    rows = (
        await db.exec(
            select(ServerModel).where(ServerModel.server_id.in_(ids)).order_by(ServerModel.model_id)
        )
    ).all()
    for row in rows:
        out.setdefault(row.server_id, []).append(row)
    return out


async def _shareable_users(db: AsyncSession) -> list[User]:
    """Active users an owner/admin may grant `specific` sharing to."""
    rows = await db.exec(select(User).where(User.is_active.is_(True)).order_by(User.username))
    return list(rows.all())


# #102 scale fix, sharpened by #140: a sharing card never preloads the whole user table. With
# no search query the card renders only its grantees; with a query it renders a CANDIDATE_LIMIT
# match shortlist. Further matches come from GET /users/search on demand, so the page DOM stays
# proportional to grants + 5 *searched*.
CANDIDATE_LIMIT = 5
# #241: two characters is a prefix drill, not a search. Below this length the picker source
# returns nobody and counts nothing, so an account cannot walk the user table out a letter at a
# time. An admin who wants the whole table has the Users page, which is admin-only.
MIN_SEARCH_LEN = 3
templates.env.globals["MIN_SEARCH_LEN"] = MIN_SEARCH_LEN  # the no-JS search box states it too


def _escape_like(term: str) -> str:
    """Escape LIKE wildcards so a typed % or _ matches literally."""
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def _share_candidates(
    db: AsyncSession, *, q: str, exclude_rows: list[User], is_admin: bool
) -> tuple[list[User], int | None, bool]:
    """One sharing card's candidate list: `(users, remaining, more)`.

    #241's three rules, in the order the answer gave them: a query below MIN_SEARCH_LEN lists
    nobody and counts nothing; ranking runs inside the query itself — exact match first, then
    prefix, then substring, alphabetical within a tier — so the bound this ticket found (an
    alphabetical 200-row window that could drop the closest name while the count still read true)
    is gone, and no search pulls 200 rows; and the further-match **count** is an admin's number,
    with every other viewer getting `remaining = None` plus `more`, which says only that the
    shortlist is not the whole answer. The size of the user base is therefore no longer readable
    from a sharing card.

    #140: with an *empty* query nothing is listed at all, so a card's DOM never scales with the
    user table. exclude_rows (the card's owner and its current grantees) drop out of both the list
    and the count; only active users appear, which is why a deleted account never surfaces here —
    deletion clears `is_active` (`admin/cascade.deactivate_user`).
    """
    exclude_ids = {u.id for u in exclude_rows if u.id is not None}
    conds: list = [User.is_active.is_(True)]
    if exclude_ids:
        conds.append(User.id.notin_(exclude_ids))
    q = q.strip()
    if 0 < len(q) < MIN_SEARCH_LEN:
        return [], None, False
    if not q:
        total = (await db.exec(select(func.count()).select_from(User).where(*conds))).one()
        return [], (total if is_admin else None), bool(total)
    conds.append(User.username.like(f"%{_escape_like(q)}%", escape="\\"))
    total = (await db.exec(select(func.count()).select_from(User).where(*conds))).one()
    closest = case(
        (func.lower(User.username) == q.lower(), 0),
        (User.username.like(f"{_escape_like(q)}%", escape="\\"), 1),
        else_=2,
    )
    rows = list(
        (
            await db.exec(
                select(User).where(*conds).order_by(closest, User.username).limit(CANDIDATE_LIMIT)
            )
        ).all()
    )
    remaining = max(total - len(rows), 0)
    return rows, (remaining if is_admin else None), remaining > 0


async def _shared_users_map(db: AsyncSession, servers: list[Server]) -> dict[int, set[int]]:
    """server_id -> granted user ids (ServerUser rows backing share_scope == specific)."""
    ids = [s.id for s in servers]
    out: dict[int, set[int]] = {}
    if not ids:
        return out
    rows = (
        await db.exec(select(ServerUser).where(ServerUser.server_id.in_(ids)))
    ).all()
    for row in rows:
        out.setdefault(row.server_id, set()).add(row.user_id)
    return out


def _checked(value: str | None) -> bool:
    """Whether a checkbox field was submitted as on ("on"/"true"/"1"/"yes"), case-insensitive.

    HTML checkboxes send nothing when unchecked, so unchecked means False — the replace semantics
    the server settings form uses (#98, #139).
    """
    return (value or "").strip().lower() in {"on", "true", "1", "yes"}


async def _owned_server(
    server_id: int, user: User, db: AsyncSession, *, include_deleted: bool = False
) -> Server | None:
    server = await db.get(Server, server_id)
    if server is None or (server.owner_id != user.id and not user.is_admin):
        return None
    if server.deleted_at is not None and not include_deleted:
        return None
    return server


async def _render_servers(
    request, user, db, *, command=None, created_name=None, renamed_from=None, status_code=200,
    status="all", enabled="all", share_q="", nested_notice=None, nested_refused=False,
):
    servers = await _list_servers(user, db)
    models = await _server_models_map(db, servers)
    # #99: the selection (for the picker's checkboxes) and the resulting availability flags
    # (for the models table) are computed from mode+selection, exactly like routing does.
    selections = {s.id: selected_model_ids(s) for s in servers}
    # #192/#239: what a probe has reported per server, with no fallback — an empty list is
    # "never protocol-probed", which the card and the settings section say out loud. Nothing here is
    # editable: discovery's fingerprint cycle is the only writer of that column.
    protocols_map = {s.id: sorted(stored_protocols(s.protocols_json)) for s in servers}
    # #197: the route matrix, read-only. An empty view is the state "the battery has never run here",
    # which the card renders as *not measured* rather than as a row of refusals (#239's rule for
    # protocols, carried onto the new dimension). Everything the card shows is built here from the stored
    # blob — verdicts, the evidence behind each one, the probe stamp and the key caveat — because a badge
    # has to say how it was reached (#197 comment 8060's item 4) and reading a storage shape is not the
    # template's job. Nothing on this page can write the column: discovery's fingerprint cycle is its only
    # writer.
    route_matrix_map = {s.id: matrix_view(s.route_matrix_json) for s in servers}
    availabilities = {
        s.id: {m.model_id: model_is_available(s, m.model_id) for m in models.get(s.id, [])}
        for s in servers
    }
    model_counts = {
        s.id: sum(
            1 for m in models.get(s.id, [])
            if m.deleted_at is None and model_is_available(s, m.model_id)
        )
        for s in servers
    }
    shared = await _shared_users_map(db, servers)
    # #125: recent failed attempts per server, for the card mini-tables. The 24 h window is
    # fixed — a card answers "what did this server fail on recently?", independent of filters.
    server_errors = await analytics.recent_errors(
        db, since=utcnow() - timedelta(hours=24), user_id=None if user.is_admin else user.id
    )
    owner_ids = {s.owner_id for s in servers}
    owner_rows = (
        list((await db.exec(select(User).where(User.id.in_(owner_ids)))).all()) if owner_ids else []
    )
    # #206: the owner's username is no longer rendered for a server the viewer does not own, so
    # this only feeds the sharing editor's "exclude the owner" rule — no name map is built.
    owner_by_id = {u.id: u for u in owner_rows}
    # #292: which cards belong to an account that cannot route. Nothing about those server rows has
    # changed — a suspension excludes them from candidacy rather than switching them off — so the
    # page has to say it, or an owner reads an unchanged card as a broken engine and a grantee sees
    # a route that quietly answers 403. The owner's username travels only to that owner and to an
    # admin, which is #206's read rule: a grantee needs to know the route is parked, not whose
    # account did it.
    parked_owners = {
        s.id: (owner_by_id[s.owner_id].username if s.owner_id in owner_by_id else None)
        if (user.is_admin or s.owner_id == user.id)
        else None
        for s in servers
        if not account_may_route(owner_by_id.get(s.owner_id))
    }
    # #102/#140: candidates are search-driven per owned card (no share_q → grantees only;
    # share_q → a CANDIDATE_LIMIT shortlist); grantees always render so the no-JS submit preserves
    # them. #241: the further-match count is an admin's number — a normal owner gets only `more`,
    # so a card cannot be read for how many accounts the router has.
    grantee_ids = {uid for ids in shared.values() for uid in ids}
    grantee_rows = (
        list((await db.exec(select(User).where(User.id.in_(grantee_ids)))).all()) if grantee_ids else []
    )
    grantee_by_id = {u.id: u for u in grantee_rows}
    share_selected: dict[int, list[User]] = {}
    share_candidates: dict[int, list[User]] = {}
    share_remaining: dict[int, int | None] = {}
    share_more: dict[int, bool] = {}
    for s in servers:
        if s.id is None or (s.owner_id != user.id and not user.is_admin):
            continue  # only owned cards render the sharing editor
        granted = shared.get(s.id) or set()
        share_selected[s.id] = [grantee_by_id[uid] for uid in sorted(granted) if uid in grantee_by_id]
        exclude_rows: list[User] = []
        if s.owner_id in owner_by_id:
            exclude_rows.append(owner_by_id[s.owner_id])
        exclude_rows += [grantee_by_id[uid] for uid in granted if uid in grantee_by_id]
        (
            share_candidates[s.id],
            share_remaining[s.id],
            share_more[s.id],
        ) = await _share_candidates(db, q=share_q, exclude_rows=exclude_rows, is_admin=user.is_admin)
    # #202: average tokens/sec per (server, model) for the card model tables, over the same fixed
    # window the recent-error mini-tables use (a card answers "what does this model do here?").
    # The report's own gates travel with it, so the card prose states the same ones the numbers
    # were computed with (#216).
    model_speeds, _bare_speeds, speed_report = await _speed_maps(db, user)
    speed_min_samples = speed_report["min_samples"]
    speed_min_text_tokens = speed_report["min_text_tokens"]
    # #204: the shared per-server stat set, so this page shows runtime state as well as config.
    # Same fixed window as the model speeds and the recent-error tables above.
    server_rows = await analytics.server_rollup(
        db, since=utcnow() - timedelta(hours=_SPEED_WINDOW_HOURS),
        user_id=user.id, is_admin=user.is_admin, min_samples=speed_min_samples,
    )
    # #243 D: an owner reads their card to find out whether somebody else got at their server. One
    # query for the whole page, newest edit per server. Only the owner is told: rows are filtered to
    # servers they own, so a grantee never reads another account's operating history (#206's read
    # rule), and an owner's own edits write no rows, so a clean server carries no line.
    admin_edits = await latest_edits(db, [s.id for s in servers if s.owner_id == user.id and s.id is not None])
    return render(
        request, "servers.html", user=user, servers=servers, models=models,
        server_rows=server_rows,
        admin_edits=admin_edits,
        share_selected=share_selected,
        share_candidates=share_candidates, share_remaining=share_remaining,
        share_more=share_more, share_q=share_q,
        model_selections=selections, model_availabilities=availabilities, model_counts=model_counts,
        parked_owners=parked_owners,
        model_speeds=model_speeds, speed_hours=_SPEED_WINDOW_HOURS,
        speed_min_samples=speed_min_samples, speed_min_text_tokens=speed_min_text_tokens,
        protocols_map=protocols_map,
        # #197: the route matrix's read-only view (the badge row on the card).
        route_matrix_map=route_matrix_map,
        node_preference=NODE_PREFERENCE,
        command=command, created_name=created_name, renamed_from=renamed_from,
        # #296: the nested-router outcome, said at the action rather than three minutes later on a tag.
        nested_notice=nested_notice, nested_refused=nested_refused,
        suggested_name=suggested_server_name(),
        status_code=status_code,
        status=status, enabled=enabled, server_errors=server_errors,
    )


@router.get("/servers")
async def servers_page(
    request: Request,
    status: str = Query("all"),
    enabled: str = Query("all"),
    share_q: str = Query(""),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    if user is None:
        return RedirectResponse("/login", status_code=303)
    return await _render_servers(
        request, user, db, status=_norm_status(status), enabled=_norm_enabled(enabled),
        share_q=share_q.strip(),
    )


# How many trail rows the page prints (#285). The REST route caps its own `limit` at 200 for the same
# reason: a trail is read by a person, and a server with years of administrator edits should not render
# an unbounded table. Older rows stay in the database and remain reachable through the API.
_TRAIL_PAGE_LIMIT = 200


@router.get("/servers/{server_id}/edits")
async def server_edit_trail(    request: Request,
    server_id: int,
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """The readable trail behind the card's one line (#285).

    #243 D gives an owner a sentence on the card and `GET /admin/api/v1/servers/{id}/edits` for a
    script, and neither answers the question the sentence raises — *what else happened, and how*.
    This page is that answer: every recorded row, newest first, naming the surface the write arrived
    on (#285) beside the change itself, so "over the API" and "from the admin panel" are visible
    without a script and without an administrator to ask.

    Owner-or-admin only, and a miss redirects with "Server not found." like every other server page
    here rather than showing an empty trail: somebody a server is merely shared with has no business
    learning that it has a history (#206's read rule). A tombstoned server renders, because the trail
    is precisely what has to survive the deletion (#168) — this is the page an owner comes back to
    after the machine is gone.
    """
    if user is None:
        return RedirectResponse("/login", status_code=303)
    server = await _owned_server(server_id, user, db, include_deleted=True)
    if server is None:
        return await _redirect(request, "/servers", category="error", message="Server not found.")
    return render(
        request, "server_edits.html", user=user, server=server,
        rows=await edit_history(db, server.id, limit=_TRAIL_PAGE_LIMIT),
        limit=_TRAIL_PAGE_LIMIT,
        mine=server.owner_id == user.id,
        deleted=server.deleted_at is not None,
    )


@router.get("/servers/name-suggestion")
async def server_name_suggestion(
    request: Request,
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """#220: one fresh, free `<Verb>-<Creature>` server name as JSON.

    The Regenerate control asks the router for a name instead of inventing one in the browser: the
    word list lives in `names.py` and "is it free?" is a database question — `name_checks.
    free_server_name` checks both halves of the shared `<prefix>/<rest>` namespace (an active
    server's name *and* a live username) and walks the `-2` counter. Duplicating either client-side
    would drift from the rules the submit paths enforce.

    Session cookie or Bearer admin token, like every handler here, so an agent can pick a free name
    before it PATCHes a rename. Nothing is written: the name is not reserved, so it can still be
    claimed between this answer and the submit — which is why register and rename re-check rather
    than trusting it.
    """
    if user is None:
        return JSONResponse({"detail": "login required"}, status_code=401)
    return JSONResponse({"name": await free_server_name(db)})


@router.get("/users/search")
async def users_search(
    request: Request,
    q: str = Query(""),
    exclude: list[int] = Query(default=[]),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """Share-picker search source (#102): up to CANDIDATE_LIMIT active users whose names closest
    match q, as JSON, so sharing cards never preload the user table.

    #241 set the three rules this route follows. `q` must be at least MIN_SEARCH_LEN characters:
    below that it answers no users and no count with `"reason": "too_short"`, because a one- or
    two-character query is a prefix drill rather than a search and an account must not be able to
    walk the user table out letter by letter (the admin's own Users page is where the whole table
    is readable). Ranking is exact match first, then prefix, then substring, alphabetical within a
    tier, and it runs in the query — there is no bounded window that can miss the closest name.
    `remaining`, the count of further matches, is an admin's figure: a normal owner gets `null`
    there plus `"truncated": true` when the shortlist is not the whole answer, so the size of the
    user base is not readable from a sharing card. An empty q lists nobody and reports only that
    count or truncation (#140). exclude (the card's owner and the picker's current selection) drops
    out of the results and the count. Only active users appear, which is why a deleted account never
    surfaces here: deletion clears `is_active` (`admin/cascade.deactivate_user`). Any signed-in user
    may call it, because a share picker has to work for a normal server owner.
    """
    if user is None:
        return JSONResponse({"detail": "login required"}, status_code=401)
    q = q.strip()
    if 0 < len(q) < MIN_SEARCH_LEN:
        return JSONResponse(
            {"users": [], "remaining": None, "truncated": False, "reason": "too_short"}
        )
    exclude_rows = (
        list((await db.exec(select(User).where(User.id.in_(exclude)))).all()) if exclude else []
    )
    users, remaining, more = await _share_candidates(
        db, q=q, exclude_rows=exclude_rows, is_admin=user.is_admin
    )
    return JSONResponse({
        "users": [{"id": u.id, "name": u.username, "admin": u.is_admin} for u in users],
        "remaining": remaining,
        "truncated": more,
        "reason": None,
    })


@router.post("/servers")
async def servers_register(
    request: Request,
    # #207: optional. An empty or absent name registers with a generated `<Verb>-<Creature>` name
    # (see below), so a `Form(...)` required field — which rejected even `name=` — is wrong here.
    name: str = Form(default=""),
    # #207: optional free-text label shown beside the slug. It is decoration — the name below stays
    # the public-id prefix — so it takes no slug check and no uniqueness check, and blank means "no
    # label" rather than a value the form invents.
    display_name: str = Form(default=""),
    engine_url: str = Form(default="http://127.0.0.1:8000"),
    connect_mode: str = Form(default="tunnel"),
    upstream_api_key: str | None = Form(default=None),
    # #139: "Allow nested router" register checkbox (checked submits "true"; absent = False).
    allow_nested_router: str | None = Form(default=None),
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    if user is None:
        return RedirectResponse("/login", status_code=303)
    validate_csrf(request, csrf_token)
    # #292: registering a server is producing something new, so a suspended account is refused here
    # and not at the door. Its existing cards stay editable underneath.
    if (resp := await _refuse_suspended_write(request, user, "/servers")) is not None:
        return resp
    # #207: a blank name is generated (`Galloping-Goliath`) instead of the literal "server", which
    # collided the moment a second server was added. The form is pre-filled with a suggestion, so a
    # collision on a name of that shape means another operator registered it first — retry rather
    # than failing the form, and try *their* pair with a counter first (`Galloping-Goliath-2`) so
    # the result is still recognisably the name they submitted. A name the operator typed
    # themselves stays an error: silently renaming the server they asked for is worse than the error.
    name = name.strip()
    renamed_from = None
    if not name:
        name = await free_server_name(db)
    elif not is_slug(name):
        return await _redirect(request, "/servers", category="error", message=f"Server name: {SLUG_HINT}")
    else:
        taken = await server_name_taken(db, name)
        if taken is not None:
            if not is_generated_name(name):
                return await _redirect(request, "/servers", category="error", message=f"{taken}.")
            renamed_from = name
            name = await free_server_name(db, base=name)
    engine_url = engine_url.strip() or "http://127.0.0.1:8000"
    mode = ConnectMode.direct if connect_mode == "direct" else ConnectMode.tunnel

    verdict: EngineUrlVerdict | None = None
    if mode == ConnectMode.direct:
        try:
            verdict = validate_engine_url(engine_url, allow_private=get_settings().allow_private_engine_urls)
        except ValueError as exc:  # SSRF guard (§11)
            return await _redirect(
                request, "/servers", category="error", message=f"Unsafe engine URL: {exc}"
            )

    token = None
    engine_key = upstream_api_key.strip() if upstream_api_key else ""
    server = Server(
        owner_id=user.id,
        name=name,
        # #207: label if the operator gave one; blank leaves the row without a label so the card
        # keeps rendering the slug.
        display_name=display_name.strip() or None,
        connect_mode=mode,
        engine_url=engine_url,
        # #284: the guard's own verdict, stored so the card's badge costs no DNS lookup. A tunnel row
        # never carries it — its engine_url is what the agent dials on the engine's machine.
        insecure_transport=verdict.insecure_transport if verdict is not None else False,
        # #139: engine_url may deliberately be another router when the box is checked; unchecked
        # (the default) means a detected nesting gets refused the moment discovery probes it.
        allow_nested_router=(allow_nested_router or "").strip().lower() in {"on", "true", "1", "yes"},
    )
    if engine_key:
        server.engine_api_key_enc = encrypt_engine_key(engine_key)
    if mode == ConnectMode.tunnel:
        token = generate_tunnel_token()
        server.tunnel_token_hash = hash_token(token)
    db.add(server)
    await db.commit()
    await db.refresh(server)

    nested_notice: str | None = None
    nested_refused = False
    if mode == ConnectMode.direct:
        # #284: once per save, not per request — the exposure is a property of the row as saved.
        if verdict is not None:
            note_insecure_transport(server.name, verdict, carries_key=bool(engine_key))
        await discover_server(server.id)
        # The first probe fingerprints the endpoint, so #139's verdict exists the moment this page
        # renders (#296). Without the refresh the row would still carry the pre-probe fingerprint and
        # the banner below would have nothing to say.
        await db.refresh(server)
        nested_refused = nested_router_verdict(server) == NESTED_REFUSED
        nested_notice = nested_router_notice(nested_router_verdict(server))
        command = None
    else:
        command = generate_docker_command(get_settings(), token, engine_url, request, server.name, server.id)
    return await _render_servers(request, user, db, command=command, created_name=name,
                                 renamed_from=renamed_from, nested_notice=nested_notice,
                                 nested_refused=nested_refused)


@router.post("/servers/{server_id}")
async def servers_update(
    request: Request,
    server_id: int,
    name: str = Form(...),
    # #207: label, replace semantics like the other settings on this form: the field always
    # renders, so a blank submit clears the label and the card falls back to the slug.
    display_name: str = Form(default=""),
    # #243 A: a blank value means "unchanged". The owner's form always renders the field; the reduced
    # form an admin sees for someone else's server omits it, because re-pointing the engine is the
    # owner's decision — and a crafted POST naming a different URL is refused below.
    engine_url: str = Form(default=""),
    max_concurrent: int = Form(...),
    node_type: str = Form(...),
    share_scope: str = Form(...),
    share_user_ids: list[int] = Form(default=[]),
    # #99: model availability control. The form always submits the full state: the mode select
    # and every discovered model's checkbox, so unchecked models clear and checked ones select.
    model_access_mode: str = Form("blocklist"),
    model_selected: list[str] = Form(default=[]),
    # #98: single-model mode checkbox. The settings form always renders it, so this is
    # replace semantics like the other fields: checked → True, absent (unchecked) → False.
    single_model_mode: str | None = Form(default=None),
    # #139: nested-router override checkbox — replace semantics like the #98 box: checked →
    # True, absent (unchecked) → False.
    allow_nested_router: str | None = Form(default=None),
    # There is no protocol field on this form (#239): what the engine speaks is reported, not set.
    # A crafted POST naming `protocols` therefore binds to nothing and cannot write the column.
    # #243: the marker saying this POST came from the full settings form. An admin editing someone
    # else's server gets the reduced form, which renders no engine URL, no engine
    # key and no single-model/nesting boxes — those are the owner's to set (answers A and C3). On a
    # foreign server an omitted field is *inert*, so a hand-crafted POST naming it cannot write it;
    # naming it *with* the marker is refused by the authority rule below. The owner's own form is the
    # only form there is, so its fields are live with or without the marker.
    full_settings: str | None = Form(default=None),
    upstream_api_key: str | None = Form(default=None),
    clear_engine_key: str | None = Form(default=None),
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    if user is None:
        return RedirectResponse("/login", status_code=303)
    validate_csrf(request, csrf_token)
    server = await _owned_server(server_id, user, db)
    if server is None:
        return await _redirect(request, "/servers", category="error", message="Server not found.")

    # #141: the settings form posts the full sharing state; validate it before anything is
    # mutated — an admin editing someone else's server may narrow sharing, never widen it.
    try:
        scope_form = ShareScope(share_scope)
    except ValueError:
        return await _redirect(
            request, "/servers", category="error", message=f"Unknown share scope {share_scope!r}."
        )
    error = await sharing_widen_check(db, server, user.id, scope_form, set(share_user_ids))
    if error is not None:
        return await _redirect(request, "/servers", category="error", message=error)

    # #243: the reduced form an admin gets for someone else's server renders no engine URL, no
    # engine key and no single-model/nesting boxes, and posts `full_settings` as the
    # marker that those fields are present. For an owner the full form is the only form there is, so
    # its fields are always live — the marker is what stops a hand-crafted POST against a *foreign*
    # server from writing fields its card never rendered. The authority rule below is then checked on
    # the values this handler *would* write, parsed and clamped exactly as further down, so a refusal
    # cannot be talked past by a value normalized into something wider afterwards.
    full = server.owner_id == user.id or full_settings is not None
    try:
        node_form = NodeType(node_type)
    except ValueError:
        return await _redirect(
            request, "/servers", category="error", message=f"Unknown node type {node_type!r}."
        )
    try:
        mode_form = ModelAccessMode(model_access_mode)
    except ValueError:
        return await _redirect(
            request, "/servers", category="error", message=f"Unknown model availability mode {model_access_mode!r}."
        )

    url_form = (engine_url.strip() or server.engine_url) if full else server.engine_url
    name_form = name.strip() or server.name
    max_form = max(1, min(int(max_concurrent), 64))
    selection_form = sorted({m.strip() for m in model_selected if m.strip()})
    # The credential: the clear checkbox wipes it, a non-empty field replaces it, and neither is a
    # no-op for the authority check — an admin who cannot read a server's key may not wipe it either.
    key_form: str | None = None
    if full and clear_engine_key is not None:
        key_form = ""
    elif full and upstream_api_key and upstream_api_key.strip():
        key_form = upstream_api_key.strip()
    single_form = _checked(single_model_mode) if full else server.single_model_mode
    nested_wanted = _checked(allow_nested_router) if full else server.allow_nested_router
    changes = ServerChanges(
        name=name_form,
        display_name=display_name.strip(),
        engine_url=url_form,
        max_concurrent=max_form,
        node_type=node_form,
        single_model_mode=single_form,
        allow_nested_router=nested_wanted,
        model_access_mode=mode_form,
        model_selection=selection_form,
        share_scope=scope_form,
        share_user_ids=list(share_user_ids),
        upstream_api_key=key_form,
    )
    refusal = await foreign_edit_refusal(db, server, user.id, changes)
    if refusal is not None:
        return await _redirect(request, "/servers", category="error", message=refusal)
    before = await snapshot(db, server)

    url_changed = url_form != server.engine_url
    url_verdict: EngineUrlVerdict | None = None
    if url_changed and server.connect_mode == ConnectMode.direct:
        try:
            url_verdict = validate_engine_url(url_form, allow_private=get_settings().allow_private_engine_urls)
        except ValueError as exc:  # SSRF guard (§11)
            return await _redirect(
                request, "/servers", category="error", message=f"Unsafe engine URL: {exc}"
            )
        # #284: the badge follows the URL, so `http` → `https` clears it and the reverse sets it.
        server.insecure_transport = url_verdict.insecure_transport
    new_name = name_form
    # Grandfathered names (e.g. ones with spaces) may stay; a new/changed name must be a slug.
    if new_name != server.name and not is_slug(new_name):
        return await _redirect(request, "/servers", category="error", message=f"Server name: {SLUG_HINT}")
    # A changed name cannot collide with another live server, nor take a live account's username
    # (#207 — `<username>/<profile>` model ids share the same first-slash prefix namespace).
    if new_name != server.name:
        taken = await server_name_taken(db, new_name, exclude_id=server.id)
        if taken is not None:
            return await _redirect(request, "/servers", category="error", message=f"{taken}.")
    server.name = new_name
    # #207: replace semantics for the label (the form always renders the field). Nothing else on
    # this form depends on it: the slug above is what addresses the server's models.
    server.display_name = display_name.strip() or None
    server.engine_url = url_form
    server.max_concurrent = max_form
    server.node_type = node_form
    server.share_scope = scope_form
    # #99: availability control. The selection is stored as bare engine ids; it is kept even under
    # `disabled` so switching back to blocklist/allowlist restores the previous choice.
    server.model_access_mode = mode_form
    import json

    server.model_selection_json = json.dumps(selection_form)
    # #98: single-model admission flag (checked box submits "on"/"true"; unchecked is absent).
    # #255: the stamp is on the *change*, not on the save. The form always renders the box, so
    # every Save echoes the current value — treating that as an ownership decision would let any
    # unrelated edit (a name fix, a sharing change) retire inference forever. Moving the box is
    # the only thing on this form that means "this value is mine".
    if single_form != server.single_model_mode:
        server.single_model_human_set_at = utcnow()
    server.single_model_mode = single_form
    # #139: same replace semantics; remember the flip because a nested-router override is a
    # discovery decision — it drives the same forced re-probe the URL change below triggers.
    override_changed = nested_wanted != server.allow_nested_router
    server.allow_nested_router = nested_wanted
    # #192/#239: nothing here writes `protocols_json` any more. The owner's form used to store what
    # was ticked on every save — which meant that pressing Save wiped a probed set back to
    # "never probed", and that "Refresh models" quietly replaced a pin nobody could see. The column
    # now belongs to discovery's fingerprint cycle alone, so saving settings leaves the probe's
    # answer exactly where it was.
    # Engine key: the "clear" checkbox wipes it; a non-empty field replaces it; a blank
    # field (with no clear) leaves the stored key unchanged.
    if key_form is not None:
        server.engine_api_key_enc = encrypt_engine_key(key_form) if key_form else None
    db.add(server)
    await db.commit()

    # #284: after the commit, so a refusal further down this handler cannot leave a warning about an
    # edit that never landed; the key is read afterwards because the same form may have just set or
    # cleared it.
    if url_verdict is not None:
        note_insecure_transport(server.name, url_verdict, carries_key=bool(server.engine_api_key_enc))

    # Share grants back share_scope == specific. Replace the grant rows for that scope;
    # clear them for owner/all so stale grants never linger. The owner always has access,
    # so they are never stored as a grantee.
    await db.exec(delete(ServerUser).where(ServerUser.server_id == server.id))
    if server.share_scope == ShareScope.specific:
        # #168 gap 3: `valid_ids` is the SSR-side grant-target validation — the picker only
        # ever offers active users, and a crafted form POST naming unknown, tombstoned, or
        # disabled ids has those ids dropped, so a ghost grant can never be written here.
        valid_ids = {u.id for u in await _shareable_users(db)}
        for uid in share_user_ids:
            if uid != server.owner_id and uid in valid_ids:
                db.add(ServerUser(server_id=server.id, user_id=uid))
    await db.commit()

    if (url_changed or override_changed) and server.connect_mode == ConnectMode.direct:
        # #139: re-fingerprint the new endpoint — a cached verdict (a nested-router refusal
        # included) must not shadow the server's corrected URL. Flipping the override re-runs
        # the same forced probe: checked routes the detected nesting, unchecked reinstates
        # the refusal.
        await discover_server(server.id, force_reprobe=True)
        await db.refresh(server)  # the verdict this probe just wrote, for the flash below
    # #243 D: an admin's accepted reduction of someone else's server is recorded and announced, with
    # the old → new values read from the snapshot taken before the write.
    await record_edit(db, server, user, describe(before, changes), source=EDIT_SOURCE_WEB)
    # #296: a save that re-probed has an outcome worth stating, and the flash is where the operator is
    # already looking. "Server updated." alone sends them back to the list to find the tag themselves,
    # which is the gap this closes. The override being *on* is said too: an operator who meant the
    # nesting must be able to see it applied rather than infer it from a card that looks healthy.
    verdict = nested_router_verdict(server)
    notice = nested_router_notice(verdict)
    if notice is None:
        return await _redirect(request, "/servers", category="success", message="Server updated.")
    if verdict == NESTED_REFUSED:
        return await _redirect(request, "/servers", category="warn",
                               message=f"Server updated. {notice}")
    return await _redirect(request, "/servers", category="success",
                           message=f"Server updated. {notice}")


@router.post("/servers/{server_id}/regenerate")
async def servers_regenerate(
    request: Request,
    server_id: int,
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    if user is None:
        return RedirectResponse("/login", status_code=303)
    validate_csrf(request, csrf_token)
    # #292: regenerating a tunnel credential hands out a new way to run work on this machine, so a
    # suspended account cannot do it. Revoking the token it already issued is not gated — that is the
    # recourse the ticket exists to keep, and the reason sign-in still works.
    if (resp := await _refuse_suspended_write(request, user, "/servers")) is not None:
        return resp
    server = await _owned_server(server_id, user, db)
    if server is None or server.connect_mode != ConnectMode.tunnel:
        return await _redirect(request, "/servers", category="error", message="Not a tunnel server.")
    # #243 A: minting a token is not an admin lever — it creates the credential the owner's agent
    # authenticates with and drops their live connection. The card hides the button for a non-owner;
    # this is the defensive half, mirroring REST `regenerate-token`.
    refusal = token_mint_refusal(server, user.id)
    if refusal is not None:
        return await _redirect(request, "/servers", category="error", message=refusal)

    token = generate_tunnel_token()
    server.tunnel_token_hash = hash_token(token)
    db.add(server)
    await db.commit()
    conn = registry.get(server.id)
    if conn is not None:
        await conn.close(1000, "token regenerated")
    command = generate_docker_command(get_settings(), token, server.engine_url, request, server.name, server.id)
    return await _render_servers(request, user, db, command=command, created_name=server.name)


@router.post("/servers/{server_id}/roll-name")
async def servers_roll_name(
    request: Request,
    server_id: int,
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """#220: the no-JavaScript path for Regenerate — rename to a fresh generated name now.

    With JS the dice button only *fills* the Name box, so the operator reads the public-id
    consequence and confirms before anything is written. That control cannot exist without JS, so
    the action row posts here instead: rename immediately and state in the flash what just changed,
    the same way Delete server and Regenerate token report themselves.

    A name the operator typed is never replaced (the #207 rule that a chosen name is theirs to
    resolve): only a name of the generated shape is rollable, and anything else is an error that
    points at the Name box.
    """
    if user is None:
        return RedirectResponse("/login", status_code=303)
    validate_csrf(request, csrf_token)
    server = await _owned_server(server_id, user, db)
    if server is None:
        return await _redirect(request, "/servers", category="error", message="Server not found.")
    if not is_generated_name(server.name):
        return await _redirect(
            request, "/servers", category="error",
            message=f"'{server.name}' is a name you chose, not a generated one. Type the new name "
                    "in the Name box instead — Regenerate only rolls generated names.",
        )
    old = server.name
    server.name = await free_server_name(db)
    db.add(server)
    await db.commit()
    # #243 B2 + D: renaming is one of the levers an admin keeps on someone else's server — a fleet
    # is identified by its names — so the rename is recorded and announced, because it breaks every
    # client addressing the old `<server>/<model>` id.
    await record_edit(
        db, server, user, [f"renamed '{old}' to '{server.name}'"],
        source=EDIT_SOURCE_WEB,
        action="its public model ids are now " + f"{server.name}/<model>, so clients using {old}/<model> must change",
    )
    # The name is the `<server>/` half of every public model id, so the flash has to say what broke
    # for clients rather than just reporting a successful write.
    return await _redirect(
        request, "/servers", category="success",
        message=f"Renamed '{old}' to '{server.name}'. Its models are now advertised as "
                f"{server.name}/<model>, so clients that address {old}/<model> must change it.",
    )


@router.post("/servers/{server_id}/enabled")
async def servers_set_enabled(
    request: Request,
    server_id: int,
    enabled: str = Form(...),
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    if user is None:
        return RedirectResponse("/login", status_code=303)
    validate_csrf(request, csrf_token)
    server = await _owned_server(server_id, user, db)
    if server is None:
        return await _redirect(request, "/servers", category="error", message="Server not found.")
    want_enabled = enabled == "true"
    if want_enabled and server.owner_id != user.id:
        # #194: the switch is a lever over someone's machine. An admin (or a grantee) may take a
        # server off the cluster, but only its owner puts it back; the card renders the switch to a
        # non-owner only while the server is still enabled, so this is the defensive half.
        return await _redirect(
            request, "/servers", category="error",
            message="Only the owner can enable this server. You may disable it, but putting "
                    "someone else's machine back into rotation is their decision (#194).",
        )
    if want_enabled and not await owner_account_active(db, server.owner_id):
        # #142's rule, kept after #292 removed the cascade write: whoever suspended an account must
        # not be able to keep its fleet running through the enable switch. The sentence names the
        # account state rather than the switch, because the person reading it needs to know which of
        # the two to change — and that a reactivation does not switch anything for them (#292).
        return await _redirect(
            request, "/servers", category="error",
            message="The account that owns this server is deactivated, so it cannot be enabled. An "
                    "administrator has to reactivate the account first; after that the servers its "
                    "owner had already enabled route again on their own, and this one needs its own "
                    "switch (#194).",
        )
    if want_enabled:
        # #277: the panel is the third enable surface, so the private-address switch is enforced
        # here as well. A card whose engine URL the switch forbids cannot be switched back on while
        # it is off, or the operator would be dialing an address this router has decided not to
        # dial, one card at a time.
        refusal = await enable_refusal(db, server)
        if refusal is not None:
            return await _redirect(request, "/servers", category="error", message=refusal)
    was_enabled = server.enabled
    server.enabled = want_enabled  # manual on/off switch (#33)
    if want_enabled:
        cleared_on_enable(server)  # #277: an owner's own enable ends the guard's claim on the row
    db.add(server)
    await db.commit()
    state = "enabled" if server.enabled else "disabled"
    # #243 D: disabling is the enable/disable direction an admin keeps (#194), so it is recorded —
    # an owner reading `disabled` on their card can see who switched it off. Only a real change
    # writes a row: a second disable announces nothing.
    if not want_enabled and was_enabled:
        await record_edit(
            db, server, user, [], source=EDIT_SOURCE_WEB, action="took it out of rotation (#194): only its owner can put it back"
        )
    return await _redirect(request, "/servers", category="success", message=f"Server {state}.")


@router.post("/servers/{server_id}/refresh")
async def servers_refresh(
    request: Request,
    server_id: int,
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """Re-probe a server's engine now, on demand (#81).

    Discovery already runs on a cadence (health-check interval + a fresh probe when a server comes
    back online). This is the manual override: it forces a full re-probe — re-fingerprinting the
    engine family (#87) and re-reading context and capabilities for every advertised model (#84,
    #85) — rather than only the models that changed. Use it after loading/unloading a model on the
    engine without waiting for the next cycle. A model the engine stopped advertising is tombstoned
    by the same cycle (#88) and one that reappeared is revived.

    What it rewrites, stated in full because the button used to promise less than it did (#239):
    the server's wire protocols are re-probed and the answer replaces what is stored — that is now
    the *only* writer of that column, since the manual pin has been removed, so a refresh cannot
    overwrite an operator's setting. Each model row's per-door ``embedding`` observation is
    re-derived too, and for a door this cycle cannot decide it is withdrawn rather than kept, so a
    stale ``false`` stops excluding a door the engine regained. The operator's ``declared`` tags,
    the model params (#150) and the cost columns (#162) all survive: a re-probe asks the engine,
    it never resets what a person set.
    """
    if user is None:
        return RedirectResponse("/login", status_code=303)
    validate_csrf(request, csrf_token)
    server = await _owned_server(server_id, user, db)
    if server is None:
        return await _redirect(request, "/servers", category="error", message="Server not found.")
    if not await owner_account_active(db, server.owner_id):
        # #292: the router does not dial a parked account's engine at all — the health loop skips it
        # and discovery refuses it — so saying "unreachable" here would blame the machine for a state
        # the machine has nothing to do with. Naming the account state is also what tells an admin
        # which of the two to fix.
        return await _redirect(
            request, "/servers", category="error",
            message=f"Not refreshed: the account that owns {server.name} is deactivated, so the "
                    "router does not probe its engine. An administrator has to reactivate the "
                    "account first (#292).",
        )
    ok = await discover_server(server.id, force_reprobe=True)
    if ok:
        # #243 D: a forced re-probe rewrites the owner's model rows (context, capabilities,
        # tombstoned models, the observed protocol set), so an admin doing it on someone else's
        # engine is recorded even though no setting was edited.
        await record_edit(
            db, server, user, [], source=EDIT_SOURCE_WEB, action="forced a model re-probe (#81): the engine's answers rewrote its model rows"
        )
        return await _redirect(request, "/servers", category="success", message=f"Models refreshed for {server.name}.")
    return await _redirect(
        request, "/servers", category="error", message=f"Refresh failed: {server.name} is unreachable."
    )


@router.post("/servers/{server_id}/delete")
async def servers_delete(
    request: Request,
    server_id: int,
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    if user is None:
        return RedirectResponse("/login", status_code=303)
    validate_csrf(request, csrf_token)
    server = await _owned_server(server_id, user, db, include_deleted=True)
    if server is None:
        return await _redirect(request, "/servers", category="error", message="Server not found.")
    await tombstone_server(db, server.id)  # #168 gap 1: tombstone now also closes the live tunnel socket
    await db.commit()
    # #243 D: an admin deleting someone else's server is the least recoverable foreign action there is.
    await record_edit(db, server, user, [], source=EDIT_SOURCE_WEB, action="deleted the server (tombstone, #168)")
    return await _redirect(request, "/servers", category="success", message="Server deleted.")


# --------------------------------------------------------------------------- client keys (§10.1)
async def _list_keys(user: User, db: AsyncSession, *, deleted: str = "all") -> list[ClientKey]:
    stmt = select(ClientKey).order_by(ClientKey.id)
    stmt = _apply_deleted(stmt, ClientKey.revoked_at, deleted)
    if not user.is_admin:
        stmt = stmt.where(ClientKey.user_id == user.id)
    return list((await db.exec(stmt)).all())


@router.get("/keys")
async def keys_page(
    request: Request,
    deleted: str = Query("all"),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    if user is None:
        return RedirectResponse("/login", status_code=303)
    deleted = _norm_deleted(deleted)
    keys = await _list_keys(user, db, deleted=deleted)
    last_used = await last_used_by_key(db, [k.id for k in keys])
    return render(request, "keys.html", user=user, keys=keys, new_key=None, deleted=deleted,
                  last_used=last_used)


@router.post("/keys")
async def keys_create(
    request: Request,
    name: str = Form(...),
    priority: str = Form(default="medium"),
    privacy_mode: str | None = Form(default=None),
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    if user is None:
        return RedirectResponse("/login", status_code=303)
    validate_csrf(request, csrf_token)
    # #292: minting an inference credential is producing something new, so a suspended account is
    # refused. Revoking the keys it already has is not gated — that is the recourse the ticket exists
    # to preserve.
    if (resp := await _refuse_suspended_write(request, user, "/keys")) is not None:
        return resp
    # The priority is validated here rather than trusted from the form. The `<select>` offers three
    # values, but a crafted post can name a fourth, so the server applies the same rule as the REST
    # schema: three mintable priorities, and #208's keyless tier is not one of them. An unrecognised
    # value used to raise inside `KeyPriority(priority)` and surface as a 500.
    try:
        key_priority = KeyPriority(priority)
    except ValueError:
        return await _redirect(request, "/keys", category="error",
                               message="Priority must be high, medium or low.")
    if key_priority is KeyPriority.anonymous:
        return await _redirect(request, "/keys", category="error",
                               message="Anonymous is the keyless queue tier and cannot be given to a key.")
    raw = generate_client_key()
    record = ClientKey(
        user_id=user.id,
        name=name.strip() or "key",
        key_hash=hash_token(raw),
        key_prefix=key_prefix(raw),
        priority=key_priority,
        privacy_mode=privacy_mode is not None,
    )
    db.add(record)
    await db.commit()
    keys = await _list_keys(user, db)
    last_used = await last_used_by_key(db, [k.id for k in keys])
    return render(request, "keys.html", user=user, keys=keys, new_key=raw, deleted="all",
                  last_used=last_used)


@router.post("/keys/{key_id}/revoke")
async def keys_revoke(
    request: Request,
    key_id: int,
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    if user is None:
        return RedirectResponse("/login", status_code=303)
    validate_csrf(request, csrf_token)
    record = await db.get(ClientKey, key_id)
    if record is None or (record.user_id != user.id and not user.is_admin):
        return await _redirect(request, "/keys", category="error", message="Key not found.")
    if record.revoked_at is None:
        record.revoked_at = utcnow()
        db.add(record)
        await db.commit()
    clear_key_cache()
    return await _redirect(request, "/keys", category="success", message="Key revoked.")


async def _default_catalog_model_id(db: AsyncSession, user: User) -> str | None:
    """First live catalog model, scoped exactly like the model catalog (#62): admins see every
    server's models, normal users only their own. None when the catalog is empty — the snippets
    then show their placeholder and the embedded models-curl tells the user what to use."""
    stmt = (
        select(ServerModel, Server)
        .join(Server, ServerModel.server_id == Server.id)
        .where(Server.deleted_at.is_(None), ServerModel.deleted_at.is_(None))
        .order_by(ServerModel.id)
        .limit(1)
    )
    if not user.is_admin:
        stmt = stmt.where(Server.owner_id == user.id)
    row = (await db.exec(stmt)).first()
    if row is None:
        return None
    model_row, server = row
    return public_id(server.name, model_row.model_id)


@router.get("/keys/{key_id}/config")
async def keys_config(
    request: Request,
    key_id: int,
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
    base_url: str | None = Query(None),
    include_params: bool = Query(False),
):
    """Per-key ready-to-paste client configs for common tools (#123): OpenCode, Codex, Claude
    Code, Open WebUI and a generic OpenAI-compatible block. Snippets reference the key only as
    ``$LLM_ROUTER_API_KEY`` — the secret was shown once at creation and is never re-read here.
    ``?base_url=`` overrides the public base the snippets print; invalid values are ignored.
    ``?include_params=1`` embeds the baked model's pinned generation params (#150/#151)."""
    if user is None:
        return RedirectResponse("/login", status_code=303)
    record = await db.get(ClientKey, key_id)
    if record is None or (record.user_id != user.id and not user.is_admin):
        return await _redirect(request, "/keys", category="error", message="Key not found.")
    try:
        override = validated_base_override(base_url)
    except ValueError:
        override = None
    base = override or client_base_url(get_settings(), request)
    default_model = await _default_catalog_model_id(db, user)
    params = await pinned_params(db, user, default_model) if include_params else None
    return render(
        request,
        "keys_config.html",
        user=user,
        key=record,
        base_url=base,
        model=default_model,
        include_params=include_params,
        params_injected=bool(params),
        tools=render_snippets(base, default_model, params),
    )


# --------------------------------------------------------------------------- users (§10.1, §10.4)
async def _require_admin_page(request: Request, user: User | None):
    if user is None:
        return RedirectResponse("/login", status_code=303)
    if not user.is_admin:
        return await _redirect(request, "/", category="error", message="Admin access required.")
    # #292: administrative authority travels with the account's live state, not with the flag. A
    # suspended admin keeps their own pages — Servers, Keys, Profile — and loses the Users and
    # Settings surfaces, where one account acts on everybody else's. `_has_other_admin` and
    # `_ensure_not_last_admin` guarantee an active administrator always exists, so this can never be
    # the router's lockout; the same rule is on the REST side in `auth/deps.require_admin`.
    if not account_may_route(user):
        return await _redirect(request, "/", category="error", message=DISABLED_ADMIN_REFUSAL)
    return None


@router.get("/users")
async def users_page(
    request: Request,
    deleted: str = Query("all"),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    if (resp := await _require_admin_page(request, user)) is not None:
        return resp
    deleted = _norm_deleted(deleted)
    stmt = _apply_deleted(select(User).order_by(User.id), User.deleted_at, deleted)
    users = (await db.exec(stmt)).all()
    pending = (await db.exec(select(PendingSignup).order_by(PendingSignup.requested_at))).all()
    invites = (await db.exec(select(InviteCode).order_by(InviteCode.created_at.desc()))).all()
    invite_users: dict[str, list[str]] = {}
    if invites:
        rows = (
            await db.exec(
                select(InviteUse.code, User.username)
                .join(User, InviteUse.user_id == User.id)
                .where(InviteUse.code.in_([i.code for i in invites]))
                .order_by(InviteUse.used_at)
            )
        ).all()
        for inv_code, uname in rows:
            invite_users.setdefault(inv_code, []).append(uname)
    return render(request, "users.html", user=user, users=users, pending=pending,
                  invites=invites, invite_users=invite_users, deleted=deleted, now=utcnow(),
                  # #288: an admin's credential revocation on another account is listed here, so the
                  # act that stopped somebody else's scripts is visible where the account is managed
                  # rather than only in the notification the owner received.
                  revocations=await latest_revolutions(db, [u.id for u in users if u.id is not None]),
                  # #244: the failed-sign-in guard's state is shown here, so a guessing run is a
                  # row an admin can read and clear rather than a line they have to grep for.
                  guard_rows=sign_in_guard_rows(),
                  guard_failures=sign_in_failure_total(),
                  guard_window_s=get_settings().login_fail_window_s)


@router.post("/users")
async def users_create(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    email: str | None = Form(default=""),
    is_admin: str | None = Form(default=None),
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    if (resp := await _require_admin_page(request, user)) is not None:
        return resp
    validate_csrf(request, csrf_token)
    username = username.strip()
    email_raw = (email or "").strip()
    account_errors = validate_username_password(username, password)  # the same rule as signup (#246)
    if account_errors:
        return await _redirect(
            request, "/users", category="error", message=" ".join(account_errors.values()))
    # Admin-created accounts are trusted, so we normalize the email (syntax) but skip the
    # MX deliverability check — internal mailboxes need not be publicly reachable.
    email = email_validation.normalize_email(email_raw) if email_raw else None
    if email_raw and email is None:
        return await _redirect(request, "/users", category="error", message=email_validation.EMAIL_HINT)
    if await username_taken(db, username):
        return await _redirect(request, "/users", category="error", message="Username already exists.")
    if email and await email_taken(db, email):
        return await _redirect(request, "/users", category="error", message="That email is already registered.")
    db.add(User(
        username=username, email=email, password_hash=hash_password(password),
        is_admin=is_admin is not None,
    ))
    await db.commit()
    return await _redirect(request, "/users", category="success", message=f"User {username} created.")


@router.post("/users/{user_id}/toggle-admin")
async def users_toggle_admin(
    request: Request,
    user_id: int,
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    if (resp := await _require_admin_page(request, user)) is not None:
        return resp
    validate_csrf(request, csrf_token)
    target = await db.get(User, user_id)
    if target is None or target.deleted_at is not None:
        return await _redirect(request, "/users", category="error", message="User not found.")
    if target.is_admin and not await _has_other_admin(db, target):
        return await _redirect(request, "/users", category="error", message="Cannot remove the last admin.")
    target.is_admin = not target.is_admin
    db.add(target)
    await db.commit()
    return await _redirect(request, "/users", category="success", message="Admin flag updated.")


@router.post("/users/{user_id}/toggle-active")
async def users_toggle_active(
    request: Request,
    user_id: int,
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    if (resp := await _require_admin_page(request, user)) is not None:
        return resp
    validate_csrf(request, csrf_token)
    target = await db.get(User, user_id)
    if target is None or target.deleted_at is not None:
        return await _redirect(request, "/users", category="error", message="User not found.")
    if target.is_active and not await _has_other_admin(db, target):
        return await _redirect(request, "/users", category="error", message="Cannot deactivate the last admin.")
    # #292: the same function the REST half calls, so the panel cannot drift from it — the key-cache
    # flush, #276's session stamp on a reactivation, the `accountedit` row and the owner's
    # notification all come from there. Nothing is written to the target's servers: a suspension is
    # a routing exclusion, which is why the message below says "out of routing" instead of
    # "disabled" and why a reactivation needs no per-server restore.
    change = await set_account_active(db, target, user, active=target.is_active is False)
    return await _redirect(request, "/users", category="success", message=change.message())


@router.post("/users/{user_id}/delete")
async def users_delete(
    request: Request,
    user_id: int,
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    if (resp := await _require_admin_page(request, user)) is not None:
        return resp
    validate_csrf(request, csrf_token)
    target = await db.get(User, user_id)
    if target is None:
        return await _redirect(request, "/users", category="error", message="User not found.")
    if target.id == user.id:
        # #294: an admin's own account is erased from its Profile page, where the act comes with a
        # password re-check. A row on the Users page is an administrator acting on somebody else, and
        # pointing at the page that proves ownership is the honest answer rather than a flat refusal.
        return await _redirect(
            request, "/users", category="error",
            message="Your own account is deleted from your Profile page, where you have to re-enter "
                    "your password (#294).",
        )
    if target.deleted_at is not None:
        return await _redirect(request, "/users", category="error", message="User is already deleted.")
    if not await _has_other_admin(db, target):
        return await _redirect(request, "/users", category="error", message="Cannot delete the last admin.")
    facts = await delete_account(db, target, user)
    return await _redirect(request, "/users", category="success", message=facts.message())


async def _has_other_admin(db: AsyncSession, target: User) -> bool:
    """True if removing target's admin/active status leaves at least one active admin."""
    from sqlalchemy import func

    if not (target.is_admin and target.is_active):
        return True
    count = await db.scalar(
        select(func.count()).select_from(User).where(
            User.is_admin == True, User.is_active == True  # noqa: E712
        )
    )
    return (count or 0) > 1


@router.post("/users/pending/{pending_id}/approve")
async def users_approve(
    request: Request,
    pending_id: int,
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    if (resp := await _require_admin_page(request, user)) is not None:
        return resp
    validate_csrf(request, csrf_token)
    pending = await db.get(PendingSignup, pending_id)
    if pending is None:
        return await _redirect(request, "/users", category="error", message="Request not found.")
    if await username_taken(db, pending.username):
        return await _redirect(request, "/users", category="error", message="Username already taken.")
    db.add(User(username=pending.username, email=pending.email,
                password_hash=pending.password_hash, is_admin=False))
    await db.delete(pending)
    await db.commit()
    return await _redirect(request, "/users", category="success", message=f"Approved {pending.username}.")


@router.post("/users/pending/{pending_id}/deny")
async def users_deny(
    request: Request,
    pending_id: int,
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    if (resp := await _require_admin_page(request, user)) is not None:
        return resp
    validate_csrf(request, csrf_token)
    pending = await db.get(PendingSignup, pending_id)
    if pending is None:
        return await _redirect(request, "/users", category="error", message="Request not found.")
    await db.delete(pending)
    await db.commit()
    return await _redirect(request, "/users", category="success", message="Request denied.")


@router.post("/users/invites")
async def users_create_invite(
    request: Request,
    name: str = Form(default=""),
    max_uses: int = Form(default=1),
    expires_in_days: int = Form(default=7),
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """Mint an invite code from the web UI. A code pre-approves sign-up (instant account),
    valid for ``max_uses`` sign-ups until it expires. The optional ``name`` labels a
    long-running campaign code so it is recognisable in the list."""
    if (resp := await _require_admin_page(request, user)) is not None:
        return resp
    validate_csrf(request, csrf_token)
    name = name.strip()[:120]
    max_uses = max(1, min(max_uses, 1000))
    expires_in_days = max(1, min(expires_in_days, 365))
    code = new_invite_code()
    db.add(InviteCode(
        code=code, name=name, created_by=user.id, max_uses=max_uses,
        expires_at=utcnow() + timedelta(days=expires_in_days),
    ))
    await db.commit()
    label = f"{name} ({code})" if name else code
    return await _redirect(
        request, "/users", category="success",
        message=f"Invite code {label} created — valid for {max_uses} sign-up(s).",
    )


@router.post("/users/invites/{code}/expire")
async def users_expire_invite(
    request: Request,
    code: str,
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """Expire a code early instead of deleting it. The row stays in the list (shown as
    expired) so a campaign's redemption history is never lost, and uses left over are simply
    not redeemable once the timestamp passes.

    A code that is not in the table is refused rather than reported as closed (#240): nothing is
    written and the flash says ``Invite code not found.``, because Expire is the action an operator
    takes when a code has been posted somewhere and they need it to stop admitting accounts — a
    mistyped code reading as "expired" tells them a campaign stopped when it is still open. The REST
    mirror is ``POST /admin/api/v1/invite-codes/{code}/expire``, which answers 404 for the same miss.
    """
    if (resp := await _require_admin_page(request, user)) is not None:
        return resp
    validate_csrf(request, csrf_token)
    record = await db.get(InviteCode, code)
    if record is None:
        return await _redirect(
            request, "/users", category="error", message="Invite code not found."
        )
    record.expires_at = utcnow()
    db.add(record)
    await db.commit()
    return await _redirect(request, "/users", category="success", message="Invite code expired.")


@router.post("/users/sign-in-failures/clear")
async def users_clear_sign_in_failures(
    request: Request,
    username: str = Form(default=""),
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
):
    """Admin unlock for the failed-sign-in guard (#244).

    Clears one username's recorded failures, or every username's when none is named, and sends the
    admin back to the Users page. This is the escape hatch the guard needs: the delay ages out on
    its own, but an operator who is locked behind a penalty they know nothing about should not have
    to wait it out. Address buckets are deliberately left alone — they refill by themselves, and
    unlocking an account is not the same action as resetting a source address.
    """
    if (resp := await _require_admin_page(request, user)) is not None:
        return resp
    validate_csrf(request, csrf_token)
    name = username.strip()
    cleared = clear_sign_in_failures(name or None)
    if name:
        message = f"Failed sign-ins cleared for '{name}'." if cleared else f"'{name}' had no recorded failures."
        flash = "success" if cleared else "info"
    else:
        message = (f"Cleared failed sign-ins for {cleared} account(s)." if cleared
                   else "No failed sign-ins are currently recorded.")
        flash = "success" if cleared else "info"
    return await _redirect(request, "/users", category=flash, message=message)


# --------------------------------------------------------------------------- virtual models (§6.5, §10.1)
def _profile_entries(profile: VirtualProfile) -> list[str]:
    import json

    try:
        data = json.loads(profile.entries_json)
    except json.JSONDecodeError:
        return []
    out = []
    for entry in data:
        model = entry.get("model") if isinstance(entry, dict) else entry
        if model:
            out.append(str(model))
    return out


async def _profile_grants_map(db: AsyncSession, profiles: list[VirtualProfile]) -> dict[int, set[int]]:
    """profile_id -> granted user ids (ProfileUser rows backing share_scope == specific)."""
    ids = [p.id for p in profiles]
    out: dict[int, set[int]] = {}
    if not ids:
        return out
    rows = (await db.exec(select(ProfileUser).where(ProfileUser.profile_id.in_(ids)))).all()
    for row in rows:
        out.setdefault(row.profile_id, set()).add(row.user_id)
    return out


async def _owned_profile(
    profile_id: int, user: User, db: AsyncSession, *, include_deleted: bool = False
) -> VirtualProfile | None:
    """A profile the user may edit/delete: their own, or any profile if they are an admin.

    #168 gap 2: tombstoned profiles are invisible here — no form may edit a tombstone —
    except the delete handler (`include_deleted=True`), where re-delete is an idempotent
    success, mirroring `_owned_server`/server delete.
    """
    profile = await db.get(VirtualProfile, profile_id)
    if profile is None or (profile.owner_id != user.id and not user.is_admin):
        return None
    if profile.deleted_at is not None and not include_deleted:
        return None
    return profile


async def _entry_availability(
    db: AsyncSession, principal: KeyPrincipal, entries: list[str]
) -> dict[str, str]:
    """Classify each distinct pool entry for the offline highlight on the virtual-model page (#36).

    - ``ok``      — at least one live authorized server (or a resolvable shared profile) serves it;
    - ``offline`` — the model is known but only on a server that is offline / degraded / disabled
                    (the 503 backoff case, #32);
    - ``unknown`` — no authorized server hosts it at all (a 404), e.g. a not-yet-discovered id.

    Reuses ``resolve_candidates_full`` so the highlight matches exactly what a request would hit.
    """
    status: dict[str, str] = {}
    for entry in dict.fromkeys(entries):  # distinct, order-preserving
        try:
            cands, _profile = await resolve_candidates_full(db, principal, entry)
            status[entry] = "ok" if cands else "offline"
        except OpenAIAPIError as exc:
            status[entry] = "offline" if exc.status == 503 else "unknown"
    return status


@router.get("/virtual")
async def virtual_page(
    request: Request,
    share_q: str = Query(""),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """Per-user virtual models: profiles you own plus those shared to you (§6.5)."""
    if user is None:
        return RedirectResponse("/login", status_code=303)
    share_q = share_q.strip()
    profiles = await accessible_profiles(db, user.id)
    profiles.sort(key=lambda p: (p.owner_id != user.id, p.name))
    # #168 gap 2: tombstoned profiles feed the page's collapsed, badged section below
    # (the #95 server-page design). A normal user sees only their own tombstones; an
    # admin sees all. They are kept out of `profiles` so no picker or form is built for
    # a dead pool (their grants were already wiped at tombstone time).
    stmt = select(VirtualProfile).where(VirtualProfile.deleted_at.is_not(None)).order_by(VirtualProfile.id)
    if not user.is_admin:
        stmt = stmt.where(VirtualProfile.owner_id == user.id)
    tombstones = list((await db.exec(stmt)).all())
    entries = {p.id: _profile_entries(p) for p in profiles + tombstones}
    grants = await _profile_grants_map(db, profiles)
    all_user_rows = list((await db.exec(select(User))).all())
    owner_names = {u.id: u.username for u in all_user_rows}
    user_by_id = {u.id: u for u in all_user_rows}
    # #102: sharing candidates narrowed like the servers page — shortlist + remaining count per
    # editable profile (shared profiles render no picker), and one shortlist for the create form.
    # #241: that count is an admin's number; a normal owner gets `more` (is there anything else?)
    # rather than how many accounts exist.
    create_candidates, create_remaining, create_more = await _share_candidates(
        db, q=share_q, exclude_rows=[user], is_admin=user.is_admin
    )
    share_selected: dict[int, list[User]] = {}
    share_candidates: dict[int, list[User]] = {}
    share_remaining: dict[int, int | None] = {}
    share_more: dict[int, bool] = {}
    for p in profiles:
        if p.id is None or (p.owner_id != user.id and not user.is_admin):
            continue
        granted = set(grants.get(p.id) or [])
        share_selected[p.id] = [user_by_id[uid] for uid in sorted(granted) if uid in user_by_id]
        exclude_rows = [user_by_id[i] for i in ({p.owner_id} | granted) if i in user_by_id]
        (
            share_candidates[p.id],
            share_remaining[p.id],
            share_more[p.id],
        ) = await _share_candidates(db, q=share_q, exclude_rows=exclude_rows, is_admin=user.is_admin)
    # Known model ids on servers this user can route to, offered as prefixed `server/model`
    # ids so a pool entry can pin a specific server (or stay bare to span servers).
    principal = KeyPrincipal(
        key_id=0, user_id=user.id, priority=KeyPriority.medium,
        privacy_mode=False, is_admin=user.is_admin,
    )
    servers = await authorized_servers(db, principal)
    server_names = {s.id: s.name for s in servers}
    available_models: list[str] = []
    if servers:
        server_by_id = {s.id: s for s in servers}
        rows = (await db.exec(select(ServerModel).where(ServerModel.server_id.in_(list(server_names))))).all()
        # #99: models blocked by a server's availability mode are not offered as pool candidates.
        available_models = sorted({
            public_id(server_names[sm.server_id], sm.model_id)
            for sm in rows
            if sm.server_id in server_names
            and model_is_available(server_by_id[sm.server_id], sm.model_id)
        })
    # Per-model offline highlight (#36): classify every pool entry against what a request would hit.
    all_entries = [m for pool in entries.values() for m in pool]
    entry_status = await _entry_availability(db, principal, all_entries)
    return render(
        request, "virtual.html", user=user, profiles=profiles, entries=entries,
        tombstones=tombstones,
        share_selected=share_selected, share_candidates=share_candidates,
        share_remaining=share_remaining, share_more=share_more, share_q=share_q,
        create_candidates=create_candidates, create_more=create_more,
        create_remaining=create_remaining, owner_names=owner_names,
        available_models=available_models, entry_status=entry_status,
    )


@router.post("/virtual")
async def virtual_create(
    request: Request,
    name: str = Form(...),
    strategy: str = Form(default="any"),
    entries: str = Form(default=""),
    share_scope: str = Form(default="owner"),
    share_user_ids: list[int] = Form(default=[]),
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    if user is None:
        return RedirectResponse("/login", status_code=303)
    validate_csrf(request, csrf_token)
    # #292: a new pool is a new thing routing will read, so a suspended account cannot create one.
    if (resp := await _refuse_suspended_write(request, user, "/virtual")) is not None:
        return resp
    import json

    name = name.strip()
    if not is_slug(name):
        return await _redirect(request, "/virtual", category="error", message=f"Profile name: {SLUG_HINT}")
    if (await db.exec(select(VirtualProfile).where(
        VirtualProfile.owner_id == user.id, VirtualProfile.name == name,
        # #168 gap 2: the name slot is active-scoped — a tombstone releases it.
        VirtualProfile.deleted_at.is_(None),
    ))).first():
        return await _redirect(request, "/virtual", category="error", message="You already have a profile with that name.")
    models = [m.strip() for m in entries.splitlines() if m.strip()]
    scope = ShareScope(share_scope) if share_scope in ShareScope.__members__ else ShareScope.owner
    profile = VirtualProfile(
        owner_id=user.id, name=name, strategy=VirtualStrategy(strategy),
        entries_json=json.dumps([{"model": m} for m in models]),
        share_scope=scope,
    )
    db.add(profile)
    await db.commit()
    await db.refresh(profile)
    if scope == ShareScope.specific:
        valid_ids = {u.id for u in await _shareable_users(db)}
        for uid in share_user_ids:
            if uid != user.id and uid in valid_ids:
                db.add(ProfileUser(profile_id=profile.id, user_id=uid))
        await db.commit()
    return await _redirect(request, "/virtual", category="success", message=f"Profile {public_id(user.username, name)} created.")


@router.post("/virtual/{profile_id}")
async def virtual_update(
    request: Request,
    profile_id: int,
    strategy: str = Form(...),
    entries: str = Form(default=""),
    share_scope: str = Form(default="owner"),
    share_user_ids: list[int] = Form(default=[]),
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    if user is None:
        return RedirectResponse("/login", status_code=303)
    validate_csrf(request, csrf_token)
    import json

    profile = await _owned_profile(profile_id, user, db)
    if profile is None:
        return await _redirect(request, "/virtual", category="error", message="Profile not found.")
    models = [m.strip() for m in entries.splitlines() if m.strip()]
    profile.strategy = VirtualStrategy(strategy)
    profile.entries_json = json.dumps([{"model": m} for m in models])
    if share_scope in ShareScope.__members__:
        profile.share_scope = ShareScope(share_scope)
    db.add(profile)
    await db.commit()
    await db.exec(delete(ProfileUser).where(ProfileUser.profile_id == profile.id))
    if profile.share_scope == ShareScope.specific:
        valid_ids = {u.id for u in await _shareable_users(db)}
        for uid in share_user_ids:
            if uid != profile.owner_id and uid in valid_ids:
                db.add(ProfileUser(profile_id=profile.id, user_id=uid))
    await db.commit()
    return await _redirect(request, "/virtual", category="success", message="Profile updated.")


@router.post("/virtual/{profile_id}/delete")
async def virtual_delete(
    request: Request,
    profile_id: int,
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    if user is None:
        return RedirectResponse("/login", status_code=303)
    validate_csrf(request, csrf_token)
    profile = await _owned_profile(profile_id, user, db, include_deleted=True)
    if profile is None:
        return await _redirect(request, "/virtual", category="error", message="Profile not found.")
    # #168 gap 2: tombstone instead of hard-deleting; tombstone_profile also wipes the
    # ProfileUser grant rows and no-ops on an already-deleted profile (idempotent delete).
    await tombstone_profile(db, profile.id)
    await db.commit()
    return await _redirect(request, "/virtual", category="success", message="Profile deleted.")


# --------------------------------------------------------------------------- model cost (§6.5, §10.1)
@router.get("/model-costs")
async def model_costs_page(
    request: Request,
    q: str | None = Query(default=None),
    server: int | None = Query(default=None),
    priced: str = Query(default="all"),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """Per-model prices, as money, grouped by server, filtered (#217), at the caller's ownership
    scope (#243).

    The page used to be one undifferentiated table over every ``ServerModel`` row: measured on the live
    fleet it listed 47 rows against the 22 models that actually exist, because the rows of soft-deleted
    servers and tombstoned models sat beside the live ones and could not be priced at all. Live rows
    only now, grouped under the server that hosts them, with each price printed as money and the cached
    discount spelled out beside it. ``?q=`` matches a model id or a server name, ``?server=`` narrows to
    one server, and ``?priced=priced|unpriced`` answers the question the wall could not — which of these
    have I actually priced.

    Who sees what (#243): a normal user sees and edits the rows of servers they own; an administrator
    reads the whole fleet — an unpriced model is a hole in fleet cost reporting, so an operator has to
    be able to see it — and edits only the rows on servers they own. A foreign server's rows are listed
    without an editor, so the page cannot offer a write its own rule refuses.
    """
    if user is None:
        return RedirectResponse("/login", status_code=303)
    stmt = (
        select(ServerModel, Server)
        .join(Server, Server.id == ServerModel.server_id)
        .where(ServerModel.deleted_at.is_(None), Server.deleted_at.is_(None))
        .order_by(Server.name, ServerModel.model_id)
    )
    if not user.is_admin:
        stmt = stmt.where(Server.owner_id == user.id)
    pairs = list((await db.exec(stmt)).all())
    total = len(pairs)
    priced_total = sum(1 for model_row, _ in pairs if _model_priced(model_row))
    # Chip list comes from the unfiltered set and in server-name order, so narrowing to one server
    # never hides the servers you could switch to.
    server_options: list[Server] = []
    seen: set[int] = set()
    for _, srv in pairs:
        if srv.id not in seen:
            seen.add(srv.id)
            server_options.append(srv)

    needle = (q or "").strip().lower()
    priced = priced if priced in ("all", "priced", "unpriced") else "all"
    groups: list[dict] = []
    by_id: dict[int, dict] = {}
    shown = 0
    for model_row, srv in pairs:
        if server is not None and srv.id != server:
            continue
        if needle and needle not in model_row.model_id.lower() and needle not in srv.name.lower():
            continue
        view = _cost_model_view(model_row)
        if priced == "priced" and not view["priced"]:
            continue
        if priced == "unpriced" and view["priced"]:
            continue
        group = by_id.get(srv.id)
        if group is None:
            group = {"server": srv, "models": [], "priced": 0, "editable": srv.owner_id == user.id}
            by_id[srv.id] = group
            groups.append(group)
        group["models"].append(view)
        group["priced"] += 1 if view["priced"] else 0
        shown += 1
    return render(request, "model_costs.html", user=user, groups=groups, shown=shown, total=total,
                  priced_total=priced_total, server_options=server_options,
                  q=(q or "").strip(), priced=priced, server_filter=server)


def _model_priced(row: ServerModel) -> bool:
    """Whether a model carries any price at all (#217) — what the priced/unpriced filter counts."""
    return any(
        v is not None
        for v in (row.cost_in_per_mtok, row.cost_cached_in_per_mtok, row.cost_out_per_mtok)
    )


def _cost_model_view(row: ServerModel) -> dict:
    """One model's costs-page view: money display, the exact stored values the editor carries, and
    the cached-in discount.

    The discount is the only place the two in-prices get a relationship — #162 defines the uncached
    premium as ``in − cached in`` but the page never said what that means for a given pair — so it is
    worked out here rather than as template arithmetic. A model priced with no cached discount shows
    ``no discount``; a missing cached price shows nothing, because there is no pair to compare.
    """
    in_price, cached, out_price = (
        row.cost_in_per_mtok, row.cost_cached_in_per_mtok, row.cost_out_per_mtok
    )
    discount: int | None = None
    if in_price and cached is not None:
        pct = max(0, round((1 - cached / in_price) * 100))
        # Rounding must never claim cached tokens are free when the row prices them above zero: a
        # $0.0025 cached price beside a $1,234.57 input rounds to 100% and reads as "free".
        discount = 100 if cached == 0 else min(99, pct)
    return {
        "row": row,
        "priced": _model_priced(row),
        "money": {"in": _money(in_price), "cached": _money(cached), "out": _money(out_price)},
        # The editor keeps the stored value verbatim (bare digits, blank = unset): separators belong
        # to the display, and rounding the field would silently reprice a sub-cent value (#203).
        "stored": {"in": _nfield(in_price), "cached": _nfield(cached), "out": _nfield(out_price)},
        "discount": discount,
    }


@router.post("/model-costs/{row_id}")
async def model_costs_update(
    request: Request,
    row_id: int,
    cost_in: str = Form(default=""),
    cost_cached: str = Form(default=""),
    cost_out: str = Form(default=""),
    clear: str = Form(default=""),
    back_q: str = Form(default=""),
    back_server: str = Form(default=""),
    back_priced: str = Form(default="all"),
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    if user is None:
        return RedirectResponse("/login", status_code=303)
    validate_csrf(request, csrf_token)
    target = _costs_page_url(back_q, back_server, back_priced)
    row = await db.get(ServerModel, row_id)
    if row is None:
        return await _redirect(request, target, category="error", message="Model row not found.")
    # #243: a price is the server owner's to set. The page hides the editor on a foreign server, and
    # this check is what makes hiding it a rule rather than a convenience — a posted form for a row
    # the caller does not own is refused with the same sentence the API answers with.
    server = await db.get(Server, row.server_id)
    if server is None or server.deleted_at is not None:
        return await _redirect(request, target, category="error",
                               message="That model belongs to a deleted server, so nothing can be "
                                       "priced on it (#229).")
    if server.owner_id != user.id:
        return await _redirect(request, target, category="error", message=PRICE_RULE)
    if row.deleted_at is not None:
        return await _redirect(request, target, category="error",
                               message="That model is no longer advertised by its engine, so nothing "
                                       "can be priced on it (#229).")
    # #203: "Clear" is an explicit affordance (`name=clear`), so an operator does not have to
    # blank three fields to unprice a model. The blank-means-unset contract is unchanged:
    # each individual field still clears by emptying it.
    if clear:
        row.cost_in_per_mtok = row.cost_cached_in_per_mtok = row.cost_out_per_mtok = None
        message = "Costs cleared."
    else:
        row.cost_in_per_mtok = _parse_cost(cost_in)
        row.cost_cached_in_per_mtok = _parse_cost(cost_cached)
        row.cost_out_per_mtok = _parse_cost(cost_out)
        message = "Cost updated."
    db.add(row)
    await db.commit()
    return await _redirect(request, target, category="success", message=message)


def _costs_page_url(q: str, server: str, priced: str) -> str:
    """The costs page URL for the filter the operator was working in (#217).

    Save used to redirect to a bare `/model-costs`, so pricing a row from a narrowed or searched view
    threw the flash onto a different list than the one the operator was reading — and on the
    priced/unpriced filter the row just edited left the page entirely, which is how "no feedback after
    saving" reads even though a flash was always there. Each row's form carries its own filter back as
    hidden fields, so the redirect lands on the same list the edit came from.
    """
    params = {"priced": priced if priced in ("all", "priced", "unpriced") else "all"}
    if server.strip().isdigit():
        params["server"] = server.strip()
    if q.strip():
        params["q"] = q.strip()  # free text, so it goes through the encoder
    return "/model-costs?" + urlencode(params)


def _parse_cost(value: str) -> float | None:
    value = (value or "").strip()
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        return None


# --------------------------------------------------------------------------- model params (#150)
async def _visible_model_rows(db: AsyncSession, user: User) -> list[tuple[ServerModel, Server]]:
    """Live model rows the viewer may edit: their own servers' for a normal user, every
    server's for an admin — the same scope the REST mirror applies. Tombstoned models and
    soft-deleted servers are excluded."""
    stmt = (
        select(ServerModel, Server)
        .join(Server, Server.id == ServerModel.server_id)
        .where(ServerModel.deleted_at.is_(None), Server.deleted_at.is_(None))
    )
    if not user.is_admin:
        stmt = stmt.where(Server.owner_id == user.id)
    return list((await db.exec(stmt.order_by(Server.name, ServerModel.model_id))).all())


async def _visible_model_row(
    db: AsyncSession, user: User, row_id: int
) -> tuple[ServerModel, Server] | None:
    row = await db.get(ServerModel, row_id)
    if row is None or row.deleted_at is not None:
        return None
    server = await db.get(Server, row.server_id)
    if server is None or server.deleted_at is not None:
        return None
    if not user.is_admin and server.owner_id != user.id:
        return None
    return row, server


@router.get("/model-params")
async def model_params_page(
    request: Request,
    server: int | None = Query(default=None),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """Per-model generation defaults, grouped by server, edited as a structured field array
    (#152): every known sampling knob is a labelled input — blank shows the grey *Default*
    placeholder and injects nothing, a typed value becomes that model's default where the
    request left the field unset (#150). Those defaults are injected on the OpenAI generation
    endpoints only — chat completions, completions, responses and compaction — never into an
    Anthropic Messages body, where there is no translation layer for the names (#163 §13), and
    never into a multipart upload. Engine-specific extras stay JSON in the collapsed
    custom-fields section; a knob written in both places fails the save rather than guessing.
    ``?server=`` narrows the page to one server — the link from that server's card.
    """
    if user is None:
        return RedirectResponse("/login", status_code=303)
    pairs = await _visible_model_rows(db, user)
    if server is not None:
        pairs = [p for p in pairs if p[1].id == server]
    groups: list[dict] = []
    by_id: dict[int, dict] = {}
    for model_row, srv in pairs:
        group = by_id.get(srv.id)
        if group is None:
            group = {"server": srv, "models": []}
            by_id[srv.id] = group
            groups.append(group)
        group["models"].append(_param_model_view(model_row))
    return render(request, "model_params.html", user=user, groups=groups,
                  fields=list(KNOWN_PARAM_FIELDS.values()), server_filter=server)


def _is_param_scalar(value: object) -> bool:
    """True for values a single-line input can represent (bool is a typo here, not a scalar)."""
    return isinstance(value, (str, int, float)) and not isinstance(value, bool)


def _param_input_text(value: object) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))  # 20.0 → "20": inputs show numbers as operators type them
    return str(value)


def _param_model_view(row: ServerModel) -> dict:
    """Split a row's stored blob into the structured-field inputs' values and the advanced-JSON
    remainder, plus the collapsed-summary chip — empty for a model that stores nothing, in which
    case the card renders no chip at all (#170). A known knob holding something an input cannot
    represent (an old hand-edited blob) rides in the advanced section and its input stays
    Default — the next save forces it to resolve, so the structured view never silently drops
    a stored value."""
    stored = stored_params(row)
    values = {k: _param_input_text(v) for k, v in stored.items()
              if k in KNOWN_PARAM_FIELDS and _is_param_scalar(v)}
    extras = {k: v for k, v in stored.items() if k not in values}
    chips = [f"{k} {_param_input_text(v)}" if _is_param_scalar(v)
             else f"{k} {json.dumps(v, separators=(',', ':'))}" for k, v in stored.items()]
    return {
        "row": row,
        "values": values,
        "extra_json": json.dumps(extras) if extras else "",
        "summary": " · ".join(chips),  # no stored defaults -> empty summary -> no chip (#170)
        "has_defaults": bool(stored),
    }


@router.post("/model-params/{row_id}")
async def model_params_update(
    request: Request,
    row_id: int,
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    if user is None:
        return RedirectResponse("/login", status_code=303)
    # #258: Starlette buffers a form — including any file field — with no limit, and this route only
    # reads a handful of fields. Refuse an oversized submission before the form is read, the same way
    # the proxy refuses a body (§7).
    if announced_body_too_large(request):
        return await _redirect(
            request, "/model-params", category="error",
            message=f"Submission exceeds the {human_body_limit(MAX_ADMIN_BODY_BYTES)} form limit.",
        )
    form = await request.form()
    validate_csrf(request, str(form.get("csrf_token") or ""))
    found = await _visible_model_row(db, user, row_id)
    if found is None:
        return await _redirect(request, "/model-params", category="error",
                               message="Model row not found.")
    row, srv = found
    known_raw = {key: str(form.get(f"f_{key}") or "") for key in KNOWN_PARAM_FIELDS}
    before = stored_params(row)
    try:
        row.params_json = build_params(known_raw, str(form.get("params_extra") or ""))
    except ParamsError as exc:
        return await _redirect(request, "/model-params", category="error", message=str(exc))
    db.add(row)
    await db.commit()
    # The owner's own save records nothing; an administrator's does (#243 D), so the server card can
    # say who retuned a model's defaults.
    await record_edit(
        db, srv, user,
        describe_param_changes(before, stored_params(row), model=row.model_id),
        source=EDIT_SOURCE_WEB,
    )
    return await _redirect(request, "/model-params", category="success",
                           message=f"Params updated for {srv.name} · {row.model_id}.")


@router.post("/model-params/{row_id}/copy")
async def model_params_copy(
    request: Request,
    row_id: int,
    copy_from: int = Form(...),
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """Copy another visible model's stored params into this row — the easy-copy affordance
    the picker list on each server's group feeds. ``copy_from`` is that source row's numeric id,
    not a model name, and it must be a row this viewer can see as well. The stored text moves
    verbatim, so a source that keeps no defaults clears this row's; copying a row onto itself is
    refused with an error flash.
    """
    if user is None:
        return RedirectResponse("/login", status_code=303)
    validate_csrf(request, csrf_token)
    found = await _visible_model_row(db, user, row_id)
    if found is None:
        return await _redirect(request, "/model-params", category="error",
                               message="Model row not found.")
    row, srv = found
    source = await _visible_model_row(db, user, copy_from)
    if source is None:
        return await _redirect(request, "/model-params", category="error",
                               message="Copy source not found.")
    if source[0].id == row.id:
        return await _redirect(request, "/model-params", category="error",
                               message="Pick a different model to copy from.")
    before = stored_params(row)
    row.params_json = source[0].params_json
    db.add(row)
    await db.commit()
    # Recorded against the *target's* server: its owner is the one whose model was overwritten, even
    # when the source came from a machine the caller does own (#243 D).
    await record_edit(
        db, srv, user,
        describe_param_changes(before, stored_params(row), model=row.model_id),
        source=EDIT_SOURCE_WEB,
        action=f"copied the defaults of '{source[0].model_id}' on '{source[1].name}' onto "
               f"model '{row.model_id}'",
    )
    return await _redirect(request, "/model-params", category="success",
                           message=f"Copied params from {source[1].name} · {source[0].model_id}.")


@router.post("/model-params/{row_id}/apply")
async def model_params_apply(
    request: Request,
    row_id: int,
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """Write this row's stored params into every other non-tombstoned model on the same server.
    The blob is written as it stands, so a row that stores nothing overwrites every other model on
    that server with an empty object — that is how defaults are cleared fleet-wide, and it is why the
    button is not a no-op on an unfilled form. Models the server's availability mode blocks still
    receive it. The success flash reports how many rows were written.
    """
    if user is None:
        return RedirectResponse("/login", status_code=303)
    validate_csrf(request, csrf_token)
    found = await _visible_model_row(db, user, row_id)
    if found is None:
        return await _redirect(request, "/model-params", category="error",
                               message="Model row not found.")
    row, srv = found
    others = (await db.exec(
        select(ServerModel).where(
            ServerModel.server_id == srv.id,
            ServerModel.id != row.id,
            ServerModel.deleted_at.is_(None),
        )
    )).all()
    moved: list[str] = []
    for other in others:
        before = stored_params(other)
        other.params_json = row.params_json
        db.add(other)
        if before != stored_params(other):
            moved.append(other.model_id)
    await db.commit()
    # Applying across a server overwrites every other model's defaults on someone's machine at once,
    # so an administrator doing it to a foreign server is recorded (#243 D). Nothing moved, nothing
    # is recorded.
    await record_edit(db, srv, user, params_applied_summary(row.model_id, moved), source=EDIT_SOURCE_WEB)
    return await _redirect(request, "/model-params", category="success",
                           message=f"Applied these params to {len(others)} other model(s) "
                                   f"on {srv.name}.")


# --------------------------------------------------------------------------- model browser (§6.5)
# One sentence, so the inventory's reason cell and the note above it cannot drift (#238's answer).
_PREVIEW_ACCESS_REASON = (
    "not requestable by this account — the sharing that decides it is on the Servers page"
)


def _unrequestable_reasons(
    server: Server, row: ServerModel, door: str, *, routable: set[int], preview: bool,
    inactive_owners: set[int],
) -> list[str]:
    """Why this row is not requestable at ``door``, in the order the router would refuse it (#238).

    Each entry is a rule the wire already enforces, restated for the fleet view rather than invented:
    the question an operator brings to *All known rows* is "why can't I request this one", and the
    answer is nearly always one of these facts. A row is never silently dropped there, so the reason
    is the whole point of the column. ``routable`` is the set of servers a request from this account
    could actually reach — the inventory deliberately shows servers outside it, which is why access
    needs naming here rather than being enforced by the query.

    ``inactive_owners`` is #292's gate restated: a server whose owner's account is deactivated is
    excluded by the account, not by its sharing, so naming the account is the true reason and naming
    the share rule would be a lie — the server may well be shared with this very account. When the
    owner is inactive the access reason is therefore skipped: the row is unreachable for everybody,
    and "not shared with you" reads like something the viewer could fix.

    ``preview`` is the admin viewing-as case (#238's answer): the page states that an id is or is not
    requestable for that account, and stops there. A share scope or a grantee list is not restated
    here, because the Servers page already shows both for a server the caller does not own (#141 lets
    an admin narrow that sharing, which is why they can see it); repeating it on a model listing is
    what made the preview read like a sharing report rather than a diagnostic.
    """
    reasons: list[str] = []
    owner_active = server.owner_id not in inactive_owners
    if row.deleted_at is not None:
        reasons.append("the engine no longer advertises it (#88)")
    if not owner_active:
        reasons.append("its owner's account is deactivated, so nothing routes to it (#292)")
    if server.id not in routable and owner_active:
        reasons.append(_PREVIEW_ACCESS_REASON if preview else "not shared with this account")
    if not server.enabled:
        reasons.append("switched off by its operator (#33)")
    elif not is_live(server, owner_active=owner_active):
        reasons.append("offline right now, so there is no route to it")
    if door not in parse_protocols(server.protocols_json):
        # #239: an empty probe result is *unknown*, not "OpenAI only", so it is reported as such —
        # routing still sends such a server OpenAI traffic, which is why it is requestable there.
        spoken = ", ".join(sorted(stored_protocols(server.protocols_json))) or "no protocol probe yet"
        other = "Anthropic Messages" if door == OPENAI else "OpenAI"
        reasons.append(f"reachable only over the {other} door; this server reports {spoken}")
    if not model_is_available(server, row.model_id):
        reasons.append("hidden by the model access control on this server (#99)")
    return reasons


async def _inventory_servers(db: AsyncSession, identity: User, *, privacy: bool) -> list[Server]:
    """Every server this account may see at all, reachable or not — the fleet view's scope (#238).

    The routing rule is deliberately *not* used for this: it drops the servers a request cannot reach,
    and the inventory exists to show those rows and say why. So the scope is the Servers page's own
    rule — an operator's whole fleet, a normal account's own servers plus what is shared to it — with
    tombstoned servers left out (their models stay on the Servers page, not here). ``privacy`` narrows
    to servers this account owns, exactly as a privacy-mode key does.
    """
    stmt = select(Server).where(Server.deleted_at.is_(None)).order_by(Server.id)
    if not identity.is_admin:
        granted = (
            select(ServerUser.server_id)
            .where(ServerUser.server_id == Server.id, ServerUser.user_id == identity.id)
            .exists()
        )
        stmt = stmt.where(or_(
            Server.owner_id == identity.id,
            Server.share_scope == ShareScope.all,
            granted,
        ))
    servers = list((await db.exec(stmt)).all())
    if privacy:
        servers = [s for s in servers if s.owner_id == identity.id]
    return servers


@router.get("/models")
async def models_page(
    request: Request,
    view: str = Query("key"),
    protocol: str = Query(OPENAI),
    as_user: str = Query(""),
    privacy: bool = Query(False),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """Model Browser — two questions over one catalog (#238).

    ``view=key`` (the default) answers *which ids can this caller paste into a client right now*. It
    walks the same read as the client wire's ``GET /v1/models`` (``proxy/advertised.py``), for the
    selected door and identity, so the list **is** that listing: a tombstoned row (#88), a model its
    server's availability mode hides (#99) and a model on a server that does not speak the selected
    door (#192) are absent here exactly as they are absent on the wire. The page used to be a wider
    read than the wire — that gap is this ticket, and a test compares the two id sets.

    ``view=all`` answers the other question, *what does the fleet have*: every model row on every
    server this account may see at all — offline or switched-off servers included, tombstoned rows
    included, and for an operator a server that is not shared with them — each non-requestable row
    labelled with its reason instead of vanishing. Speeds, bare ids and profile ids are answers to the
    first question, so this view does not carry them.

    Filters: ``protocol`` picks the door, OpenAI by default — the same rule the wire applies from the
    ``anthropic-version`` header, so the Messages view lists concrete engine models only and omits
    virtual profiles (#163). ``privacy`` previews the identity as a privacy-mode key: that flag is the
    only thing that ever distinguishes a key from its owner, because sharing and profile access are
    per user and never per key. ``as_user`` renders another account's view, for an admin only; it is a
    read-only diagnostic that changes no share state (#141, #243), and a non-admin passing it is
    ignored. In that preview mode the page answers *is this id requestable for that account* and stops
    there: a row's reason names no share scope and no grantee, because the Servers page already shows
    both for a foreign server (#238's answer).
    """
    if user is None:
        return RedirectResponse("/login", status_code=303)
    door = ANTHROPIC if protocol == ANTHROPIC else OPENAI
    show_all = view == "all"

    identity = user
    notice: str | None = None
    wanted = as_user.strip()
    if wanted and user.is_admin:
        found = (await db.exec(select(User).where(User.username == wanted))).first()
        if found is None or found.deleted_at is not None:
            notice = f"No active account named \"{wanted}\" — showing your own view instead."
        else:
            identity = found

    principal = KeyPrincipal(
        key_id=0, user_id=identity.id, priority=KeyPriority.medium,
        privacy_mode=privacy, is_admin=identity.is_admin,
    )
    # Key mode shows only what a request could reach, which is exactly what the wire lists. The fleet
    # view is the account's inventory instead — offline, switched-off and unshared servers included —
    # with the routable set kept beside it so a row's reason can name the access rule as well.
    live = await authorized_servers(db, principal)
    routable = {s.id for s in live}
    # #292: the fleet view has to name the account gate as a reason, and `routable` cannot carry it —
    # a parked server is outside that set for every viewer, owner included, so the reason would
    # otherwise read "not shared with this account" on the viewer's own machine.
    inactive_owners = await inactive_owner_ids(db)
    servers = (
        await _inventory_servers(db, identity, privacy=privacy)
        if show_all else servers_at_door(live, door)
    )
    server_by_id = {s.id: s for s in servers}

    concrete: list[dict] = []
    bare: list[dict] = []
    profiles: list[dict] = []
    fleet: list[dict] = []

    if show_all:
        rows = (
            await db.exec(
                select(ServerModel).where(ServerModel.server_id.in_(list(server_by_id)))
            )
        ).all() if server_by_id else []
        for sm in sorted(rows, key=lambda r: (server_by_id[r.server_id].name, r.model_id)):
            server = server_by_id[sm.server_id]
            reasons = _unrequestable_reasons(
                server, sm, door, routable=routable, preview=identity.id != user.id,
                inactive_owners=inactive_owners,
            )
            fleet.append({
                "public_id": public_id(server.name, sm.model_id),
                "server": server.name,
                "server_id": sm.server_id,
                "model_id": sm.model_id,
                "engine_type": server.engine_type,
                "capabilities_json": sm.capabilities_json,
                "capability_overlay_json": sm.capability_overlay_json,
                "status": sm.status.value,
                "context_length": sm.context_length,
                "requestable": not reasons,
                "reasons": reasons,
            })
    else:
        entries = await advertised_entries(db, servers_at_door(servers, door), identity.id, door)
        for entry in entries:
            if entry.is_profile:
                profiles.append({
                    "public_id": entry.public_id,
                    "owner": entry.owner,
                    "strategy": entry.strategy,
                    "own": entry.owner == identity.username,
                })
                continue
            host = server_by_id.get(entry.server_id) if entry.server_id is not None else None
            if host is None:  # defensive: entries are built from this server set
                continue
            row = entry.rows[0]  # a concrete entry always carries exactly its own row (#238)
            concrete.append({
                "public_id": entry.public_id,
                "server": host.name,
                "server_id": host.id,
                "model_id": entry.model_id,
                # #engine: the hosting server's detected family + this model's capability flags.
                "engine_type": host.engine_type,
                "capabilities_json": row.capabilities_json,
                # #64: the operator's declared tags and each door's observation, shown apart from
                # the engine's answer above — they outrank it, and a declared `false` is why a
                # request needing that flag is refused rather than routed.
                "capability_overlay_json": row.capability_overlay_json,
                "status": row.status.value,
                "context_length": row.context_length,
            })
        concrete.sort(key=lambda c: c["public_id"])

        # Bare engine ids (#34): the model id without the `server/` prefix. The same bare id hosted by
        # several authorized servers is grouped into one row listing every server that offers it, so a
        # repeated id is not duplicated. Virtual profiles are excluded — this is concrete engine ids
        # only. A bare id is itself requestable: resolve_candidates_full matches it against concrete
        # models across the viewer's authorized servers (and lets the router choose among them).
        bare_map: dict[str, list[str]] = {}
        for c in concrete:
            if c["model_id"]:
                bare_map.setdefault(str(c["model_id"]), []).append(str(c["server"]))
        bare = [
            {"model_id": mid, "servers": sorted(set(names))}
            for mid, names in bare_map.items()
        ]
        bare.sort(key=lambda b: str(b["model_id"]))
        profiles.sort(key=lambda p: str(p["public_id"]))

    # #202: average tokens/sec for each concrete model on its own server, and for each bare id
    # across the servers offering it — the page used to have no speed columns at all.
    model_speeds, model_speeds_bare, speed_report = await _speed_maps(db, user)
    return render(request, "models.html", user=user, concrete=concrete, bare=bare, profiles=profiles,
                  fleet=fleet, view="all" if show_all else "key", protocol=door,
                  as_user=wanted, privacy=privacy, notice=notice,
                  identity_label=identity.username, viewing_as_other=identity.id != user.id,
                  model_speeds=model_speeds, model_speeds_bare=model_speeds_bare,
                  speed_hours=_SPEED_WINDOW_HOURS, speed_min_samples=speed_report["min_samples"],
                  speed_min_text_tokens=speed_report["min_text_tokens"])


# --------------------------------------------------------------------------- settings (§10.1, §6.2)
# Settings surfaced as a dedicated "Tunnel command & deployment" card, with help text.
# `allow_private_engine_urls` used to sit here: it is an admission question about what this router
# may dial, so #279 moved it to the Security posture card beside the other two posture keys.
_DEPLOYMENT_SETTINGS: dict[str, str] = {
    "agent_container_name": "Base container name in the generated agent command. The server's name and its unique id are appended to it, so two servers sharing a friendly name still get different names, and characters docker would not accept in a container name are replaced with dashes.",
    "agent_image": "Docker image the tunnel agent runs (docker run … <image>).",
    "public_url": "This router's public address, used for two generated things: the wss://…/tunnel URL a tunnel agent dials back to, and the base URL the copy-paste client snippets tell a client to call. Leave blank to use the address you browsed the page as; a local address is used when there is no request to read it from.",
}

# Security posture (#279): three keys whose value decides what this router accepts from a client or
# agrees to dial out to, rather than how hard it works. They get their own card because the answer to
# "may I move this?" differs here — changing one on this page is your decision about this box, while
# importing someone else's config document is not permission, so that path refuses a loosening
# unless the call acknowledges it. The card's own paragraph carries the rule once, so each tooltip
# below stays about what its knob does.
_POSTURE_SETTINGS: dict[str, str] = {
    # The wording is #277's — the revocation half is this key's own story, not a caveat to repeat on
    # the other two posture tooltips, whose card prose already carries the posture rule.
    "allow_private_engine_urls": "Allow a direct-mode server's engine URL to point at a private or loopback address. On by default, because this router exists to dial your own engines. Turning it off is a revocation as well as a rule about what may be saved (#277): URLs already stored that aim at a private or loopback address leave routing at once, each one logged and notified, and none of them can be switched back on by hand while this is off. Turning it back on puts exactly those servers back and nothing else — a server you or its owner had switched off stays off, because putting a machine back is its owner's decision (#194). Addresses that are never a legitimate engine target, such as a cloud instance's metadata address, are refused either way.",
    "cookie_secure": "Mark session/CSRF cookies as Secure. Turn on when the router is served over HTTPS so cookies are never sent over plain HTTP.",
    "trust_forwarded_for": "Read the client address from the leftmost X-Forwarded-For header instead of the direct TCP peer. Enable only behind a trusted reverse proxy, or clients can forge it. The address this decides is what the client IP allow list and the sign-in and sign-up caps are keyed on.",
}

# Account signup gate, surfaced as its own card so it is easy to find.
_ACCOUNT_SETTINGS: dict[str, str] = {
    "allow_public_signup": "Allow visitors to submit a signup request with no invite code (it still needs admin approval on the Users page). Turn off to require a valid invite code, which pre-approves the account (created immediately).",
    "signup_auto_approve": "When public signup is open, create the account immediately instead of holding it for admin approval. Off by default, so a new account waits for an admin to approve it on the Users page. Invite codes always pre-approve regardless of this setting.",
}

# Branding (#45), surfaced as its own card: the instance name shown before the project name on
# the header and the public landing page. The project repository link is the fixed REPO_URL
# constant (#73), so it is intentionally not editable here.
_BRANDING_SETTINGS: dict[str, str] = {
    "server_name": "Your instance name. Shown before the project name in the header and on the public landing page, so you can brand the server as your own. Leave blank to show just “LLM Router”.",
}

# Vulnerability disclosure (#281), its own card for the same reason branding has one: the field is a
# statement the instance makes in public, and the decision inside it — publish an address, or publish a
# URL to a form anybody can reach — is not a formatting choice. The card's prose carries that tradeoff
# once, so the tooltip below carries only what the save itself enforces.
_DISCLOSURE_SETTINGS: dict[str, str] = {
    "security_contact": "The contact line `/.well-known/security.txt` publishes, in the form RFC 8252 allows: `mailto:you@example.com`, or an `https://` URL for a disclosure form or page. Anything else is refused when you save it, and blank takes the file down to a 404. Runtime-editable because the person who reads a disclosure mailbox changes more often than the deployment does.",
}

# Routing & system settings (#76): a short description for each knob the routing cards own
# (`_ROUTING_GROUPS` below). Surfaced in the settings table as a tooltip behind a small "?" badge.
_ROUTING_HELP: dict[str, str] = {
    "log_level": "Python logging level for the router process (DEBUG, INFO, WARNING, ERROR, CRITICAL). Applies to newly written log lines.",
    # The slow-response guard (#221) sits beside the verbosity knob: both are about what the router
    # says out loud about itself, and neither is about inference.
    "slow_response_log_ms": "Log a warning when a response's first byte takes at least this many milliseconds. Covers the admin pages, the admin REST API, static files and the health endpoints — deliberately not inference, where the request log already records every duration and a slow first byte is the engine working. 0 turns the guard off.",
    "queue_global_depth": "Maximum requests the router holds in its queue across all servers at once, whichever server each one is waiting on. Past that many, a new request is refused instead of queued. The per-server factor below bounds each server's own share.",
    "queue_per_server_factor": "How many requests may wait on one server: its queue limit is this many times the server's own slot count. A server whose queue reaches that limit counts as saturated, and the next request for it is refused rather than queued.",
    "queue_wait_timeout_s": "How long a request may sit in a server's queue waiting for a free slot before the router gives up and answers a queue-timeout error. The wait is for a slot on the server already chosen: when it expires the router does not try another one.",
    "family_affinity_max_wait_s": "On a single-model server, how long a waiting request of another model family (chat versus embedding) may be passed over while the router keeps serving the family it last served. An engine that reloads on every family switch pays one reload per alternation, so draining one family at a time avoids reloads; the bound is what stops one family monopolising the engine. 0 disables the preference.",
    "cancel_queued_on_disconnect": "Drop a request from a server's queue as soon as its client disconnects, so the queue slot and any warm-up effort go to clients still waiting. Such a request is logged as 499 client_cancelled and no engine is ever asked to answer it. A request that already got its slot runs to the end — this covers only the waiting phase. Turn off to route exactly as before #169.",
    "client_disconnect_poll_s": "How often, in seconds, a queued request checks whether its client is still connected. It polls because ASGI delivers the disconnect message only to the code reading that connection, and nobody is reading it while the request waits. A change here applies to requests already waiting.",
    "pin_ttl_s": "How long a client key's requests for one model id keep going back to the server that served them, so that server's cache stays warm. Each request restarts the countdown; a pin survives a restart and is dropped at once if the server goes offline. It is a preference, not a guarantee: a pinned server whose model is no longer ready, that is out of free slots, or that already has others queued, is not jumped ahead of an idle one.",
    "conv_telemetry_enabled": "Conversation identity telemetry (#165): the router fingerprints each chat request's message chain and records in the request log which conversation it continues, its turn number and its size. This is measurement for conversation-aware scheduling, and nothing in routing reads it. Off means nothing is hashed and those request-log columns stay empty rather than showing a zero.",
    "conv_block_chars": "Conversation telemetry (#165): roughly how many message characters make one fingerprint block. Blocks are cut at message boundaries and stand in for the cached prefix a later request could reuse, so a smaller value spots shared prefixes more finely and a larger one keeps the recorded tree smaller.",
    "conv_ttl_s": "Conversation telemetry (#165): how long an unseen conversation stays resumable. After this idle window a returning conversation is identified as new — matching physical reality, since its engine cache has almost certainly been evicted by then.",
    "conv_shadow_enabled": "Residency scheduling shadow mode (#165). On, the router asks at each dispatch whether letting this request take a slot would interrupt a conversation whose cached prefix is expensive to rebuild, and records the answer in the request log: how long a protection window would have held the engine, and how much re-prefilling it would have saved. Nothing is delayed and nothing is reordered — the point is to compare that answer with the queue waits that really happened and decide, server by server, whether enforcement would pay. Off means no residency reasoning happens at all and those request-log columns stay empty.",
    "conv_residency_floor_chars": "Residency scheduling (#165): the conversation size, in fingerprint characters, at which holding its engine cache starts to pay. A conversation below the floor costs little to re-prefill, so requests keep interleaving fairly; only conversations at or above it would be given a protection window. The thrash report's calibration sweep is the measurement that tells you where this floor belongs for a given server.",
    "conv_residency_window_s": "Residency scheduling (#165): how long a protected conversation keeps its engine before the held batch drains. The horizon is this base plus one turn cost per missing turn, capped by the hold ceiling below, so a protected conversation gets its prefix back and nobody can starve.",
    "conv_residency_deficit_turns": "Residency scheduling (#165): how many turns of the protected conversation's missing prefix are added to its hold horizon, in turn costs. Larger values give a resumed conversation longer to make its cache pay for itself; smaller values release the engine sooner.",
    "conv_residency_hold_cap_s": "Residency scheduling (#165): the ceiling on any single protection hold, which is also the starvation floor — no waiting request can be held behind a residency window longer than this, however big the protected conversation is.",
    "conv_prefill_ms_per_kchar": "Residency scheduling (#165): how many milliseconds a cold prefill takes per 1,000 fingerprint characters, used to price a lost prefix against the wait a protection window adds. Calibrate it from the thrash report's measured cold-prefill rate for your engines.",
    "keepalive_interval_s": "How often the router pings each tunnel WebSocket to detect dead connections quickly.",
    "rate_limit_per_key_per_min": "Optional cap on each client key's request rate, counted as a token bucket that refills to this many requests per minute. 0 turns the limit off. A key past the cap is answered 429 + Retry-After. The check runs where the key is authenticated, so it covers every inference endpoint, and it counts per router process.",
    "rate_limit_per_ip_unauth_per_min": "Per-source-address cap on requests that carry no API key, or a key that does not resolve (#212). The address is charged before the database lookup a bad credential triggers, and gets the request back when a key turns out to be valid — so a working key is never throttled for the address it arrives from, while guessing and keyless flooding cost something. 0 turns it off; the default is deliberately generous so only a flood is capped. A capped address is answered 429 + Retry-After. Counted per router process, and the address follows the existing trust rule: X-Forwarded-For is believed only when `trust_forwarded_for` is on.",
    "rate_limit_per_ip_per_min": "Optional cap on requests from one source address once the key has authenticated. Off by default, because one address is frequently a whole office behind a NAT or a single proxy exit and everyone there shares the bucket. While it is off, an address using many keys is limited only by each key's own bucket. Checked after the per-key cap, so a legitimate client's rejection still names its key's limit. 0 turns it off; counted per router process.",
    # #270: a realtime socket is not a request. The rate limit above charges one token per handshake,
    # so a key can keep opening sessions that stay open; these two cap how many sessions exist at once
    # instead, and the third bounds what a session may bank while its turn is running.
    "realtime_max_sessions_per_key": "How many realtime sockets one client key may hold open at once. A realtime session is not a request: an idle one asks for nothing, but the router carries its task and buffers until the client closes it, and every turn it later asks for takes a slot on a real server for its whole duration. The request rate limit does not cover this — it charges one token per handshake, so a key limited to 4 requests/minute could still open 4 new sessions every minute forever. A socket past this cap is refused before the upgrade is accepted, with 429 `realtime_session_limit_exceeded`, which is a different code from the rate-limit refusal so a client can tell the two apart. 0 turns it off; counted per router process.",
    "realtime_max_sessions_per_ip": "The same cap applied per source address. Off by default, for the reason the authenticated request cap is off: one address is often a whole office behind one exit. Turning it on is what bounds idle sockets accumulated by many keys that share a NAT — the per-key cap alone does not. Refused with the same 429 and code; counted per router process.",
    "realtime_max_queued_events": "How many events one realtime session may bank while its current turn is still running. Turns run one at a time, so frames sent during a turn wait — and each one waiting is a later engine request that will take a queue slot and be billed to that key. The WebSocket's own flow control bounds the bytes of what waits, never the count, so this is the count. A session that floods itself is answered with an `error` event and its excess frame dropped; the accepted events still run, and the session keeps serving. Generous by design: the point is a stated bound the client can read, not a throttle.",
    # #208: keyless access is an admission decision, so it sits beside the admission limits — and the
    # refusal below is why: the cap two rows up is what makes this knob safe to turn on at all.
    "allow_anonymous_access": "Serve inference requests that carry no API key. Off by default, and turning it on is refused while the unauthenticated address limit below is 0 — keyless traffic that no bucket bounds is exactly what this must never create. When on, a keyless request reaches only servers whose sharing is set to everyone: another account runs invisible to it, its own specifically shared servers stay private, and a virtual profile cannot be requested without an account. Such a request queues behind every request that carries a key, whatever the client tries to claim in its priority header, so it is the first traffic to time out when a server is saturated. Both doors accept it, and the realtime session does not: one keyless session would hold a server slot for minutes. Its request rows carry no key and no account, so the Requests page reads them as anonymous rather than as an unnamed account.",
    "health_check_interval_s": "How often the router probes each server's GET /v1/models to check it is alive.",
    "health_failure_threshold": "Consecutive failed health probes before a server is marked degraded and excluded from routing until it recovers.",
    "warm_guard_enabled": "On a single-model server, hold the first request for a model until the engine has it loaded: read the engine's own load state where it publishes one, otherwise send a tiny warm-up request first. Client traffic never lands in the window where the engine rejects everything, so a model still warming is refused with 503 model_warming + Retry-After instead of reaching those instant errors. Turn off to route exactly as before #103.",
    "warm_state_cache_s": "How fresh a native engine load-state read (LM Studio, Ollama) may be when the warm guard consults it — and how often a waiting request re-polls a model reported as loading.",
    "warm_valid_s": "How long a model proven warm (native state, warm-up probe, or a served request) is trusted before the warm guard re-checks. On a single-model server, serving a different model ends this immediately.",
    "warm_probe_timeout_s": "Maximum seconds an internal 1-token warm-up probe waits for an engine to load the model and answer.",
    "warm_probe_wait_s": "A single-model engine has one model-swap window shared by all its models, so only one warm-up probe may run per engine at a time. A request whose model wants a probe while another model is mid-warmup waits behind it up to this long and then reconsiders; a request that waits the window out gets 503 model_warming + Retry-After with no engine attempt #180.",
    "warm_wait_timeout_s": "How long the router waits out a model the engine itself reports as loading before skipping that server and answering 503 model_warming.",
    "warm_cooldown_s": "After a failed warm-up probe, how long requests skip that server instead of probing again — bounding how often a struggling engine is touched.",
    "warm_busy_cooldown_s": "A warm-up probe refused within warm_instant_failure_ms carries the model-swap signature: the engine is mid-swap, not broken. Skip that server only this long before probing again; probe failures that took real time still use warm_cooldown_s #181.",
    "warm_instant_failure_ms": "A 5xx that comes back from a single-model engine faster than this is read as the model-swap signature, not a broken engine. On a warm-up probe it takes the shorter busy cooldown; on a served request it drops that model's warm verdict, so the next arrival is re-checked before real traffic goes out.",
    "failover_backoff_s": "Pause before transparently retrying the next server after an upstream 5xx or connection failure, so failover never hammers an engine that is mid-swap or wedged. 0 disables the pause.",
    "request_log_retention_days": "How many days of request logs and server metrics to keep before the retention job prunes older rows.",
    "retention_interval_s": "How often the retention job runs to prune old request logs, metrics, and expired routing state.",
    "upstream_connect_timeout": "Maximum seconds to open a connection to an upstream engine before giving up.",
    "upstream_read_timeout": "Maximum seconds to wait for data from an upstream engine once connected. Raise for slow or very large generations.",
    "max_request_body_bytes": "Largest request body accepted. Checked against Content-Length before buffering, so an oversized request is rejected with 413 instead of read into memory. A request that arrives with no client key is held to the tighter `anonymous_max_request_body_bytes` instead (#208); raising that one past this limit loosens nothing, because this limit still binds.",
    "anonymous_max_request_body_bytes": "Largest request body accepted from a caller with no client key (#208). Applies only while keyless access is on, and only where it is smaller than `max_request_body_bytes`, which still binds. Checked against Content-Length before the body is buffered and refused with 413 before routing, queue admission or any engine call, so an oversized keyless upload costs the fleet nothing. The smallest value is 1 MB, roughly a quarter of a million characters of prompt, because the per-address bucket for keyless traffic limits how often a client may ask and never how large one ask is; a request carrying a key is held to `max_request_body_bytes`.",
    "score_w_tps": "How much a server's throughput (tokens/sec) moves its routing score; higher favours faster servers. Factors are compared only between the servers competing for this request, so the weights are relative and need not sum to 1, and a factor nothing has measured scores neutral. A warm model still beats a cold one whatever the weights say.",
    "score_w_lat": "How much a server's recent latency moves its routing score; lower latency scores better. Same relative scale as the other weights, and neutral when latency has not been measured yet or only one server is competing.",
    "score_w_err": "How much a server's recent error rate is held against its routing score; higher penalises flaky servers more. The rate covers the last hour, a server's own refusal of a bad request does not count against it, and a server with nothing recorded yet counts as error-free.",
    "score_w_load": "How much a server's free capacity moves its routing score; higher sends more requests to servers with slots open. On a single-model server that is busy with a different model, its free slots cannot take this request, so it is scored as fully loaded.",
    "score_w_node": "How much a server's node type moves its routing score, and what it favours depends on who is asking: a high-priority key prefers fast hardware and avoids slow nodes, a low-priority key prefers slow nodes that still have slots free, and a medium key gives node type no weight. Raising this weight makes whichever preference applies stronger.",
    "node_fast_tps_threshold": "Used only for a server whose node type is auto: its EWMA throughput (tokens/sec) at or above this reads as a fast node, below it as a slow one. Pick the type explicitly on the server and this threshold is ignored.",
    "response_state_ttl_s": "How long Responses-API sticky-routing state is kept, so follow-up calls in a conversation return to the same server.",
    # `cookie_secure` and `trust_forwarded_for` moved out of this table into the Security posture
    # card's `_POSTURE_SETTINGS` (#279), so their prose lives there now.
    # Failed-sign-in guard (#244): the panel is the control plane, so these four knobs are the
    # only thing between an attacker and a guessed password.
    "login_fail_threshold": "How many failed sign-ins against one username, inside the window below, start slowing further attempts down. Guessing names that are not accounts is counted the same way. A correct sign-in clears the count, so mistyping a password twice costs nothing.",
    "login_fail_window_s": "How far back failed sign-ins are counted. Older failures drop out of the window, so a penalty that has aged out simply disappears — this guard slows a guessing run and never becomes a permanent lockout.",
    "login_backoff_max_s": "The longest one sign-in attempt can be held. Past the threshold the delay grows by a second per extra failure up to this cap. 0 turns the delay off; the per-address cap below still applies. Never a lockout: the wait is what an attacker pays, and the account behind it stays usable.",
    "login_ip_limit_per_min": "Sign-in attempts accepted per minute from one source address, across all usernames. Charged before the password is checked, because that check — a database read plus a password-hash verification — is the work being bounded. A correct sign-in gets its token back, so an office behind one NAT or one proxy exit is never punished. Excess is answered 429 with Retry-After. 0 turns it off. The address follows `trust_forwarded_for`.",
    "signup_ip_limit_per_min": "Sign-up submissions accepted per minute from one source address (#290). Sign-up needs no credential and can create account rows or approval requests, so it is bounded per address rather than per username — no identity exists yet. Charged before the form is validated, because what a submission costs is a mail-server lookup, a uniqueness query and a password hash. A successful sign-up gets its token back, so several applicants behind one office exit are not punished; only refusals cost. Excess is answered 429 with Retry-After — a wait, not a lockout. 0 turns it off, and the address follows `trust_forwarded_for` like the sign-in cap.",
}

# Notification framework (#110): bus semantics and the traffic-spike heuristic.
_NOTIFICATION_HELP: dict[str, str] = {
    "notify_enabled": "Master switch for the notification bus: server status flips, traffic spikes, and pending signups fan out to enabled providers. Off means no provider is called at all.",
    "notify_disabled_providers": "Providers to silence, comma-separated by name (built-in: 'log'). Any provider not listed is enabled; disabling one never affects the others.",
    "notify_check_interval_s": "How often the traffic-spike check looks for a surge. It does not hold notifications up: the delivery bus wakes on its own short cadence, so an event raised between checks is sent without waiting for this interval. Lowering it finds surges sooner and reads the request log more often.",
    "notify_rate_limit_per_min": "Storm guard: the most notification events the router delivers per minute across all providers together. 0 removes the cap. Events the cap drops are counted, so throttling is visible rather than silent.",
    "notify_spike_enabled": "Whether the router watches proxied request volume for surges and raises a traffic_spike notification event.",
    "notify_spike_window_s": "How long a window is, in seconds. The detector counts request-log rows in the trailing window and puts that count on a per-minute scale before comparing it with the mean of the earlier windows it has seen (#235), so widening the window makes the reading steadier without quietly making the absolute floor below softer.",
    "notify_spike_factor": "How many times higher than the baseline the current window's per-minute rate must be to count as a spike. The baseline is the mean of the last fifteen window rates this process has seen, so the first window after a restart can never spike.",
    "notify_spike_min_rpm": "Absolute floor: traffic must also reach at least this many requests per minute, measured over the configured window, so quiet instances never alert on '3× nothing'. The window's row count is divided by the window's length (#235), so a 300-second window still has to hit this rate rather than merely this many requests in five minutes.",
    "notify_spike_cooldown_s": "After a spike fires, how long the detector waits before it can raise the same alert again — a sustained surge notifies once, not every check.",
    "notify_status_enabled": "Whether server status changes (online/degraded/offline transitions) fan out to notification providers. Turn off to notify only about spikes and signups.",
    "notify_signup_enabled": "Whether user registrations awaiting admin approval fan out to notification providers.",
    "notify_login_storm_enabled": "Whether a run of failed sign-ins past the guard's threshold (#244) fans out to notification providers: one event per username per ten minutes, carrying the username and the count — never the password or the source address.",
    "notify_server_edit_enabled": "Whether an administrator changing a server owned by someone else (#243) notifies that owner: what was changed and who changed it. The durable record on the server's card is written either way, so switching this off hides the notice but never the history.",
    "notify_servers": "Server-name allowlist for server-scoped notifications, comma-separated; empty means every server. Events not tied to one server (traffic spikes, signups) always pass.",
    "notify_gotify_priority": "Priority (0 quiet .. 10 loud) attached to messages the Gotify provider sends. Gotify itself activates only when its env-only credentials LLM_ROUTER_NOTIFY_GOTIFY_URL and _TOKEN are set; each message carries event metadata so Gotify clients can filter per recipient.",
}

# Notifications card (#144): the notify_* knobs get their own section — plain-words checkboxes
# (a master switch plus one per event type) for the basics, a collapsed Advanced block for the
# tuning knobs. The four toggles post as checkbox inputs, sentinel-paired in settings.html: a
# hidden "false" precedes the box and starlette's form[key] yields the later value, so partial
# SSR posts keep skipping absent keys exactly as before and settings_update needs no change.
_NOTIFY_TOGGLES: dict[str, str] = {
    "notify_enabled": "All notifications (master switch)",
    "notify_status_enabled": "Server status changes (offline / back online)",
    "notify_spike_enabled": "Traffic spikes",
    "notify_signup_enabled": "New signups awaiting approval",
    "notify_login_storm_enabled": "Failed sign-in storms (#244 guard)",
    "notify_server_edit_enabled": "Admin edits of servers you do not own (#243)",
}
# #251 split this card the way the tier split every other group: the switches stay where the reader
# is already standing, the tuning constants go into the page-level Advanced card. The two text
# fields stay on the card because they answer "who gets told", which is setup rather than tuning —
# and because the numbers' departure empties the card's own nested collapse (#144), so the fields
# render on the card itself instead.
_NOTIFY_SETUP: tuple[str, ...] = ("notify_disabled_providers", "notify_servers")
_NOTIFY_TUNING: tuple[str, ...] = (
    "notify_check_interval_s",
    "notify_rate_limit_per_min",
    "notify_spike_window_s",
    "notify_spike_factor",
    "notify_spike_min_rpm",
    "notify_spike_cooldown_s",
    "notify_gotify_priority",
)
# The Notifications card's contribution to the Advanced tier: same shape as a routing group, so the
# numbers get a sub-heading and an explanation inside that card rather than floating among unrelated
# constants. Rendered first, because the Notifications card sits above the routing groups on the page.
_NOTIFY_TIER: tuple[str, str, str, tuple[str, ...]] = (
    "notifications",
    "Notifications",
    "How often the notification bus runs, how many events it may send a minute, what the spike "
    "detector calls a spike, and how loud Gotify makes each event. The switches and the two "
    "provider fields stay on the Notifications card — this is the tuning only (#251).",
    _NOTIFY_TUNING,
)
_NOTIFY_KEYS = frozenset(_NOTIFY_TOGGLES) | frozenset(_NOTIFY_SETUP) | frozenset(_NOTIFY_TUNING)

# Help text is looked up across every grouped card (and the routing/system table) so each field
# renders its description.
_SETTING_HELP: dict[str, str] = {
    **_ROUTING_HELP, **_BRANDING_SETTINGS, **_DISCLOSURE_SETTINGS, **_DEPLOYMENT_SETTINGS,
    **_ACCOUNT_SETTINGS, **_POSTURE_SETTINGS, **_NOTIFICATION_HELP,
    # The allow-list card has its own prose paragraph, so this only adds what that paragraph does
    # not say: the scope boundary that keeps a wrong entry from locking the operator out.
    "ip_allowlist": "Entries may be separated by lines, commas or spaces, and a bare address becomes a CIDR range covering only that host. Applies to /v1 only. Once the list has any entry, a request whose address the router cannot work out is refused rather than waved through.",
}

# Routing & system keys split into named cards (#205). One run-on table used to hold all 45
# ungrouped keys under a single "Routing & system" heading, so a knob could only be found by its
# snake_case key. Each group below becomes its own card on the page. The partition must claim every
# key that no dedicated card owns — tests/test_settings_page_labels.py asserts the two cover the
# registry exactly. A key in neither place still renders in the final "Other" card, so a newly
# registered setting can never be invisible on the page. It is a fail-safe, not a home: a default
# instance must leave it empty, so a knob nobody grouped is a gap to close (#236), not a resident.
#
# #251 splits each group at `_ADVANCED_KEYS` below: the keys left over keep the group's card on the
# default page, the demoted ones render inside one collapsed "Advanced" card, and a group whose
# every key is demoted moves there wholesale — heading and blurb included.
_ROUTING_GROUPS: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    (
        "logging", "Logging",
        "What the router writes about itself: how much detail its log lines carry, and when it says "
        "out loud that a response took too long to start (#221).",
        ("log_level", "slow_response_log_ms"),
    ),
    (
        "queueing", "Queueing & admission",
        "Who may be admitted without a credential (#208) and what such a request may send, how many "
        "requests the router holds, where they wait, and when it refuses instead of queueing — plus "
        "the realtime sockets and the turn backlog that hold a server slot without ever being a "
        "request (#270).",
        (
            "queue_global_depth", "queue_per_server_factor", "queue_wait_timeout_s",
            "allow_anonymous_access",
            "rate_limit_per_key_per_min", "rate_limit_per_ip_unauth_per_min",
            "anonymous_max_request_body_bytes",
            "rate_limit_per_ip_per_min", "family_affinity_max_wait_s",
            "cancel_queued_on_disconnect", "client_disconnect_poll_s",
            "realtime_max_sessions_per_key", "realtime_max_sessions_per_ip",
            "realtime_max_queued_events",
        ),
    ),
    (
        "conversation", "Conversation pinning & telemetry",
        "Keeps a multi-turn chat on one server, and measures conversations (#165) without routing on them.",
        ("pin_ttl_s", "conv_telemetry_enabled", "conv_block_chars", "conv_ttl_s"),
    ),
    (
        "residency", "Conversation residency",
        "What the #165 residency planner would have protected, recorded and never acted on: the hold each request would have caused and what that hold would have saved, delaying nothing. Needs conversation telemetry on.",
        (
            "conv_shadow_enabled", "conv_residency_floor_chars", "conv_residency_window_s",
            "conv_residency_deficit_turns", "conv_residency_hold_cap_s", "conv_prefill_ms_per_kchar",
        ),
    ),
    (
        "warm", "Warm-handoff guard",
        "Single-model engines: keep client traffic out of the model-swap window (#103, #180, #181).",
        (
            "warm_guard_enabled", "warm_state_cache_s", "warm_valid_s", "warm_probe_timeout_s",
            "warm_probe_wait_s", "warm_wait_timeout_s", "warm_cooldown_s",
            "warm_busy_cooldown_s", "warm_instant_failure_ms",
        ),
    ),
    (
        "health", "Health checks & failover",
        "How often servers are probed, when one is marked degraded, the failover pause, and tunnel keepalives.",
        (
            "health_check_interval_s", "health_failure_threshold", "failover_backoff_s",
            "keepalive_interval_s",
        ),
    ),
    (
        "upstream", "Upstream timeouts & request limits",
        "How long the router waits on an engine, the largest body it accepts, and how long resumable response state lives.",
        (
            "upstream_connect_timeout", "upstream_read_timeout", "max_request_body_bytes",
            "response_state_ttl_s",
        ),
    ),
    (
        "scoring", "Routing score weights",
        "How the router chooses between the servers that can serve one plain model id: warm model first, then a score weighted over the factors below, and what counts as a fast node. A virtual profile ranks its own pool by its strategy and ignores these weights.",
        (
            "score_w_tps", "score_w_lat", "score_w_err", "score_w_load", "score_w_node",
            "node_fast_tps_threshold",
        ),
    ),
    (
        "retention", "Request log retention",
        "How long request rows, metrics, and routing state are kept before the retention job prunes them.",
        ("request_log_retention_days", "retention_interval_s"),
    ),
    (
        "security", "Sign-in & sign-up guards",
        "What guessing a password or flooding the sign-up form costs (#244, #290): how many failures "
        "start slowing an account down, how long the delay runs, and what one source address may do "
        "a minute. The cookie flag and the client-address rule are on the Security posture card above "
        "(#279) — those three are posture, not throttling.",
        ("login_fail_threshold", "login_fail_window_s", "login_backoff_max_s",
         "login_ip_limit_per_min", "signup_ip_limit_per_min"),
    ),
)

# #251: the advanced tier — tuning constants with researched defaults rather than settings an
# operator tunes in their first week, several of which silently degrade routing if moved. They
# leave the *default page* and render inside one collapsed "Advanced" card at the bottom.
#
# Presentation only: every key below stays in `RUNTIME_SETTINGS`, stays runtime-editable with
# identical semantics, stays in the settings shape `openapi.json` publishes, and keeps its tooltip
# naming key and env (#205). Nothing here is env-only, and nothing is removed — a knob is hidden
# behind a control the reader can open, not deleted from the surface.
#
# Each key must also be claimed by a routing group above, or by the Notifications card's
# `_NOTIFY_TIER`, so a demoted key cannot fall through to the "Other" fail-safe
# (`tests/test_settings_advanced_tier.py` asserts both).
_ADVANCED_KEYS: frozenset[str] = frozenset({
    # The warm guard's timing model, all derived from soak runs (#103, #180, #181). Only the kill
    # switch `warm_guard_enabled` stays on the default page: turning the guard off must not need
    # the reader to expand anything.
    "warm_state_cache_s", "warm_valid_s", "warm_probe_timeout_s", "warm_probe_wait_s",
    "warm_wait_timeout_s", "warm_cooldown_s", "warm_busy_cooldown_s", "warm_instant_failure_ms",
    # Scoring internals: researched weights, and a wrong value quietly changes server selection.
    # Virtual profiles ignore them entirely, which is the other reason they are not first-week
    # knobs.
    "score_w_tps", "score_w_lat", "score_w_err", "score_w_load", "score_w_node",
    "node_fast_tps_threshold",
    # The residency planner is a shadow (#165 Phase 2b): it records what it would have protected
    # and never acts, so its pricing constants and its kill switch are internals. Its card moves
    # wholesale, blurb included, because that blurb is what explains the numbers.
    "conv_shadow_enabled", "conv_residency_floor_chars", "conv_residency_window_s",
    "conv_residency_deficit_turns", "conv_residency_hold_cap_s", "conv_prefill_ms_per_kchar",
    # Conversation identity internals: the canonical-block size and the idle expiry of an
    # instrumented chain. `pin_ttl_s` and `conv_telemetry_enabled` stay visible.
    "conv_block_chars", "conv_ttl_s",
    # Admission details below the ones that answer "my users are getting 503s": family-affinity
    # wait and the disconnect poll rate. Queue depth, factor, timeout, rate limits and
    # `cancel_queued_on_disconnect` stay on the default page.
    "family_affinity_max_wait_s", "client_disconnect_poll_s",
    # Failover's pause. Probe interval, failure threshold and tunnel keepalive stay: those are the
    # "why is my server marked degraded" knobs.
    "failover_backoff_s",
    # Engine wait times. Body-size limit and resumable-state TTL stay.
    "upstream_connect_timeout", "upstream_read_timeout",
    # The retention job's cadence. How long rows are kept is policy and stays visible.
    "retention_interval_s",
    # The slow-response log threshold (#221): the key this tier started with (#236).
    "slow_response_log_ms",
    # The notification bus's cadence, storm guard and spike thresholds (#251's answer). The master
    # switch and the event switches stay on the Notifications card, and so do `notify_disabled_providers`
    # and `notify_servers`: those two say who gets told, which is setup rather than tuning.
    "notify_check_interval_s", "notify_rate_limit_per_min", "notify_spike_window_s",
    "notify_spike_factor", "notify_spike_min_rpm", "notify_spike_cooldown_s",
    "notify_gotify_priority",
})


@router.get("/settings")
async def settings_page(
    request: Request,
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    if (resp := await _require_admin_page(request, user)) is not None:
        return resp
    settings = get_settings()
    defaults_map = defaults()
    overrides = await get_runtime_overrides()

    def _field(key: str) -> dict:
        typ, lo, hi = RUNTIME_SETTINGS[key]
        help_text = _SETTING_HELP.get(key)
        # #205: the tooltip opens with the identifier — the settings key and the env variable that
        # seeds it — so an operator can match the control to .env or an API payload. `title` is the
        # same content on one line for the no-JS path, where the native tooltip is the only one.
        tip_id = f"{key} · {env_var_name(key)}"
        return {
            "key": key, "label": SETTING_LABELS[key], "env": env_var_name(key),
            "type": typ.__name__,
            "value": getattr(settings, key),
            "default": defaults_map.get(key),
            "overridden": key in overrides,
            "lo": lo, "hi": hi,
            "help": help_text,
            "tip_id": tip_id,
            "title": f"{tip_id} — {help_text}" if help_text else tip_id,
        }

    branding = [_field(k) for k in _BRANDING_SETTINGS]
    disclosure = [_field(k) for k in _DISCLOSURE_SETTINGS]
    deployment = [_field(k) for k in _DEPLOYMENT_SETTINGS]
    account = [_field(k) for k in _ACCOUNT_SETTINGS]
    # #279: the posture card's controls carry the value this router treats as protected, read from
    # `POSTURE_SETTINGS` rather than restated here, so the page cannot drift from the rule the config
    # importer applies. `at_risk` is the same comparison the refusal makes, shown as a chip.
    posture = [{**_field(k), "hardened": POSTURE_SETTINGS[k],
                "at_risk": bool(getattr(settings, k)) != POSTURE_SETTINGS[k]}
               for k in _POSTURE_SETTINGS]
    # #205: one card per routing group. #251 splits each group at its advanced keys: what is left
    # keeps its card on the default page, and the demoted keys are collected into the Advanced card
    # in the same group order. A group whose every key is demoted moves wholesale — heading, blurb
    # and fields — because its blurb is what explains the constants inside it.
    groups: list[dict] = []
    advanced: list[dict] = []
    for name, title, blurb, keys in _ROUTING_GROUPS:
        plain = [k for k in keys if k not in _ADVANCED_KEYS]
        demoted = [k for k in keys if k in _ADVANCED_KEYS]
        if plain:
            groups.append({
                "name": name, "title": title, "blurb": blurb,
                "fields": [_field(k) for k in plain],
            })
        if demoted:
            advanced.append({
                "name": name, "title": title, "blurb": blurb if not plain else None,
                "fields": [_field(k) for k in demoted],
            })
    # Anything the cards and groups do not claim (a registry key added without a group) still has
    # to be editable, so it lands in a trailing "Other" card instead of vanishing from the page.
    claimed = {"ip_allowlist"} | set(_DEPLOYMENT_SETTINGS) | set(_DISCLOSURE_SETTINGS) | set(
        _ACCOUNT_SETTINGS
    ) | set(
        _BRANDING_SETTINGS
    ) | set(_POSTURE_SETTINGS) | _NOTIFY_KEYS | {k for _, _, _, keys in _ROUTING_GROUPS for k in keys}
    ungrouped = [_field(key) for key in RUNTIME_SETTINGS if key not in claimed]
    notify_toggles = [{**_field(key), "label": label} for key, label in _NOTIFY_TOGGLES.items()]
    notify_setup = [_field(key) for key in _NOTIFY_SETUP]
    # #251: the notification tuning constants join the same collapsed card, under their own
    # sub-heading. First in the list, because the Notifications card sits above the routing groups
    # on the page, so the tier reads in the same top-down order as the default page.
    notify_name, notify_title, notify_blurb, notify_tuning = _NOTIFY_TIER
    advanced.insert(0, {
        "name": notify_name, "title": notify_title, "blurb": notify_blurb,
        "fields": [_field(key) for key in notify_tuning],
    })
    # #247: the key distribution behind every stored engine credential. Counts only — the secrets
    # themselves are environment-only and are never rendered, echoed or edited here.
    engine_keys = {
        "active_key_id": active_key_id(),
        "rows": await key_usage(),
        "pending": await pending_count(),
    }
    # #247: the browser-session epoch, shown so the sign-out action's effect is visible. It is an
    # integer, not a credential, and rendering it leaks nothing.
    session_epoch = await current_epoch(db)
    return render(
        request, "settings.html", user=user,
        branding=branding, disclosure=disclosure, deployment=deployment, account=account,
        posture=posture,
        groups=groups,
        advanced=advanced, advanced_count=sum(len(a["fields"]) for a in advanced),
        ungrouped=ungrouped,
        notify_toggles=notify_toggles, notify_setup=notify_setup,
        ip_allowlist_field=_field("ip_allowlist"),
        allowlist=list(getattr(settings, "ip_allowlist", [])),
        engine_keys=engine_keys,
        session_epoch=session_epoch,
    )


@router.post("/settings")
async def settings_update(
    request: Request,
    user: User | None = Depends(get_current_user),
):
    # The CSRF token is read from the form rather than declared as a `Form(...)` parameter on purpose
    # (#258): a declared form parameter makes FastAPI parse — and therefore buffer — the body before
    # this handler runs, which would put the size check below the thing it exists to bound.
    if (resp := await _require_admin_page(request, user)) is not None:
        return resp
    if announced_body_too_large(request):
        return await _redirect(
            request, "/settings", category="error",
            message=f"Submission exceeds the {human_body_limit(MAX_ADMIN_BODY_BYTES)} form limit.",
        )
    form = await request.form()
    validate_csrf(request, str(form.get("csrf_token") or ""))
    # The page posts the cards that are visible, so the candidate keys are the whitelist intersected
    # with the form: `csrf_token` is not a setting, and a checkbox left off is absent and keeps its
    # value. `clear_when_default` is the page's own rule (#259's staging kept it): a value equal to the
    # env default drops the override so the field follows the environment again, as Reset does.
    values = {key: form[key] for key in RUNTIME_SETTINGS if key in form}
    # #277: turning the private-engine URL switch off is a revocation rather than a preference, so
    # the write reports which servers it moved. The report comes back through this list because the
    # guard runs inside the write and nothing else in this request knows it happened.
    # `_require_admin_page` above has already redirected anybody not signed in, so the fallback
    # exists for the type checker only: a settings write from this page always has a name.
    actor_name = user.username if user is not None else "an operator"
    guard_reports: list[Any] = []
    try:
        actions = await apply_runtime_settings(values, clear_when_default=True,
                                               actor_name=actor_name, guard_reports=guard_reports)
    except SettingPolicyError as exc:
        # #208: this refusal is about a *pair* of settings, so the flash has to say which two
        # and what to do — "Invalid value for allow_anonymous_access" would send an operator to the
        # wrong card. Nothing else on the page moved either (#259): the document is refused as a whole.
        return await _redirect(request, "/settings", category="error", message=str(exc))
    except (ValueError, TypeError) as exc:
        key = getattr(exc, "key", None)
        return await _redirect(
            request,
            "/settings",
            category="error",
            message=f"Invalid value for {key}." if key else "Invalid value.",
        )
    updated = sum(1 for action in actions.values() if action == "set")
    cleared = sum(1 for action in actions.values() if action == "cleared")
    parts = []
    if updated:
        parts.append(f"updated {updated} setting(s)")
    if cleared:
        parts.append(f"reset {cleared} to env default")
    message = "Saved: " + ", ".join(parts) if parts else "No changes."
    # #277: a switch move that stopped or restored machines is the half of this save an operator
    # cannot see on this page — the servers it names live on another one — so it is said in the
    # same flash rather than stacked under it as a second message.
    notice = guard_reports[0].notice() if guard_reports else None
    if notice:
        message = f"{message} {notice}"
    return await _redirect(request, "/settings", category="success", message=message)


@router.post("/settings/reset")
async def settings_reset(
    request: Request,
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
):
    if (resp := await _require_admin_page(request, user)) is not None:
        return resp
    validate_csrf(request, csrf_token)
    # #277: resetting everything resets the private-engine URL switch with it, and if the
    # environment forbids private engines the stored rows leave rotation as surely as if the
    # operator had typed `false` into the form.
    guard_reports: list[Any] = []
    await reset_runtime_settings(actor_name=user.username if user is not None else "an operator",
                                 guard_reports=guard_reports)
    message = "Settings reset to defaults."
    notice = guard_reports[0].notice() if guard_reports else None
    if notice:
        message = f"{message} {notice}"
    return await _redirect(request, "/settings", category="success", message=message)


@router.post("/settings/reset/{key}")
async def settings_reset_one(
    key: str,
    request: Request,
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
):
    if (resp := await _require_admin_page(request, user)) is not None:
        return resp
    validate_csrf(request, csrf_token)
    # #277: dropping this key's override restores the environment's value, which may be the stricter
    # one — a Reset that puts the guard back has to close the URLs the override was holding open.
    guard_reports: list[Any] = []
    try:
        await clear_runtime_setting(key, actor_name=user.username if user is not None else "an operator",
                                    guard_reports=guard_reports)
    except SettingPolicyError as exc:
        # #208's pair rule also runs against the *env default* the key is restored to
        # (`settings_runtime.py:496-512`), so this route can refuse even though it writes no value.
        # It is a `ValueError`, and the handler used to catch only `KeyError` — the rule escaped into
        # FastAPI's 500, which tells an operator nothing while its own message ("Turn keyless access
        # off first, or keep the cap above 0") sits unwritten (#282). The neighbouring surfaces
        # already flash it: REST `PUT /settings` answers 422 naming both keys, and the whole-form
        # `POST /settings` flashes this same text. Nothing was lost here — the rule refuses before the
        # row is deleted, so the override survives and the page still shows it.
        return await _redirect(request, "/settings", category="error", message=str(exc))
    except KeyError:
        return await _redirect(request, "/settings", category="error", message="Unknown setting.")
    return await _redirect(
        request, "/settings", category="success",
        message=f"{key} reset to its env default."
                + (f" {guard_reports[0].notice()}" if guard_reports and guard_reports[0].notice() else ""),
    )


@router.post("/settings/engine-keys/re-encrypt")
async def settings_engine_keys_reencrypt(
    request: Request,
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
):
    """Move every stored engine credential onto the active engine key (#247).

    The same drain the background pass runs, on demand: an operator standing in front of the page
    right after a rotation wants the counts at zero now rather than on the next cadence. Rows on a
    key this router cannot read are reported as unreadable, never guessed at — re-encrypting needs
    the plaintext, and dropping a key is what destroyed it. The flash carries only row counts and
    key-id fingerprints, so no secret can ride out of it.
    """
    if (resp := await _require_admin_page(request, user)) is not None:
        return resp
    validate_csrf(request, csrf_token)
    summary = await drain_stored_keys()
    parts = []
    if summary["rewritten"]:
        parts.append(f"re-encrypted {summary['rewritten']} stored key(s)")
    if summary["remaining"]:
        parts.append(f"{summary['remaining']} still due to move")
    if summary["unreadable_rows"]:
        parts.append(
            f"{summary['unreadable_rows']} could not be read, on key id(s) "
            + ", ".join(summary["unreadable_key_ids"])
        )
    message = "; ".join(parts) if parts else "Every stored engine key is already on the active key."
    category = "error" if summary["unreadable_rows"] else "success"
    return await _redirect(request, "/settings", category=category, message=message)


@router.post("/settings/session-epoch")
async def settings_sign_everyone_out(
    request: Request,
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """Invalidate every browser session at once (#247).

    The epoch rides in every session cookie, so bumping it refuses cookies that are still signed by
    a key this process accepts — which is the case after a rotation done the safe way (old secret
    kept accepted) and the only lever available when the old secret is gone. The acting admin is
    signed out too, including their CSRF cookie's usefulness on the next page: that is the honest
    consequence of a global sign-out, so this route redirects to the sign-in page rather than back
    to Settings. Client keys, admin API tokens and tunnel agent connections are different
    credentials and stay usable.
    """
    if (resp := await _require_admin_page(request, user)) is not None:
        return resp
    validate_csrf(request, csrf_token)
    epoch = await bump_session_epoch(db)
    response = await _redirect(
        request, "/login", category="info",
        message=f"All browser sessions are signed out (session epoch {epoch}). Client keys, "
                "admin API tokens and tunnel agents are unaffected.",
    )
    clear_session_cookie(response)
    return response
