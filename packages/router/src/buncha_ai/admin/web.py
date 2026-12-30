"""Server-side-rendered auth pages: login, signup (gated), profile, dashboard stub (§10.1, §10.4)."""
from __future__ import annotations

import asyncio
import json
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, NamedTuple
from urllib.parse import quote, urlencode, urlsplit

import jinja2
from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, ValidationError
from sqlalchemy import case, delete, func, or_, update
from sqlalchemy.exc import IntegrityError
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from .. import buildinfo, email_validation, i18n, locale_gaps, settings_catalog, share_windows
from ..account_rules import validate_username_password
from ..auth.account_state import (
    DISABLED_ADMIN_REFUSAL,
    account_may_route,
    admin_authority_holds,
    write_refusal,
)
from ..auth.csrf import get_csrf_token, set_csrf_cookie, validate_csrf
from ..auth.deps import get_current_user
from ..auth.flash import clear_flash, peek_flash, set_flash
from ..auth.keys import KeyPrincipal, evict_client_key, evict_user_keys
from ..auth.session_epoch import bump_session_epoch, current_epoch
from ..auth.sessions import clear_session_cookie, set_session_cookie
from ..auth.tokens import (
    generate_admin_token,
    generate_client_key,
    generate_tunnel_token,
    hash_token,
    key_prefix,
)
from ..capabilities import CapabilitiesError, parse_flags, parse_overlay, validate_declared_context_length
from ..command import (
    PUBLIC_URL_DERIVED_WARNING,
    generate_docker_command,
    tunnel_router_url_insecure,
    tunnel_ws_url_with_source,
)
from ..config import REPO_URL, get_settings
from ..db import get_session_factory, session_scope
from ..engine_key_migration import drain_stored_keys, key_usage, pending_count
from ..engine_keys import active_key_id, encrypt_engine_key
from ..genparams import (
    KNOWN_PARAM_FIELDS,
    ParamsError,
    build_params,
    stored_params,
)

# #537: badge words are produced in Python, so the page cannot wrap them in `{% trans %}`. Calling this
# by its own name is what makes Babel's Python extractor see them — `i18n.gettext(…)` is a dotted call
# the extractor does not recognise, and the alias has to be the keyword itself (`babel.cfg`). It is
# called from inside the functions below, at render, never at import: a module-level call would resolve
# the locale before any request exists and freeze English into every language.
from ..i18n import gettext
from ..models import (
    EDIT_SOURCE_WEB,
    AdminApiToken,
    ClientKey,
    ConnectMode,
    EngineType,
    InviteCode,
    InviteUse,
    KeyPriority,
    ModelAccessMode,
    ModelStatus,
    NodeType,
    NotifyChannel,
    Peer,
    PeerState,
    PendingSignup,
    ProfileUser,
    RequestLog,
    Server,
    ServerModel,
    ServerUser,
    ShareScope,
    User,
    UserBlacklist,
    VirtualProfile,
    VirtualStrategy,
    utcnow,
)
from ..monitor import analytics
from ..names import (
    MAX_NAME_LEN,
    MIN_USERNAME_LEN,
    SLUG_HINT,
    is_generated_name,
    is_slug,
    public_id,
    suggested_display_name,
    suggested_server_name,
)
from ..net import client_ip
from ..notify import ProbeNotification, UserRegistrationPending, emit, get_manager
from ..notify.channels import channel_out, prepare_channel, rows_for, test_channel
from ..notify.providers import gotify_url_problems
from ..peering.catalog import (
    FEDERATED_ROW_RENAME,
    cut_peer_queue,
    federated_address_refusal,
    federated_delete_refusal,
    federated_rename_refusal,
)
from ..proxy.advertised import advertised_entries, servers_at_door
from ..proxy.discovery import (
    NESTED_REFUSED,
    discover_server,
    engine_can_be_asked_now,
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
from ..proxy.route_matrix import load_matrices, matrix_view
from ..proxy.ssrf import (
    EngineUrlVerdict,
    note_insecure_transport,
    validate_engine_url,
    validate_tunnel_engine_url,
)
from ..proxy.stream_upstream import stream_to_upstream_state
from ..public_posture import inspect_public_posture
from ..reasoning import levels_view, parse_levels
from ..routing import benchmark
from ..routing.conversation import conversation_registry
from ..routing.cut import return_to_service, take_out_of_service
from ..schemas.admin import (
    MAX_CONCURRENT_CEILING,
    InviteCreate,
    KeyCreate,
    KeyUpdate,
    ModelParamsCopy,
    ServerCreate,
    ServerUpdate,
    UserCreate,
    UserUpdate,
    VirtualProfileCreate,
)
from ..schemas.peering import PeerCreate
from ..security import (
    MIN_PASSWORD_LEN,
    hash_password_async,
    needs_rehash,
    new_invite_code,
    verify_login_password_async,
    verify_password_async,
)
from ..settings_runtime import (
    LENGTH_BOUNDS,
    POSTURE_SETTINGS,
    RUNTIME_SETTINGS,
    SECRET_RUNTIME_SETTINGS,
    SettingPolicyError,
    apply_runtime_settings,
    clear_runtime_setting,
    credential_readable,
    defaults,
    env_var_name,
    get_runtime_overrides,
    reset_runtime_settings,
)
from ..storage_range import SQLITE_INT_MAX, SQLITE_INT_MIN
from ..tunnel.registry import registry
from .account_lifecycle import SELF_DELETE_REFUSAL, delete_account, set_account_active
from .api import TOKEN_MINT_REFUSAL
from .body_guard import (
    MAX_ADMIN_BODY_BYTES,
    PublicFormTooLarge,
    body_too_large,
    human_body_limit,
    read_public_form,
)
from .cascade import owner_account_active, tombstone_profile, tombstone_server
from .credential_revocation import invalidate_credentials, latest_revolutions
from .digest import digest_text, human_ms
from .display import status_display, status_note
from .endpoints import client_endpoint_rows
from .engine_policy import cleared_on_enable, disable_label, disable_note, enable_refusal
from .keys import identify_own_key, last_used_by_key, owner_names_by_key
from .last_admin_guard import has_other_admin, reserve_admin_slot
from .login_guard import (
    charge_key_identify,
    charge_login_address,
    charge_password_verify,
    charge_signup_address,
    charge_signup_global,
    clear_sign_in_failures,
    password_verify_refusal,
    record_sign_in_failure,
    record_sign_in_success,
    refund_key_identify,
    refund_login_address,
    refund_password_verify,
    refund_signup_address,
    sign_in_failure_total,
    sign_in_guard_rows,
    sign_in_penalty,
)
from .name_checks import (
    account_name_taken,
    email_taken,
    fold_name,
    free_server_name,
    pending_signup_by_name,
    profile_name_taken,
    server_name_taken,
)
from .peering import (
    HANDLE_HINT,
    HTTPS_HINT,
    accept_remote_code,
    begin_handshake,
    edit_peer,
    invite_peer,
    live_peer,
    own_identity,
    peer_view,
    revoke_peer,
    rotate_code,
)
from .row_id import RowId
from .server_authority import (
    NODE_PREFERENCE,
    PRICE_RULE,
    ServerChanges,
    describe,
    describe_param_changes,
    edit_history,
    engine_answers_may_have_moved,
    foreign_edit_refusal,
    latest_edits,
    params_applied_summary,
    record_benchmark_press,
    record_edit,
    snapshot,
    token_mint_refusal,
)
from .sharing import sharing_widen_check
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
# #353: `{% trans %}`, `gettext()` and `_()` on the one environment every page renders through. The
# callables read a context var at render time (`i18n.current_locale`), so a single environment serves
# every locale, nothing is cached per template, and English renders as its message ids — which is why
# turning the pipeline on cannot change an English page's bytes.
i18n.install_jinja(templates.env)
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


def _cap_overlay_badges(raw: str | None) -> list[dict[str, str]]:
    """One badge per overlay verdict: scope, capability, and whether it is supported or an explicit no.

    #1072: the same facts `_cap_overlay_notes` flattens into one line, split so the page renders each
    verdict as its own chip with a tooltip naming how it ranks (#64: declared > observed > engine floor).
    The text keeps the `scope: flag` / `scope: no flag` wording the existing surfaces promise.
    """
    overlay = parse_overlay(raw)
    badges: list[dict[str, str]] = []

    def add(scope: str, flags: dict[str, bool], *, declared: bool) -> None:
        for flag in CAP_KEYS:
            if flag not in flags:
                continue
            supported = flags[flag]
            verdict = flag if supported else f"no {flag}"
            if declared:
                title = (
                    f"Operator declaration on every door: {flag} is "
                    + ("supported" if supported else "not supported (explicit no)")
                    + ". It overrides the engine's answer and any wire observation."
                )
            else:
                title = (
                    f"Observed on the {scope} wire: {flag} is "
                    + ("supported" if supported else "not supported (explicit no)")
                    + ". It outranks the engine's own answer but not an operator declaration."
                )
            badges.append({
                "text": f"{scope}: {verdict}",
                "css": "tag-supported" if supported else "tag-refused",
                "title": title,
            })

    if overlay.declared:
        add("declared", overlay.declared, declared=True)
    for door in sorted(overlay.protocols):
        add(door, overlay.protocols[door], declared=False)
    return badges


templates.env.filters["cap_overlay_badges"] = _cap_overlay_badges


def _reasoning_notes(raw: str | None) -> str:
    """Render a ``ServerModel.reasoning_levels_json`` blob (#502) as one line for a model card.

    The source is named for the same reason the overlay's two scopes are: the two ways a row can know
    its menu mean different things to the person reading it. ``declared`` is what an operator asserted
    on the card and outranks any engine read; ``engine-read`` is what this model's own template
    answered, and it is what a machine that publishes levels at all would say. An unknown row renders as
    an empty string so the template falls back to an em dash — that absence is *nothing has said*, and
    printing "no levels" here would read as an answer.
    """
    return levels_view(parse_levels(raw))


templates.env.filters["reasoning_notes"] = _reasoning_notes


def _engine_label(raw: str | None) -> str:
    """Human label for a detected engine family (#91).

    The ``openai`` value is only the *floor* discovery falls back to when an endpoint answers
    ``/v1/models`` but no distinctive native probe matches — it means "speaks the OpenAI wire
    format", not "is OpenAI". So the UI renders it as **OpenAI-compatible** rather than over-claiming
    OpenAI. Every genuinely-detected family (strata, lmstudio, ollama, llama.cpp, vllm, omlx) passes
    through unchanged. This is display-only: the stored ``Server.engine_type`` value stays ``openai``
    for the admin API / MCP / routing, which match on that value. #139: the ``llm_router`` verdict
    (the endpoint *is* another router) renders as **buncha.ai**; the server card pairs that family
    badge with a nested-router allowed/refused tag.
    """
    if not raw:
        return ""
    if raw == EngineType.llm_router.value:
        return "buncha.ai"  # #139: the family badge; the card tag adds allowed/refused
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
    """Human label for a ``ServerStatus`` (#115), delegated to :mod:`admin.display` (#537).

    The delegation is the point: the live poll used to keep its own copy of this mapping and of the
    tooltip beside it, so a translated page said the translated word on first paint and English five
    seconds later. One function answers both surfaces. Display-only like ``engine_label`` — stored
    values, badge CSS classes, filter chips and the admin API keep the internal ``degraded``.
    """
    return status_display(raw)


templates.env.filters["status_label"] = _status_label
templates.env.globals["status_note"] = status_note


def _model_state_label(raw) -> str:
    """The warmth badge on a model row: what the engine reported this model's state as (#537).

    Three words, and they are prose rather than wire values — the page explains them in its own tooltip
    as *warmth, not availability*. They arrive here from ``ModelStatus``, out of a template's reach, so
    this filter is what turns them into ids. An unexpected value is returned as it came: a state this
    build has no word for must print the value rather than a guess.
    """
    value = raw.value if isinstance(raw, ModelStatus) else str(raw)
    if value == ModelStatus.ready.value:
        return gettext("ready")
    if value == ModelStatus.loading.value:
        return gettext("loading")
    if value == ModelStatus.unloaded.value:
        return gettext("unloaded")
    return value


templates.env.filters["model_state_label"] = _model_state_label


def _pool_state_label(value: str) -> str:
    """The badge on a virtual model's pool entry: ``ok``, ``offline`` or ``unknown`` (#537).

    ``virtual.html`` builds the string in Python and prints it, and its header comment had recorded that
    leaving it English was deliberate because ``babel.cfg`` could not reach it. That reasoning was about
    the extraction surface, not about the word, and #533's decision 4a rules status words translated —
    so the word is an id now and the comment says what is *actually* kept Latin: the strategy values
    beside it, which are wire words a client sends.
    """
    if value == "ok":
        return gettext("ok")
    if value == "offline":
        return gettext("offline")
    if value == "unknown":
        return gettext("unknown")
    return value


templates.env.filters["pool_state_label"] = _pool_state_label


def _peer_state_label(raw) -> str:
    """The chip on a peer card: ``invited``, ``pending``, ``active`` or ``paused`` (#1203).

    These four are wire values — `GET /admin/api/v1/peers` answers `state: "active"` and a `PATCH`
    takes them — but #533's decision 4a rules a *status* word translated while the wire keeps its
    spelling, so this filter is the display half and the door and the badge classes keep the value. An
    unexpected state prints as it came: a state this build has no word for must print the value rather
    than a guess, the same rule `_model_state_label` states.
    """
    value = raw.value if isinstance(raw, PeerState) else str(raw)
    if value == PeerState.invited.value:
        return gettext("invited")
    if value == PeerState.pending.value:
        return gettext("pending")
    if value == PeerState.active.value:
        return gettext("active")
    if value == PeerState.paused.value:
        return gettext("paused")
    return value


templates.env.filters["peer_state_label"] = _peer_state_label

# #348: the badge that says an engine is out of rotation. The two sentences are the same ones the
# live poll receives in its payload (`monitor/analytics.server_status`), and they are functions
# rather than template text because three surfaces render one fact: the Servers card, the shared
# stats table (Dashboard, Servers, Analytics) and `dashboard.js` on its 5-second refresh. Written
# here in Python and read from here by every caller, a disable cannot be described three ways —
# which is #204's rule, and the maintainer's report this ticket is named for.
templates.env.globals["disable_label"] = disable_label
templates.env.globals["disable_note"] = disable_note


# #682: the one rounding rule for a displayed number. Four decimals is deeper than anything this
# router *measures* — the analytics means are `round(x, 1)` and the ratios `round(x, 3)` — and
# shallower than the noise a binary float carries, which is what makes it the right cap: a value
# that was rounded to one decimal prints as one decimal, and `0.1 + 0.2` prints as `0.3` rather
# than as the seventeen digits it is actually stored as. It is a *display* ceiling only. The edit
# fields keep the stored value verbatim through `nfield` (#203), and `money` keeps its own rule
# for prices, so no rounding here can change what a save writes.
_NSEP_DECIMALS = 4


def _nsep(v) -> str:
    """Thousands-separated, rounded number (#112, #682).

    Token totals and latency sums on the analytics/dashboard/requests tables run past four
    digits and become unreadable in dense aligned columns. Ints get separators on every group;
    floats are capped at `_NSEP_DECIMALS` decimals with trailing zeros trimmed, and ``None``
    renders an em dash, so templates can write ``{{ x | nsep }}`` instead of repeating the
    ``if x is not none else '—'`` dance. Percentages keep their own formatting.

    #682 tightened the float branch. It used to print **ten** fixed decimals, on the theory that
    ten is long enough to preserve an analytics-rounded value and short enough to hide binary
    noise. Both halves were wrong. Ten decimals preserve nothing — the values are rounded to one
    or three places upstream — and they do not hide noise, they *reveal* it: a prefill rate of
    1,434,779.6 tokens/sec is stored as a binary fraction that `.10f` renders as
    ``1,434,779.6000000001``, on a card whose five neighbours all read one decimal. The maintainer
    spotted it in a screenshot, which is the kind of thing a reader notices and then stops
    trusting the rest of the page for.

    So the ceiling came down to four decimals, which is deeper than any measurement here and
    shallower than any artifact. Two cases the ceiling alone would get wrong are handled beside
    it: a value smaller than the ceiling can express (a sub-micro stored price is legal, `ge=0.0`
    is the only bound) prints enough decimals to show it is **not zero**, rather than collapsing
    to `0` and reading as free; and `-0.0` prints `0`, because a negative zero in a column of
    counts is a reader's problem to decode for no reason.
    """
    if v is None:
        return "—"
    if isinstance(v, int):  # bool is an int subclass and formats fine as 0/1
        return f"{v:,}"
    value = float(v)
    if value == 0.0:  # also catches -0.0, which would otherwise render as "-0"
        return "0"
    if abs(value) < 10.0 ** -_NSEP_DECIMALS:
        # Below the ceiling's resolution. Showing the full precision beats showing `0` for a
        # value that is demonstrably not zero — a price of $0.000012/Mtok is not a free model.
        return f"{value:,.10f}".rstrip("0").rstrip(".") or "0"
    s = f"{value:,.{_NSEP_DECIMALS}f}"
    return s.rstrip("0").rstrip(".") if "." in s else s


templates.env.filters["nsep"] = _nsep


def _ncompact(v):
    """#917: the glance figure. At or above a million the comma-separated integer is nine
    digits of noise beside neighbours that read four; the tile reads 682.5M instead. Below the
    ceiling the comma-separated figure stays — abbreviating 12,711 to 12.7K would hide a count
    the operator is meant to read exactly. The exact figure stays in the request log and the
    analytics page; this filter is for tiles only."""
    if v is None:
        return "—"
    try:
        value = float(v)
    except (TypeError, ValueError):
        return _nsep(v)
    if abs(value) >= 1e6:
        s = f"{value / 1e6:,.1f}"
        if s.endswith(".0"):
            s = s[:-2]
        return s + "M"
    return _nsep(v)


templates.env.filters["ncompact"] = _ncompact


templates.env.filters["dur_ms"] = human_ms
# ^ #413: the same duration reader the plain-text digest uses, now available to the templates. The
# server card's measured column and `/digest` must not be two implementations of "what does 8123 ms
# look like when a person reads it" — one of them would drift, and a card that says `8s` beside a
# digest that says `8.1s` for the same measurement invites exactly the argument about precision that
# #112 settled for numbers.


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


# The depth a price column prints at, and the two bounds that sit beside it (#785).
# `_MONEY_DECIMALS` is #217's choice: deeper than that read as raw floats, shallower than the
# values operators actually store. `_MONEY_MIN_DECIMALS` keeps a column of cents aligned.
# `_MONEY_DEEPEN_LIMIT` is the new one: the price fields are bounded `ge=0.0` and nothing more
# (`schemas/admin.py`), so $0.000012/Mtok is a legal row, and at four decimals it printed
# `$0.00` — the number a free model prints, which #217's em dash exists to keep apart from
# "unpriced". A value finer than the depth therefore deepens until it shows as non-zero, the same
# way #744's `nsep` handles the same shape; past the limit the column says so in words instead of
# printing a zero.
_MONEY_DECIMALS = 4
_MONEY_MIN_DECIMALS = 2
_MONEY_DEEPEN_LIMIT = 12


def _money(v) -> str:
    """A price per million tokens rendered as money (#217).

    ``nsep`` separates thousands, which is what a token-count column needs. A price column needs a
    currency marker and a decimal depth that suits the values operators actually store here: a cached
    input price of $0.0025 is a real price, not a rounding artifact, and printing it as ``0.0025`` in
    a column of ``2``s is what made the costs page read as raw floats. At or above a dollar the value
    prints as cents with thousands separators; below a dollar it keeps up to `_MONEY_DECIMALS`
    decimals, trimmed of trailing zeros but never fewer than two, so 0.1 shows as ``$0.10`` and
    0.0025 as ``$0.0025``. ``None`` is the unset state and prints an em dash — an unpriced model
    must not read as free.

    A positive price finer than that depth deepens rather than collapsing to ``$0.00`` (#785): the
    row is legal, and the cell a free model prints is not a display choice, it is a wrong number.
    Something so small that even twelve places rounds it to zero prints `< $0.0001` — the column
    admitting it cannot show the value, instead of reporting it as free.

    Display only: the edit field carries the stored value verbatim, so no rounding here can change a
    price, and a sub-cent price stays exact through a save. The cell's own `title` keeps the stored
    value too (#217), so the deepening is readability, not the record.
    """
    if v is None:
        return "—"
    value = float(v)
    if value >= 1:
        return f"${value:,.2f}"
    decimals = _MONEY_DECIMALS
    if value != 0 and abs(value) < 10 ** -_MONEY_DECIMALS:
        while decimals < _MONEY_DEEPEN_LIMIT and float(f"{value:.{decimals}f}") == 0:
            decimals += 1
        if float(f"{value:.{decimals}f}") == 0:
            return f"< ${10 ** -_MONEY_DECIMALS:.4f}"
        decimals = min(decimals + 1, _MONEY_DEEPEN_LIMIT)
    whole, _, frac = f"${value:,.{decimals}f}".rstrip("0").partition(".")
    return f"{whole}.{frac.ljust(_MONEY_MIN_DECIMALS, '0')}"


templates.env.filters["money"] = _money

# #237: the username and password minimums each live in one constant (`names.MIN_USERNAME_LEN`,
# `security.MIN_PASSWORD_LEN`) and reach the templates as globals, so the `minlength` attributes and
# the "At least N characters" hints on the signup, Users and profile pages state the server's own
# rule instead of text kept in sync by hand.
templates.env.globals["MIN_USERNAME_LEN"] = MIN_USERNAME_LEN
templates.env.globals["MAX_NAME_LEN"] = MAX_NAME_LEN
templates.env.globals["MIN_PASSWORD_LEN"] = MIN_PASSWORD_LEN
# #995: same pattern for the server card's `max_concurrent` ceiling, so the number box refuses exactly
# what the schema refuses instead of a number someone remembered. The bound moved from 64 to 4096
# because a metered cloud provider publishes a concurrency in the thousands; the rationale lives with
# the constant.
templates.env.globals["MAX_CONCURRENT_CEILING"] = MAX_CONCURRENT_CEILING

router = APIRouter()

# #353's follow-up (comment 10979): the language switch lives in the page chrome, so the control is
# rendered by `base.html` on every page rather than by one handler. The options and their names come
# from `i18n`, which is the single vocabulary — a locale with no catalog cannot be offered here any
# more than it can be stored on `ui_locale` or the Profile page.
templates.env.globals["LOCALE_OPTIONS"] = i18n.locale_options()
templates.env.globals["LOCALE_LABELS"] = i18n.LOCALE_LABELS
templates.env.globals["LOCALE_FLAGS"] = i18n.LOCALE_FLAGS


def set_locale_cookie(response: Response, locale: str) -> None:
    """Remember this browser's language choice (#353's follow-up, comment 10979).

    Same shape as the session and CSRF cookies — `Lax`, `path=/`, `secure` following
    `cookie_secure` — but not `HttpOnly`: nothing here reads it from a script, and a locale tag is not
    a secret. It is the *session* half of the switch; the account's own `User.locale` is the half that
    follows the person onto another machine, and it wins over this one in `i18n.resolve_locale`.
    """
    settings = get_settings()
    response.set_cookie(
        i18n.LOCALE_COOKIE,
        locale,
        max_age=i18n.LOCALE_COOKIE_MAX_AGE,
        httponly=False,
        samesite="lax",
        secure=settings.cookie_secure,
        path="/",
    )


def clear_locale_cookie(response: Response) -> None:
    """Forget this browser's language choice, so the browser's header and the default speak again."""
    response.delete_cookie(i18n.LOCALE_COOKIE, path="/")


def _locale_choice_notice(stored: str | None) -> tuple[str, str]:
    """The flash both language write paths send, so one action reads the same from either control.

    The two surfaces — the control in the page chrome and the Profile page's own form — do the same
    thing to the same two records, so they have to describe it with one sentence. Clearing says what
    takes over afterwards, which #353's follow-up changed: after an explicit choice is removed the
    browser's own header is consulted before the deployment default, so promising only "the deployment
    default" would be wrong for a visitor whose browser says German on a build that ships German.
    """
    if stored is None:
        message = ("Language choice cleared: this page now follows your browser's language, "
                   "then the deployment default.")
        return ("info", message)
    return ("success", f"Language set to {i18n.locale_label(stored)}.")


def _on_this_origin(value: str) -> bool:
    r"""Whether `value` can only be read as a path on this origin (#963).

    Three shapes have to fail, and the old single test caught one of them:

    * a scheme or an authority — `https://evil.example/x`, and the protocol-relative `//evil.example`
      a browser resolves against the current scheme;
    * a **backslash**. `\evil.example` starts with a slash and is not `//`, so the previous guard
      returned it, and Chrome, Firefox and Safari all normalise a backslash in a `Location` header
      into a slash — which makes the response a redirect to another host while the router believes it
      wrote a path on this one. That is a phishing shape the panel must not offer, even though the
      form carries a CSRF token (#448): a token is trivial to obtain on any page of the panel.
    * a **control character**. A tab, CR, LF or NUL inside the value is a header-splitting shape, not
      part of a path, and nothing rejects it when the response header is written.

    `urlsplit` decides the first shape rather than a prefix test, because there are several ways to
    spell a host and a prefix test has to guess which one the caller picked. The query and fragment
    survive: switching language should not lose the board or window someone was reading.
    """
    # Checked before stripping: a control character in the posted field means the caller did not
    # send a path, and a stripped value would answer as though they had.
    if not value or "\\" in value:
        return False
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in value):
        return False
    value = value.strip()
    try:
        parts = urlsplit(value)
    except ValueError:
        # `//[::1` and `http://[::1` are neither a path nor a whole host: `urlsplit` raises rather than
        # answering, and a raise here is a 500 on a page whose only job is to set a language. Refusing
        # is the answer the guard already gives a value it cannot read, and it is the safe one — the
        # caller goes to `/`, not somewhere the router never decided on (#964's amendment names the
        # same hole in the origin floor).
        return False
    if parts.scheme or parts.netloc:
        return False
    # `//host` reaches here with no scheme, and a browser turns it into one.
    return value.startswith("/") and not value.startswith("//")


def _locale_return_path(request: Request, candidate: str) -> str:
    """Where the language switch sends the viewer back, restricted to a path on this origin.

    The form carries the page it was pressed on, because switching language should not navigate
    anyone away from what they were reading. That makes the value caller-supplied, so it is checked
    rather than trusted — :func:`_on_this_origin` lists the shapes that must not come back. With no
    usable value the referer's own path is the answer, judged by the same rule: a referer is
    caller-supplied too, and its path can carry a backslash or a doubled leading slash that a
    leading-slash test accepts as a path on this origin. `/` is the last resort.
    """
    if _on_this_origin(candidate):
        return candidate.strip()
    referer = request.headers.get("referer", "")
    if referer:
        try:
            path = urlsplit(referer).path
        except ValueError:
            return "/"          # an unparseable referer is no evidence of a page to return to
        if _on_this_origin(path):
            return path
    return "/"


def render(request: Request, name: str, *, user: User | None = None,
           status_code: int = 200, **extra):
    token = get_csrf_token(request)
    flash = peek_flash(request)
    settings = get_settings()
    # #353: the locale is decided here, once, so no page can disagree with another about which
    # language it is speaking. The context var is what the gettext callables installed on the
    # environment read while this template renders — per-request because each ASGI request runs in its
    # own context copy — and `locale` is what `base.html` writes into `<html lang>`, so the document
    # says what it actually speaks instead of claiming English for a translated page.
    # `locale_explicit` is the same walk's other half: whether a named language is the viewer's own
    # choice or a guess about their browser or the operator's default. The language control needs that
    # to mark what is really in force, and only the chain can say it — a template reading the cookie
    # and `user.locale` itself would be a second copy of the order that can drift.
    locale, source = i18n.locale_source(request, user, settings.ui_locale)
    i18n.current_locale.set(locale)
    # #546: a page that shows English the catalog has no id for says so out loud. `locale_gap_notice` joins
    # the context every template already receives because the declaration lives in one table
    # (`buncha_ai.locale_gaps`): the notice in `base.html` and the verdict in `scripts/locale/page_gaps.py`
    # both read that table, so a page cannot show a gap the guard has not been told about, or permit one it has
    # not admitted to the reader. A Latin-answering locale (`en`, `pir`) has nothing untranslated to admit, so
    # its viewers never see the sentence.
    extra.setdefault("locale_gap_notice",
                     bool(locale_gaps.gaps_for(name)) and i18n.catalog_answers_in_other_script(locale))
    # Branding (#45) is injected into every page so base.html can show the instance name
    # before the project name and the landing page can link the repo, without each handler
    # having to pass it.
    context = {
        "csrf_token": token,
        "user": user,
        # #944: whether administrative authority is in force for this viewer, asked once here so no
        # template can render a fleet-wide label ("All tokens", "Admin (all activity)", an edit button
        # on someone else's card) that the route behind it has already refused. `user.is_admin` stays
        # the flag the account carries; `admin_view` is what that flag currently grants.
        "admin_view": user is not None and admin_authority_holds(user),
        "flash": flash,
        "locale": locale,
        "locale_explicit": source in i18n.EXPLICIT_LOCALE_SOURCES,
        "server_name": settings.server_name,
        "repo_url": REPO_URL,  # fixed constant, not a per-instance setting (#73)
        **extra,
    }
    response = templates.TemplateResponse(request, name, context, status_code=status_code)
    set_csrf_cookie(response, token)
    # #353's follow-up (comment 10979): a `?lang=` on the URL a viewer clicked is their choice, and a
    # choice that survives one page load is not a choice — so a URL that named a language this build
    # ships also becomes this browser's session choice. Only when the query *named* one: a page
    # rendered from the cookie, the account, the browser header or `ui_locale` must not stamp that
    # resolved value onto every visit, which would turn a deployment default into a per-browser
    # permanent choice and make the Profile page's "clear my choice" unable to clear it.
    asked = i18n.normalize_locale(request.query_params.get("lang"))
    if asked is not None:
        set_locale_cookie(response, asked)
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
    3. a **body bound on the form itself** (`read_public_form`, #448) is applied *before* anything else,
       because this is the route an anonymous visitor posts to: without it the only ceiling is Starlette's
       parser defaults (`max_fields=1000` × `max_part_size=1 MiB` ≈ 1 GB of peak RAM per request), and the
       memory is spent before the CSRF check or the address bucket is consulted. That is why the three
       fields are read from the form here rather than declared as `Form(...)` parameters — a declared
       parameter makes FastAPI buffer the body first, which would put the bound below the thing it bounds.

    The response stays the generic one on a mismatch: neither the delay nor the wording says
    whether the username exists, so the guard adds no enumeration signal. The credential check is
    constant-cost on the same route (#261) — a name with no row is verified against a decoy hash,
    so the response time does not answer "does this username exist" either. Sign-up has its own
    per-address cap now (#290), reusing this module's bucket, plus a submission budget for the whole
    deployment (#452); answering identically for a username that already exists was ruled against on
    #452, so that answer stays and the throttle in front of it is the control.
    """
    # #448: the body bound runs first, ahead of the CSRF check and the address bucket, because the bytes
    # are what the guard is protecting against and this route has no session in front of it.
    try:
        form = await read_public_form(request)
    except PublicFormTooLarge as exc:
        return render(request, "login.html", error=str(exc), status_code=413,
                      allow_public_signup=get_settings().allow_public_signup)
    validate_csrf(request, str(form.get("csrf_token") or ""))
    username = str(form.get("username") or "").strip()
    password = str(form.get("password") or "")
    settings = get_settings()
    # Same address resolution as /v1's allow list and rate caps (#212): the header is read only
    # when this connection came from a proxy the operator listed (#443).
    ip = client_ip(request, trusted_proxies=settings.trusted_proxy_cidrs)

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

    user = (await db.exec(
        # #677: sign-in matches the name in any case, so `Alice` and `alice` are one account.
        # Ordering by id keeps a pair that predates the rule resolving the same way every time.
        select(User).where(func.lower(User.username) == fold_name(username)).order_by(User.id)
    )).first()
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
    password_ok = await verify_login_password_async(
        user.password_hash if user is not None else None, password
    )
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
        user.password_hash = await hash_password_async(password)
        db.add(user)
        await db.commit()
    response = RedirectResponse("/", status_code=303)
    set_session_cookie(response, user.id, await current_epoch(db))
    set_csrf_cookie(response, get_csrf_token(request))
    return response


@router.post("/logout")
async def logout_submit(request: Request):
    # #448: a one-field form, and reachable without a session, so it carries the public bound too. The
    # refusal is a flash rather than a page: this route is chrome, and the page it came from is the
    # answer the viewer needs back.
    try:
        form = await read_public_form(request)
    except PublicFormTooLarge as exc:
        return await _redirect(request, "/login", category="error", message=str(exc))
    validate_csrf(request, str(form.get("csrf_token") or ""))
    response = await _redirect(request, "/login", category="info", message="Signed out.")
    clear_session_cookie(response)
    return response


# --------------------------------------------------------------------------- language (#353 follow-up)
@router.post("/locale")
async def switch_locale(
    request: Request,
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """Set the language of this browser, and of the signed-in account, from the page chrome (#353).

    #353's follow-up (comment 10979) asked for the switch to be reachable without an account, which is
    why this route is not under `/profile`: a visitor who cannot read the deployment's default has to
    be able to change it before they can sign in, so the control is chrome and this is its endpoint.
    It is also the reason the two halves are written together. One control that only set the cookie
    would leave a signed-in viewer's page unchanged — the account outranks the cookie — which reads as
    a broken switch; one that only set the account would follow them to another machine but leave this
    browser's next anonymous visit answering in the old language. Writing both keeps the control's
    promise honest: what you picked is what this page shows, here and anywhere you sign in again.

    The value is validated rather than trusted, because the vocabulary is the catalogs this build
    ships: storing `de` would make every page fall back to English while the account claimed German.
    """
    # #448: the language control is page chrome, so this route is reachable without an account like
    # `/login` is, and it carries the same body bound. On a refusal the viewer still lands back on the
    # page they pressed the control on.
    try:
        form = await read_public_form(request)
    except PublicFormTooLarge as exc:
        return await _redirect(request, _locale_return_path(request, ""), category="error", message=str(exc))
    # Empty is the viewer saying "none of mine": it clears this browser's cookie and, for a signed-in
    # account, its stored preference too, so the browser's header and the deployment default speak
    # again rather than a choice nobody can undo.
    locale = str(form.get("locale") or "")
    # The page the control was pressed on, so changing the words does not move anyone elsewhere.
    return_to = str(form.get("return_to") or "")
    validate_csrf(request, str(form.get("csrf_token") or ""))
    back = _locale_return_path(request, return_to)
    wanted = locale.strip()
    if wanted:
        try:
            stored = i18n.validate_locale(wanted)
        except ValueError as exc:
            return await _redirect(request, back, category="error", message=str(exc))
    else:
        stored = None

    category, message = _locale_choice_notice(stored)
    response = await _redirect(request, back, category=category, message=message)
    if stored is None:
        clear_locale_cookie(response)
    else:
        set_locale_cookie(response, stored)

    # A visitor with no account has only the cookie to hold their choice; an account's preference is
    # the half that follows the person, so the chrome control moves it with the cookie. Only when it
    # actually differs — a form post that repeats the stored value must not rewrite the row, and a
    # page navigation is not a reason to touch somebody's account record.
    if user is not None and user.locale != stored:
        user.locale = stored
        db.add(user)
        await db.commit()
    return response


# --------------------------------------------------------------------------- signup (gated)
async def _redeem_invite_for_account(code: str, username: str, email: str | None,
                                     password_hash: str) -> User | None:
    """Claim one use of an invite code and create the account it admits, in one transaction (#947).

    What this replaces was not atomic: read the code, compare `use_count` with `max_uses`, create the
    account and commit, then add 1 to a Python int and commit again. The `await hash_password_async`
    upstream is a deliberate ~50 ms gap, so N concurrent sign-ups with one `max_uses=1` code all read
    `use_count == 0`, all created active accounts, and all wrote 1 — last writer wins. That matters
    because the code *is* the admission control: with `allow_public_signup` off it is the only way in,
    and with auto-approval off an account appears without an administrator reading it (§10.4). One
    leaked code admitting N accounts bypasses the rule the setting exists to enforce, and the count
    beside each code on the Users page becomes a figure that lies.

    The claim is a conditional `UPDATE` — `WHERE use_count < max_uses AND expires_at > now` — so the
    database decides how many arrivals fit, and SQLite's single writer decides the order they fit in.
    Two details of this transaction are the fix rather than decoration:

    * the `UPDATE` is the session's **first statement**. SQLite refuses a read snapshot upgraded to a
      write (`database is locked`) outright once another writer has committed — `busy_timeout` does not
      retry it — and sign-up has already read the code, the username and the email by this point. A
      fresh session whose first statement writes cannot hit that;
    * the account insert is in the **same** transaction as the claim, so a rollback gives the use back.
      An account that does not exist must not spend a redemption, and one that does exist can never be
      paired with a code that says it was never used.

    Returns the account, or `None` when the claim matched no row — the code was spent or expired between
    the friendly check above and here, which is precisely the window this closes.
    """
    async with get_session_factory()() as session:
        # `exec`, not `execute`: SQLModel deprecates its session's inherited `execute()`, and `ty`
        # (the third gate, `make tycheck`) fails the build on it even though mypy passes. `exec()` is
        # what the rest of this repo does for a write — `routing/pins.py::clear_persisted` reads
        # `result.rowcount` off it the same way — and it keeps #947's two properties: the session is
        # empty here, so autoflush writes nothing ahead of the claim, and the account insert below
        # stays in this transaction.
        claim = await session.exec(
            update(InviteCode)
            .where(InviteCode.code == code,
                   InviteCode.expires_at > utcnow(),
                   InviteCode.use_count < InviteCode.max_uses)
            .values(use_count=InviteCode.use_count + 1)
        )
        if claim.rowcount != 1:
            return None
        user = User(username=username, email=email, password_hash=password_hash, is_admin=False)
        session.add(user)
        await session.flush()
        session.add(InviteUse(code=code, user_id=user.id))
        await session.exec(update(InviteCode).where(InviteCode.code == code).values(used_by=user.id))
        await session.commit()
        return user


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
    db: AsyncSession = Depends(session_scope),
):
    """Sign-up, bounded per source address and again for the whole deployment (#290, #452).

    Sign-up is the router's remaining unauthenticated write path: it needs no credential and, with
    `allow_public_signup` on, creates account rows immediately — or approval requests when it is off.
    So the cap is on the address, not the username: no identity exists yet to count against.

    The address's token is taken *before* the form is validated, because the work a submission costs
    is what the cap bounds: a mail-server lookup, two uniqueness queries, an argon2 hash, and the row
    it can create. A submission that succeeds gives the token back, so several genuine applicants
    behind one office exit are never punished — only refusals cost. Over the cap the form re-renders
    `429` with `Retry-After`, which is a wait and not a lockout (#244's rule: the guard must never
    make the surface unusable for a real applicant).

    What this does **not** do is answer identically for a username that already exists. That answer is
    now ruled, not open: the form keeps naming which field collided, and the throttle in front of it is
    what bounds how often the question can be asked (#452's ruling — the per-field message is worth
    more to an applicant than the enumeration risk is, because on a deployment that approves accounts
    by hand a stranger cannot reach an active account with it, and the deployment-wide budget below is
    what a name-harvesting run actually pays). Both halves are charged before any of it is answered.
    """
    # #448: like `/login`, this is an unauthenticated write path, and the bound runs before the address
    # bucket is charged — a submission refused for size did no work, so it costs no token (#290's rule is
    # that refusals which cost nothing must not spend the bucket).
    settings = get_settings()
    try:
        form = await read_public_form(request)
    except PublicFormTooLarge as exc:
        return render(request, "signup.html", errors=[str(exc)], field_errors={},
                      username="", email="", code="",
                      erase_consequence=SELF_DELETE_CONSEQUENCE,
                      allow_public_signup=settings.allow_public_signup,
                      signup_auto_approve=settings.signup_auto_approve,
                      status_code=413)
    username = str(form.get("username") or "").strip()
    email_raw = str(form.get("email") or "").strip()
    code = str(form.get("code") or "").strip()
    password = str(form.get("password") or "")
    validate_csrf(request, str(form.get("csrf_token") or ""))
    allow_public = settings.allow_public_signup
    auto_approve = settings.signup_auto_approve

    # Same address resolution as the login guard and /v1's caps (#212): a forged
    # `X-Forwarded-For` buys no fresh bucket, because the header is read only when this connection
    # came from a proxy the operator listed (#443).
    ip = client_ip(request, trusted_proxies=settings.trusted_proxy_cidrs)
    retry_after = charge_signup_address(ip)
    refused_by_address_cap = retry_after is not None
    if retry_after is None:
        # The deployment's own budget next (#452), and only when the address still had a token: an
        # address the cap above has just refused is already braked, and letting its retries spend the
        # shared budget too would let one noisy office lock the form for every other applicant. This
        # half is what a run that rotates source address cannot step around, because nothing about it
        # is keyed on an address — including when the header named a stranger (#443).
        retry_after = charge_signup_global(ip)
    if retry_after is not None:
        # Only the username is redisplayed: the answer is about how often the form is being submitted,
        # not about what was typed, and echoing back an invite code nobody is allowed to keep guessing
        # is noise. The two wordings differ on purpose — the second does not blame this caller's
        # address, because its address is not the problem (#452).
        reason = ("Too many sign-up attempts from this address." if refused_by_address_cap
                  else "Too many sign-up attempts right now.")
        response = render(
            request, "signup.html",
            errors=[f"{reason} Try again in {retry_after} seconds."],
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
    # #756: #246's rule is the minimum and the charset; the maximum is `UserCreate`'s, and this public
    # door was the widest way past it. Read off the door rather than repeated here, and put in the
    # inline hint without the field prefix the form already shows — #237 pins the wording of #246's own
    # hints, and this sentence is not one of those: no page has ever named the maximum before.
    # #770 added the password to the same reading: `UserCreate.password` is 256 and this form hashed
    # past it, so a credential the admin API says cannot exist was creatable here.
    for field, value in (("username", username), ("password", password)):
        refusal = _form_length(UserCreate, field, value)
        if refusal is not None:
            field_errors.setdefault(field, refusal.removeprefix(f"{field}: "))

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

    if "username" not in field_errors:
        refusal = await account_name_taken(db, username)
        if refusal is not None:
            field_errors["username"] = f"{refusal}."
    if "email" not in field_errors and await email_taken(db, email):
        field_errors["email"] = "That email address is already registered."

    # No code: an open signup request an admin approves on the Users page — unless public
    # signup has been closed, in which case a valid invite code is required.
    invite: InviteCode | None = None
    if not code:
        if not allow_public:
            general.append("Signup is invite-only right now — enter a valid invite code.")
        elif not auto_approve:
            # #677's fold, applied to the queue (#968). Comparing bytes here let `alice` queue beside
            # `Alice`, which is the shadowing that rule exists to stop: two rows on the Users page that
            # read as one account, and the second could never be approved because the approve door asks
            # `account_name_taken()`, which is folded. The refusal wording is unchanged (#237).
            queued = await pending_signup_by_name(db, username)
            if queued is not None:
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
        db.add(PendingSignup(username=username, email=email, password_hash=await hash_password_async(password)))
        await db.commit()
        # The request did what the form asked for, so the address gets its token back (#290): a
        # parked request is a real applicant, and the next one must not be squeezed for it. The
        # deployment's budget is not refunded (#452) — creating the request is the work that budget
        # prices, and the run that floods the Users page with pending requests is the one it exists for.
        refund_signup_address(ip)
        # Notification bus (#110): a signup parked for admin approval is a bus event.
        emit(UserRegistrationPending(username=username))
        return await _redirect(
            request, "/login", category="success",
            message="Signup request submitted — an admin must approve it before you can sign in.",
        )

    # Active account created immediately: via a valid invite code, or public signup with
    # auto-approval enabled (#39).
    password_hash = await hash_password_async(password)

    if invite is not None:
        # The code is claimed by the database, not by this request's copy of the row (#947).
        try:
            user = await _redeem_invite_for_account(invite.code, username, email, password_hash)
        except IntegrityError:
            field_errors["username"] = "That username is already taken."
            return render(request, "signup.html", errors=[], field_errors=field_errors,
                          username=username, email=email, code=code,
                          erase_consequence=SELF_DELETE_CONSEQUENCE,
                          allow_public_signup=allow_public, signup_auto_approve=auto_approve,
                          status_code=422)
        if user is None:
            # Someone else took the last use while this request was hashing the password. The applicant
            # hears the sentence a spent code already gets, because from their side it is the same event:
            # the code is gone, and another one has to come from whoever issues them.
            return render(request, "signup.html",
                          errors=["That invite code has already been used."], field_errors={},
                          username=username, email=email, code=code,
                          erase_consequence=SELF_DELETE_CONSEQUENCE,
                          allow_public_signup=allow_public, signup_auto_approve=auto_approve,
                          status_code=422)
    else:
        user = User(username=username, email=email, password_hash=password_hash, is_admin=False)
        db.add(user)
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            field_errors["username"] = "That username is already taken."
            return render(request, "signup.html", errors=[], field_errors=field_errors,
                          username=username, email=email, code=code,
                          erase_consequence=SELF_DELETE_CONSEQUENCE,
                          allow_public_signup=allow_public, signup_auto_approve=auto_approve,
                          status_code=422)
        await db.refresh(user)

    refund_signup_address(ip)  # the account exists, so the submission was not spam (#290)
    # No global refund beside that (#452): the router's budget pays for the work this submission did —
    # hash, row, notification — and an accepted one did the most of it.
    response = RedirectResponse("/", status_code=303)
    set_session_cookie(response, user.id, await current_epoch(db))
    set_csrf_cookie(response, get_csrf_token(request))
    set_flash(response, "success", f"Welcome, {username}!")
    return response


# --------------------------------------------------------------------------- profile
async def _blacklist_view(db: AsyncSession, user: User) -> dict[str, Any]:
    """#691: the caller's routing blacklist, for the profile page's one render shape.

    One read of the account's own rows, target names resolved beside them: the page shows a name,
    never a bare id, and a tombstoned target still resolves (server and user rows are tombstoned,
    not deleted, so the name survives for the entry to be read and removed by).

    A server the viewer cannot see is the exception (#962). An entry can be created over REST by
    `server_id` alone, so an account that guessed an id naming a machine it neither owns nor holds a
    grant for would otherwise read that machine's name here — a name #206 withholds from it on every
    other page. `analytics.server_is_visible()` is the same predicate the Analytics and Servers reads
    use, and the row falls back to its id, which is still enough to remove the entry.
    """
    rows = (
        await db.exec(
            select(UserBlacklist)
            .where(UserBlacklist.user_id == user.id)
            .order_by(UserBlacklist.id)
        )
    ).all()
    entries: list[dict[str, Any]] = []
    for row in rows:
        if row.server_id is not None:
            visible = await analytics.server_is_visible(
                db, row.server_id, user_id=user.id, is_admin=admin_authority_holds(user)
            )
            server = await db.get(Server, row.server_id) if visible else None
            entries.append({
                "id": row.id,
                "kind": "server",
                "name": server.name if server is not None else f"server #{row.server_id}",
            })
        else:
            owner = await db.get(User, row.owner_id)
            entries.append({
                "id": row.id,
                "kind": "owner",
                "name": owner.username if owner is not None else f"user #{row.owner_id}",
            })
    return {"blacklist": entries}


@router.get("/profile")
async def profile(request: Request, user: User | None = Depends(get_current_user),
                  db: AsyncSession = Depends(session_scope)):
    if user is None:
        return RedirectResponse("/login", status_code=303)
    # #288: an administrator can stop this account's tokens and keys without touching its password,
    # so the account has to be able to read that it happened — the notification is not a surface a
    # user who switched channels off can come back to, and the sign-out means they land here first.
    # The computation itself lives in `_profile_render`, which every render of this page goes
    # through (#1228).
    # #294: the erasure control is on this page, so so is the constraint that can stop it. A sole
    # administrator is told that here rather than after submitting, and everyone else sees the
    # consequence written out before the button that fires it. The copy it hands the page travels
    # in `_profile_render` like the rest of the shape.
    # #1228: through the one render shape, so the account's channels arrive with it. The five
    # duplicate calls this replaces each carried a seventh argument the page needed — `channels`
    # was the one they all forgot, and the page answered every ordinary visit with the empty
    # branch however many channels the account had stored.
    return await _profile_render(request, user, db, errors=[])


@router.post("/profile/locale")
async def profile_locale(
    request: Request,
    # The select's empty option is the account saying "no choice of mine": blank stores NULL, which
    # follows this deployment's `ui_locale` rather than freezing the account on whatever was the
    # default when they last visited (#353).
    locale: str = Form(default=""),
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """Store this account's UI language (#353), or clear it to follow the deployment's default.

    Only the two write paths know the vocabulary — this page and `ui_locale` for the default — so the
    refusal is a flash rather than a silent drop: an account that posts a language this build has no
    catalog for has to be told it is not supported, because the page would otherwise look untranslated.
    """
    if user is None:
        return RedirectResponse("/login", status_code=303)
    validate_csrf(request, csrf_token)

    errors: list[str] = []
    wanted = locale.strip()
    if wanted:
        try:
            stored = i18n.validate_locale(wanted)
        except ValueError as exc:
            errors.append(str(exc))
    else:
        stored = None
    if errors:
        return await _profile_render(request, user, db, errors=errors, status_code=422)

    user.locale = stored
    db.add(user)
    await db.commit()
    # #353's follow-up (comment 10979): the account and this browser are kept in step. A saved
    # language that left an older cookie behind would decide nothing today — the account outranks the
    # cookie — and the wrong thing on this machine's next anonymous visit; a cleared preference with a
    # surviving cookie would keep the page in the old language while the flash promised it would
    # follow the default. The chrome control writes both halves, so this form has to as well.
    category, message = _locale_choice_notice(stored)
    response = await _redirect(request, "/profile", category=category, message=message)
    if stored is None:
        clear_locale_cookie(response)
    else:
        set_locale_cookie(response, stored)
    return response


@router.post("/profile/sign-out-all")
async def profile_sign_out_all(
    request: Request,
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """Sign out every browser on this account (#1021, ruled 2026-12-23).

    Distinct from `/logout` (this browser only): this stamps the same per-account cut-off a password
    change uses, so every cookie issued before this click is refused from its next request. Admin API
    tokens and client keys are separate credentials and keep working.
    """
    if user is None:
        return RedirectResponse("/login", status_code=303)
    validate_csrf(request, csrf_token)
    user.sessions_invalidated_at = utcnow()
    db.add(user)
    await db.commit()
    response = await _redirect(request, "/login", category="info",
                               message="Signed out of all browsers.")
    clear_session_cookie(response)
    return response


@router.post("/profile/password")
async def profile_password(
    request: Request,
    # #755: an empty box is `None`, which the two checks below already answer in words — "Current
    # password is incorrect." and the minimum-length sentence. Mandatory bindings meant the framework
    # answered a cleared box with its JSON body instead of this page's flash.
    current_password: str | None = Form(default=None),
    new_password: str | None = Form(default=None),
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
    current_raw = current_password or ""
    new_raw = new_password or ""
    # #954: this door and the two erase doors are the only places a signed-in account re-enters its
    # password, and none of them had the sign-in guard in front of it — `login_ip_limit_per_min` and
    # the username backoff are `/login`'s. A stolen cookie or admin token could therefore guess the
    # current password here at Argon2 speed, and a match is not merely a sign-in: it installs a new
    # password the attacker chose and revokes every other session (#276). The charge lands before the
    # comparison because the comparison is the work, and a refused attempt never runs it.
    retry_after = charge_password_verify(user.id)
    if retry_after is not None:
        return await _redirect(request, "/profile", category="error",
                               message=password_verify_refusal(retry_after))
    if not await verify_password_async(user.password_hash, current_raw):
        errors.append("Current password is incorrect.")
    else:
        refund_password_verify(user.id)  # a correct password costs nothing (#793's pattern)
    if len(new_raw) < MIN_PASSWORD_LEN:
        errors.append(f"New password must be at least {MIN_PASSWORD_LEN} characters.")
    elif (too_long := _form_length(UserUpdate, "password", new_raw)) is not None:
        # #770: the ceiling is `UserUpdate`'s own 256, read off the door rather than repeated here. A
        # longer password hashed fine and this page also revoked every other session (#276), so the
        # change cost the account its browsers for a credential `PATCH /admin/api/v1/users/{id}`
        # refuses to write. Nothing is stuck — the account can sign in with the password it has and
        # change it again — which is why the refusal is here for the rule and not for a lockout.
        errors.append(too_long.removeprefix("password: ").replace("String", "New password", 1))
    elif new_raw != confirm_password:
        errors.append("New passwords do not match.")
    if errors:
        return await _profile_render(request, user, db, errors=errors, status_code=422)

    user.password_hash = await hash_password_async(new_raw)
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
# stories about an irreversible thing. What it says is the tombstone's real behaviour, which #406 brought
# closer to the switch's without merging them: a disable releases queued work and lets one request
# finish, while tombstoning is a disappearance event, so a tunnel server's running **and** queued work
# ends with its socket (#168 gap 1) and only a direct server's in-flight request is left unruffled.
# Saying "everything drains" would promise a graceful finish the tunnel path does not have.
SELF_DELETE_CONSEQUENCE = (
    "Your keys are revoked, your servers and virtual models are tombstoned, and request history is "
    "kept. A request already running on a direct server finishes; work still running or queued on a "
    "tunnel server ends when its agent disconnects. This cannot be undone, and an "
    "administrator cannot restore the account."
)

LAST_ADMIN_SELF_REFUSAL = (
    "This is the only active admin account, so it cannot be deleted — the router would be left with "
    "nobody who can administer it. Make another account an administrator first."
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
    cookie alone is not proof: it is the account's *access*, and this act has no undo — which is why
    #954's `password_verify_limit_per_min` bounds this door and the other two that re-verify a
    password, and why a capped attempt is refused before the comparison rather than after it. On success the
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
            message="Tick the confirmation: deleting an account cannot be undone.",
        )
    # #954: bounded like the other two doors, for the sharpest reason of the three — a match here is
    # irreversible. The charge precedes the comparison and a refusal never performs it.
    retry_after = charge_password_verify(user.id)
    if retry_after is not None:
        return await _redirect(request, "/profile", category="error",
                               message=password_verify_refusal(retry_after))
    if not await verify_password_async(user.password_hash, password):
        return await _redirect(request, "/profile", category="error", message=SELF_DELETE_REFUSAL)
    refund_password_verify(user.id)
    if await reserve_admin_slot(db, user):              # #967, as on the Users page doors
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


def _graph_tip(minute: datetime | None, b: dict) -> str:
    """The hover explanation for one minute bucket: when the bar is and what it holds.

    Starts at what the user asked for — the time of the minute and how many requests it received —
    then completes the bar's own vocabulary: the fault and route-gap slices when either is present,
    and the mean latency only where the minute recorded one. ``count`` is every logged attempt in
    the minute (failures included), which is what the bar's full height means. A minute with no
    stamp (a test's hand-built series) gets the counts without the time.
    """
    parts: list[str] = []
    if minute is not None:
        # The bar's own time: the minute it covers, stamped to the second so the instant is one
        # point on the clock (#40's local-time script rewrites the shape into the viewer's local
        # time). One msgid for the whole clause rather than a translated preposition in front of an
        # untranslated instant: `at` on its own is a glue word a translator receives out of the
        # sentence it belongs to, and word order for "at <time>" is not English's in every language.
        # The instant is a variable, so the sentence around it is what gets translated.
        parts.append(
            gettext("at %(at)s") % {"at": _iso_utc(minute.replace(second=0, microsecond=0))}
        )
    parts.append(
        i18n.ngettext("%(count)d request", "%(count)d requests", b.get("count", 0))
        % {"count": b.get("count", 0)}
    )
    if b.get("errors"):
        parts.append(
            i18n.ngettext("%(count)d fault", "%(count)d faults", b["errors"]) % {"count": b["errors"]}
        )
    if b.get("unsupported"):
        parts.append(
            i18n.ngettext("%(count)d unsupported route", "%(count)d unsupported routes",
                          b["unsupported"]) % {"count": b["unsupported"]}
        )
    if b.get("avg_latency_ms") is not None:
        # Same reasoning as the time clause: the word and its figure are one msgid, so the label is
        # translated as a word rather than as a fragment of a sentence nobody else can read.
        parts.append(
            gettext("latency %(ms)s ms") % {"ms": f"{b['avg_latency_ms']:.0f}"}
        )
    return ", ".join(parts)


def _hour_graph_svg(series: list[dict]) -> str:
    """Inline SVG of the last hour (#120): bars = requests per minute (red fraction stacked
    at the baseline = faults, amber fraction above it = route gaps, #234), dashed line = mean
    latency on its own scale. Rendered server-side so the graph exists without JavaScript; the
    polling script replaces it with the fresh series from the analytics dashboard endpoint.

    Hovering a bar is the shared tooltip's job (#219): each minute gets one invisible full-column
    strip carrying its explanation, so the hover target is the whole minute rather than a few
    pixels of bar. The prose is written twice — `data-tip` for `ui.js`, `title` for a browser that
    never runs it. `static/dashboard.js` draws the identical strips on every poll.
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
    # #640: plain words where the axis label used to spend a glyph on the arrow — "last N min,
    # ending now" says the same span without the markup-ish `→`, which the LLM-UI-smells audit read
    # as decoration rather than meaning.
    parts.append(f'<text class="graph-axis" x="{_GRAPH_W - 2}" y="14" text-anchor="end">last {n} min, ending now</text>')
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
        # The hover strip for this minute — full slot height, including minutes whose bar is zero,
        # because an empty minute still answers "when, and how much" with "0 requests". The prose
        # is written twice on purpose: `data-tip` is the shared tooltip's source (#219), and
        # `title` is the same text for a browser that never runs `ui.js` — the no-JS contract every
        # explained element in this UI keeps. No `data-utc` here: base.js's `[data-utc]` pass would
        # rewrite the strip's `title` to a bare local timestamp, and it runs once at load, so a
        # redrawn strip would lose the prose either way.
        tip = _graph_tip(b.get("minute"), b)
        parts.append(
            f'<rect class="graph-hover" x="{i * slot:.1f}" '
            f'y="0" width="{slot:.1f}" height="{_GRAPH_BASE}"'
            f' data-tip="{tip}" title="{tip}"/>'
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
        user_id=None if admin_authority_holds(user) else user.id,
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


async def _benchmark_cells(db: AsyncSession, server_ids: list[int]) -> dict[tuple[int, str], dict[str, Any]]:
    """The last measured cost of each (server, model), as the server card's own column (#413).

    Separate from `_speed_maps` on purpose, and rendered in a separate column beside it. `Tok/s avg`
    above is what traffic did on this machine at whatever queue depth it happened to have; this column
    is what the machine said about a fixed job when nothing was waiting. They are printed next to each
    other so the disagreement is visible, and never merged into one figure — the same separation the
    digest keeps between its *observed* load windows and its *measured* block.

    Values are numbers with their units in the template, not sentences built here: a card that composed
    English in Python would put untranslatable prose into a translated surface (#353).
    """
    rows = await benchmark.latest_benchmarks(db, server_ids)
    requester_ids = {row.requested_by for row in rows.values() if row.requested_by is not None}
    requester_names = (
        {u.id: u.username for u in (
            await db.exec(select(User).where(User.id.in_(requester_ids)))
        ).all()}
        if requester_ids else {}
    )
    out: dict[tuple[int, str], dict[str, Any]] = {}
    for (server_id, model_id), row in rows.items():
        cell = {
            "at": row.at,
            "requested_by": row.requested_by,
            "requested_by_name": requester_names.get(row.requested_by),
            "ok": row.ok,
            "status": row.status,
            "note": row.note,
            "start_state": row.start_state,
            "first_answer_ms": row.first_answer_ms,
            "resident_answer_ms": row.resident_answer_ms,
            "observed_load_ms": row.observed_load_ms,
            "prompt_chars": row.prompt_chars,
            "output_tokens": row.output_tokens,
        }
        cell.update(benchmark.derived(row))
        out[(server_id, model_id)] = cell
    return out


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
        privacy_mode=False, is_admin=admin_authority_holds(user),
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
    scope = None if admin_authority_holds(user) else user.id  # admins see everything (§10.1)
    # #204: one per-server stat set (live queue state + EWMA + the 24 h aggregates) from
    # `analytics.server_rollup`, rendered by the shared component. The window matches the tiles
    # above so a column and a tile reading the same thing cannot report different numbers.
    servers = await analytics.server_rollup(
        db, since=since, user_id=user.id, is_admin=admin_authority_holds(user), min_samples=_SPEED_MIN_SAMPLES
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
    live_realtime = await analytics.realtime_session_rows(db, user_id=user.id, is_admin=admin_authority_holds(user))
    # #763: the viewer's own requests in flight, wherever they are being served. The two tiles above
    # are scoped to servers the viewer can see, so for a non-admin they exclude the shared engines
    # their keys are actually running on; this one is scoped to their account instead.
    live_mine = analytics.your_in_flight(user.id)
    # #216: per-model averages on the Dashboard itself. Until now the page's only speed table was
    # per-server, so "what is this model doing" meant loading the Models page.
    model_speeds = await _model_speed_rows(db, user)
    # #1150: the client surface on the page the operator lives on. The endpoint list is derived from
    # the app's own route tree (`admin/endpoints.py`), so the table cannot drift from the routes the
    # router serves; the base URLs reuse the one derivation the snippets page prints
    # (`client_base_url`) — the OpenAI base is `<base>/v1`, and the Anthropic base is the router
    # root, because the Anthropic SDK and Claude Code append `/v1/...` themselves (docs/anthropic.md
    # §1). One address wording, two surfaces.
    base = client_base_url(get_settings(), request)
    return render(
        request, "dashboard.html", user=user,
        servers=servers, recent=recent, stats=stats,
        model_speeds=model_speeds,
        client_base=base, openai_base=f"{base}/v1",
        endpoints=client_endpoint_rows(request.app),
        speed_hours=_SPEED_WINDOW_HOURS, speed_min_samples=_SPEED_MIN_SAMPLES,
        speed_min_text_tokens=analytics.SPEED_MIN_TEXT_TOKENS,
        live_active=sum(s["active"] for s in servers if s["active"] is not None),
        live_queued=sum(s["queued"] for s in servers if s["queued"] is not None),
        live_realtime=sum(r["sessions"] for r in live_realtime),
        live_realtime_keys=live_realtime,
        live_mine=live_mine,
        graph_svg=_hour_graph_svg(live_series),
    )


# --------------------------------------------------------------------------- analytics period (#351)
# An absolute period uses the bounds this page's timestamps print (#40's `iso_utc`), so a chart
# bar's own link is a copy of what its tooltip already said. The ceiling is the ledger's own
# (`analytics.MAX_PERIOD_HOURS`), shared with the REST surface so the two cannot drift.
# Buckets stay hourly while a period is something a bar can name; past two days 24 bars would be
# one-per-hour over a week and the chart would say nothing, so the bucket becomes a day.
_BUCKET_HOURS = 24


def _as_utc(value: datetime) -> datetime:
    """Put a stamp on the ledger's clock: a naive value is UTC here, as `iso_utc` assumes (#40).

    Only needed on the way out — a chart bucket comes back from SQLite without an offset, and the
    bounds a page prints must be the bounds it queried with. Inbound bounds are normalized by
    `analytics.parse_period_bound`.
    """
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _utc_stamp(value: datetime) -> str:
    """A period bound in the shape `?from=&to=` accepts: minute precision, no offset (#351).

    Deliberately not `iso_utc`: that filter's explicit `+00:00` would arrive in a query string as a
    `+`, which decodes to a space and then fails to parse — the bug #351's links must not have.
    """
    return _as_utc(value).strftime("%Y-%m-%dT%H:%M")


def _period(request: Request) -> tuple[datetime | None, datetime | None, str | None]:
    """Resolve `?from=&to=` into a fixed period, or None for the page's rolling window.

    Bounds are parsed by `analytics.parse_period_bound`, so a stamp with no offset is UTC — the
    clock the ledger is written on — an explicit offset is honoured, and a bare date means that day
    from midnight. `to` defaults to now, so `?from=` alone means "since this instant".

    A range the router cannot honour is not an error page and not a silent substitution: it falls
    back to the window the links offer and returns a note naming the value that was rejected,
    because #229's rule is that a filter says what it fell back to instead of quietly reading the
    whole fleet and looking like it answered the question.
    """
    raw_from = (request.query_params.get("from") or "").strip()
    raw_to = (request.query_params.get("to") or "").strip()
    if not raw_from and not raw_to:
        return None, None, None
    fallback = "showing the rolling window instead"
    try:
        start = analytics.parse_period_bound(raw_from) if raw_from else None
        end = analytics.parse_period_bound(raw_to) if raw_to else None
    except ValueError:
        named = raw_from or raw_to
        return None, None, (
            f"`{'from' if raw_from else 'to'}={named}` is not a UTC instant like "
            f"`2026-11-05T13:00` — {fallback}."
        )
    if start is None:
        return None, None, f"`to={raw_to}` names an end without a start — {fallback}."
    if end is not None and end <= start:
        return None, None, (
            f"`to` is at or before `from`, so the range names no period — {fallback}."
        )
    if end is None:
        end = utcnow()
    if (end - start) > timedelta(hours=analytics.MAX_PERIOD_HOURS):
        return None, None, (
            f"that range spans {(end - start) / timedelta(hours=1):.0f} h, past the "
            f"{analytics.MAX_PERIOD_HOURS // 24} days this page reads the ledger over — "
            f"{fallback}."
        )
    return start, end, None


def _period_label(since: datetime, until: datetime | None) -> str | None:
    """The fixed period in words, or None when the page is reading a rolling window.

    Printed in UTC whatever offset the caller supplied, because that is the clock the ledger
    writes and the bars are bucketed on: a label in the viewer's local time would name bounds the
    link on the page does not carry.
    """
    if until is None:
        return None
    start, end = _period_bounds(since, until)
    return f"{start} to {end} UTC"


def _period_bounds(since: datetime, until: datetime) -> tuple[str, str]:
    """The period's ends as readable UTC stamps, with the `T` out of the way."""
    return (_utc_stamp(since).replace("T", " "), _utc_stamp(until).replace("T", " "))


def _period_scope(since: datetime, until: datetime | None, window: int) -> str:
    """What a heading says its figures cover (#351): the period read, or the window standing in."""
    label = _period_label(since, until)
    if label is not None:
        return f"· {label}"
    return f"· last {window} hour{'s' if window != 1 else ''}"


def _period_in(since: datetime, until: datetime | None, window: int) -> str:
    """The same period phrased for a sentence: "in the last 24 hours" / "between A and B UTC"."""
    if until is None:
        return f"in the last {window} hour{'s' if window != 1 else ''}"
    start, end = _period_bounds(since, until)
    return f"between {start} and {end} UTC"


def _bucket_hours(since: datetime, until: datetime | None, window: int) -> int:
    """Bar size for the chart (#351, #915): hourly while a bar can name its period, daily beyond two days.

    A week read hourly would be 168 bars in a 170-pixel chart, so past two days one bar becomes a
    day — and then clicking a bar asks for a day, which is the "see that day's stats" the operator
    asked for in the first place. #915: the span decides the unit however it arrives. A fixed period
    carries it in `until`; a rolling window carries it in `window`, because `until` is None there —
    and until #915 read that as "hourly whatever the window", so the 30-day window charted 720
    hourly bars and drew them past the chart card's edge to the viewport's.
    """
    span = (until - since) if until is not None else timedelta(hours=window)
    if span <= timedelta(days=2):
        return 1
    return _BUCKET_HOURS


def _bounds_query(since: datetime, until: datetime | None, window: int) -> str:
    """A query string asking again for what was just read: the period, or the window behind it.

    Every in-page link that keeps the reader on the same data goes through this, so a View toggle
    or a second page cannot quietly drop the range and answer a different question (#351). The
    colon stays readable — `quote_via=quote` keeps `:` and a stamp has no space or `+` in it.
    """
    if until is None:
        return urlencode({"window": window})
    return urlencode({"from": _utc_stamp(since), "to": _utc_stamp(until)}, quote_via=quote, safe=":")


# --------------------------------------------------------------------------- typed query filters (#771)
# A page's typed query parameters used to be bound by FastAPI, so a value it cannot parse was refused
# before the handler ran, and the app-level `RequestValidationError` handler in `main.py` answered it
# with `422` and a JSON body. On a page route a browser shows that answer as a page of JSON: the list,
# the filter chips and the navigation are gone, and the sentence is framework vocabulary
# (`Input should be a valid integer, unable to parse string as an integer`). #771 measured thirteen URLs
# across eight pages, including `?window=` — what a URL with an emptied parameter looks like — and the
# filter `?error_class=unsupported` #762 put on the dashboard, which is how a query string ends up in an
# address bar and in a bookmark.
#
# #229 already rules what a filter does when it cannot honour what it was given: fall back to what the
# page's own links offer, and name in words the value that was rejected. Only the string filters had
# been wired to that rule (`_period`, `_norm_deleted`, the leaderboard's metric); the typed ones never
# got it, because their refusal happened in the framework. These helpers are that wiring. The REST door
# keeps its `422` with its own sentence — #660's rule is that a machine caller reads JSON — so this is a
# rule about pages, not about validation.
_TRUE_WORDS = frozenset({"1", "true", "yes", "on", "t", "y"})
_FALSE_WORDS = frozenset({"0", "false", "no", "off", "f", "n"})


def _rejected(name: str, text: str, noun: str, fallback: str) -> str:
    """#229's sentence for one rejected value: the value, what it should have been, what is shown.

    The value is quoted back because the reader is the one who typed it, and the page's fallback is
    named because a filter that quietly reads something else looks like it answered the question.

    Two doors use it: a query filter the page reads for itself (#771), and a path segment the
    framework refused (#777, `page_id_failure` below).
    """
    if not text:
        return f"{name} is empty — {fallback}."
    return f'{name}="{text[:80]}" is not {noun} — {fallback}.'


def _q_int(request: Request, name: str, default: int, *, noun: str, fallback: str) -> tuple[int, str | None]:
    """An integer filter read by the page rather than by the framework.

    Absent means the page's default, with nothing to say. A value that is a number but out of the
    page's range is not a typo and keeps today's behaviour — the handler clamps it — so a window of
    `1000000` still means the longest window the page reads, while `1e9` is a typo and says so.
    """
    raw = request.query_params.get(name)
    if raw is None:
        return default, None
    text = raw.strip()
    try:
        return int(text), None
    except ValueError:
        return default, _rejected(name, text, noun, fallback)


def _q_flag(request: Request, name: str, *, noun: str, fallback: str) -> tuple[bool, str | None]:
    """A boolean filter, accepting the spellings a browser and a hand-written link both use.

    Absent or empty means off: a checkbox that posts nothing, and a parameter someone cleared in the
    URL bar, both mean the same thing to the reader. The word list is pydantic's own lax set, so the
    in-page link (`errors_only=1`) and an old bookmark (`errors_only=yes`) keep working.
    """
    text = (request.query_params.get(name) or "").strip().lower()
    if text in _TRUE_WORDS:
        return True, None
    if not text or text in _FALSE_WORDS:
        return False, None
    return False, _rejected(name, text, noun, fallback)


def _q_id(request: Request, name: str, *, noun: str, fallback: str) -> tuple[int | None, str | None]:
    """An optional id filter: absent or empty means no filter at all, which is not a fallback."""
    raw = request.query_params.get(name)
    if raw is None or not raw.strip():
        return None, None
    text = raw.strip()
    try:
        return int(text), None
    except ValueError:
        return None, _rejected(name, text, noun, fallback)


# --------------------------------------------------------------------------- path ids (#777)
# The ids a page URL carries in its **path** — `/servers/{id}/edits`, `/requests/{id}`,
# `/keys/{id}/config`, and the form posts beside them. Unlike a query filter, the framework binds these
# before a handler runs, so a segment it cannot read was answered with `422` and a JSON body on a route
# the router does know. In a browser that is a page of framework vocabulary where the card, the table
# and the navigation used to be.
#
# #771's answer does not transfer unchanged: a query filter has the page's own default to fall back to,
# and an id has none. So the answer is the route's own miss — the same redirect to the list the handler
# writes for "no such row" — with #229's sentence naming the segment that could not be used. The
# out-of-range ids #776 bounded at SQLite's range are the same population and get the same answer.
#
# One place rather than the 26 handlers, for two reasons measured before writing it. The app's
# `RequestValidationError` handler (`main.py`) sees every framework refusal at once, including routes
# added later, and it runs while the request still holds the raw segment, so the sentence can quote what
# was typed. Binding the ids as strings in each handler would also work, and is worse: it costs the
# OpenAPI document its path parameter on every one of those routes and leaves the rule for a future page
# author to rediscover. (Two mechanisms that do not work at all — a route-level dependency and a
# parameter-level dependency — are recorded on #777.)
#
# A machine caller's answer is untouched: #660 rules that a caller reading JSON gets JSON, with `type`
# and `loc` intact. `Accept: text/html` is the caller saying it will render this response, and that is
# the whole test — `curl` (no `Accept`), `fetch` (`*/*`), and every `/v1` and `/admin/api/v1` route keep
# the `422` exactly as #667 and #776 document it.
_PAGE_ID_SPACES: dict[str, tuple[str, str]] = {
    # First path segment of the surface -> (the list page its own miss redirects to, what one of its
    # id segments names). `/settings/reset/{key}` is deliberately absent: its segment is a setting name
    # the handler reads as a string and answers with its own flash, so nothing reaches this door.
    "/keys": ("/keys", "key"),
    "/models": ("/models", "model"),
    "/model-costs": ("/model-costs", "model cost"),
    "/model-params": ("/model-params", "model parameter"),
    "/peers": ("/peers", "peer"),
    "/requests": ("/requests", "request"),
    "/servers": ("/servers", "server"),
    "/tokens": ("/tokens", "session"),
    "/users": ("/users", "account"),
    "/virtual": ("/virtual", "virtual model"),
}


async def page_id_failure(request: Request, exc: RequestValidationError) -> Response | None:
    """What a browser gets when a page URL's id segment names no row (#777), or None to leave the 422.

    Three conditions, all of which have to hold: the caller said it renders HTML, the URL is on a page
    surface listed above, and the refusal is about a **path** segment. A body or query refusal on the
    same route is not this ticket's question — a caller that named a row it could find and sent a bad
    field wants #660's JSON sentence, and on a page route #771 already owns that case in-handler.
    """
    if "text/html" not in request.headers.get("accept", ""):
        return None
    space = _PAGE_ID_SPACES.get("/" + request.url.path.lstrip("/").split("/", 1)[0])
    if space is None:
        return None
    bad = next((err for err in exc.errors() if (err.get("loc") or ("",))[0] == "path"), None)
    if bad is None:
        return None
    list_url, noun = space
    name = str(bad["loc"][1])
    return await _redirect(
        request, list_url, category="error",
        message=_rejected(name, str(request.path_params.get(name, "")), f"a {noun} id",
                          f"showing the {noun} list"),
    )


def _join_notes(*notes: str | None) -> str | None:
    """The page's one warning line, when the URL carried more than one value it could not use."""
    parts = [note for note in notes if note]
    return " ".join(parts) if parts else None


def _hours_phrase(hours: int) -> str:
    """`24 hours` / `1 hour`, the shape every window label on these pages already uses."""
    return f"{hours} hour{'s' if hours != 1 else ''}"


# The window each page opens on. Named because #771 moved the default out of the route signature and
# into the handler, where the fallback sentence has to quote the same number.
_WINDOW_DEFAULT_HOURS = 24
_LEADERBOARD_DEFAULT_HOURS = 24 * 7
_WINDOW_NOUN = "a number of hours"
_FLAG_NOUN = "yes or no"


def _window_filter(request: Request, default: int = _WINDOW_DEFAULT_HOURS) -> tuple[int, str | None]:
    """The `?window=` of a page that reads a rolling window, read the #771 way.

    One helper because four pages share this answer, and the note has to quote the same default the
    handler falls back to. The caller drops the note when a fixed `?from=&to=` period is in force: the
    period replaced the window, so saying it fell back would describe something the page is not doing.
    """
    return _q_int(request, "window", default, noun=_WINDOW_NOUN,
                  fallback=f"showing the last {_hours_phrase(default)}")
async def _filter_options(
    db: AsyncSession, user: User, since: datetime,
) -> tuple[list[dict], list[dict], list[dict], list[str]]:
    """#764: fetch the dropdown options for the request log filter surface.

    Returns (servers, keys, users, models). A non-admin sees only servers they own, keys they own,
    and their own user row (#206 privacy boundary). An admin sees everything. Models are the
    distinct model_requested values in the window, scoped the same way as the requests themselves.
    """
    # Servers: a non-admin sees only servers they own.
    if admin_authority_holds(user):
        server_rows = (await db.exec(select(Server.id, Server.name).order_by(Server.name))).all()
    else:
        server_rows = (
            await db.exec(
                select(Server.id, Server.name)
                .where(Server.owner_id == user.id)
                .order_by(Server.name)
            )
        ).all()
    servers = [{"id": r[0], "name": r[1]} for r in server_rows]

    # Keys: a non-admin sees only their own keys.
    if admin_authority_holds(user):
        key_rows = (
            await db.exec(select(ClientKey.id, ClientKey.name).order_by(ClientKey.name))
        ).all()
    else:
        key_rows = (
            await db.exec(
                select(ClientKey.id, ClientKey.name)
                .where(ClientKey.user_id == user.id)
                .order_by(ClientKey.name)
            )
        ).all()
    keys = [{"id": r[0], "name": r[1] or f"key #{r[0]}"} for r in key_rows]

    # Users: a non-admin sees only themselves; an admin sees everyone. Annotated because the two arms
    # return different shapes — a `Row` sequence and a plain list — and mypy otherwise infers the type
    # from whichever arm it reads first (#764).
    user_rows: list[tuple[int | None, str | None]]
    if admin_authority_holds(user):
        user_rows = [tuple(row) for row in
                     (await db.exec(select(User.id, User.username).order_by(User.username))).all()]
    else:
        user_rows = [(user.id, user.username)]
    users = [{"id": r[0], "name": r[1]} for r in user_rows]

    # Models: distinct model_requested in the window, scoped to what the user can see.
    conds = [RequestLog.ts >= since]
    if not admin_authority_holds(user):
        conds.append(or_(
            RequestLog.user_id == user.id,
            RequestLog.server_id.in_(analytics._owned_server_ids(user.id)),
        ))
    model_rows = (
        await db.exec(
            select(RequestLog.model_requested)
            .where(*conds)
            .distinct()
            .order_by(RequestLog.model_requested)
        )
    ).all()
    # A one-column `select()` comes back as bare values, so `row[0]` on one is its first *character*:
    # the dropdown offered `g` for `gap-model` and filtered on a letter no request ever asked for.
    models = sorted({one for one in model_rows if one})

    return servers, keys, users, models


# --------------------------------------------------------------------------- analytics
@router.get("/analytics")
async def analytics_page(
    request: Request,
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    if user is None:
        return RedirectResponse("/login", status_code=303)
    # #351: `?from=&to=` replaces that rolling window with one fixed period, and then every figure
    # on this page — tiles, bars, per-server table, every breakdown — is read over it together. A
    # bar links here, so clicking a bucket is asking the same question with that bucket's bounds.
    start, until, note = _period(request)
    # #771: `?window=` is read here, not bound by the framework, so a value it could not parse is the
    # page's own fallback with the value named rather than a page of JSON. A fixed period replaces the
    # window, so in that case nothing fell back and there is nothing to say.
    window, window_note = _window_filter(request)
    if until is not None:
        window_note = None
    note = _join_notes(window_note, note)
    window = max(1, min(window, 24 * 30))  # clamp the window to 1 hour .. 30 days
    since = start or utcnow() - timedelta(hours=window)
    # #915: one bucket decision for the whole page — the series, the bar links and the caption
    # below all read the same unit, so they cannot disagree about what a bar covers.
    bucket_hours = _bucket_hours(since, until, window)
    scope = None if admin_authority_holds(user) else user.id
    stats = await analytics.summary(db, since=since, until=until, user_id=scope)
    series = await analytics.usage_over_time(
        db, since=since, until=until, user_id=scope, bucket_hours=bucket_hours
    )
    by_model = await analytics.usage_by_model(db, since=since, until=until, user_id=scope)
    by_user = await analytics.usage_by_user(db, since=since, until=until, user_id=scope)
    by_key = await analytics.usage_by_key(db, since=since, until=until, user_id=scope)
    routing, routing_models = await analytics.routing_overview(
        db, since=since, until=until, user_id=scope
    )
    # #352: the pin-displacement shadow over the same period as every other table here, so the
    # cost of a flip can be read against the queue waits this page already quotes.
    flips = await analytics.flip_report(db, since=since, until=until, user_id=scope)
    # #387: #344's eviction shadow, for the same reason and over the same period. It has had an
    # aggregate route since #368 and a card never, so the one number that ticket's acting commit
    # chooses its threshold from - `worth_it_rate` against the 2x floor - was readable only by
    # `curl`. Both shadows are counterfactuals about spending someone's cache, and the operator who
    # decides whether to spend it reads both on one page.
    evictions = await analytics.evict_report(db, since=since, until=until, user_id=scope)
    # #204: the same per-server stat set the dashboard and the Servers page render — the page's
    # own selectable window is what it measures, and the component puts that window in every label.
    # `usage_by_server` and `routing_by_server` stay on the REST surface for agents, but the page
    # no longer splits one server across two tables with different vocabularies.
    server_rows = await analytics.server_rollup(
        db, since=since, until=until, user_id=user.id, is_admin=admin_authority_holds(user),
        min_samples=_SPEED_MIN_SAMPLES,
    )
    # #125: failure breakdown by error class over the same window as every other table here.
    error_classes = await analytics.errors_by_class(db, since=since, until=until, user_id=scope)
    # #133: out-of-queue refusals per model/profile — the refusal rate the error timeline
    # motivates but cannot attribute by itself.
    refusals = await analytics.refusals_by_model(db, since=since, until=until, user_id=scope)
    # #351: a bar becomes the question it answers. Each link carries its own bucket's bounds in the
    # same UTC shape the period label prints, so clicking the 13:00 bar re-reads the whole page over
    # 13:00 to 14:00 and every figure on it agrees with what the bar was showing.
    for b in series:
        bounds = {
            "from": _utc_stamp(b["bucket"]),
            "to": _utc_stamp(b["bucket"] + timedelta(hours=bucket_hours)),
        }
        b["href"] = f"/analytics?{urlencode(bounds, quote_via=quote, safe=':')}"
    period = _period_label(since, until)
    return render(
        request, "analytics.html", user=user, window=window,
        stats=stats, series=series, by_model=by_model, by_user=by_user, by_key=by_key,
        routing=routing, routing_models=routing_models,
        flips=flips, evictions=evictions,
        server_rows=server_rows, speed_min_samples=_SPEED_MIN_SAMPLES,
        speed_min_text_tokens=analytics.SPEED_MIN_TEXT_TOKENS,
        error_classes=error_classes, refusals=refusals,
        bucket_hours=bucket_hours, period=period, note=note,
        period_scope=_period_scope(since, until, window),
        period_in=_period_in(since, until, window),
        view_query=_bounds_query(since, until, window),
        range_url=f"/analytics?{urlencode({'window': window})}" if period else None,
    )


# --------------------------------------------------------------------------- leaderboard
@router.get("/leaderboard")
async def leaderboard_page(
    request: Request,
    metric: str = "",
    board: str = "users",
    model: str = "",
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """Who used the most and who contributed the most, over the accounts that did not opt out.

    Two of the boards rank accounts — one on what they consumed, one (#812, ruled 2026-12-14) on
    what their machines served, whoever held the key — and the rest rank the machines, credentials
    and models behind that traffic, each on one selectable metric.

    The page is admin-wide by construction: a board that showed only the viewer's own corner would
    not rank anything, and the figures it prints are counts and token totals — the same numbers the
    Analytics page already prints for an admin, on a page that exists to answer "who", not "how".
    A non-admin sees the same board, because withholding the ranking from them would mean telling
    them which accounts are above and below their own, and the board answers the question either way.
    The population is the ranked accounts, not the fleet: #651 (ruled 2026-12-13) decided the page says
    that on its own heading and nothing more, so no reader is told that hiding happens.

    Two things are deliberately *not* parameterised here. The opt-out is not a query parameter: an
    account's visibility is a fact about the account, read from its row, and a board that let a
    caller ask for opted-out rows would be a board with no privacy rule in it. And the metric is
    clamped to `analytics.LEADERBOARD_METRICS` rather than passed through to SQL — an unknown value
    falls back to the default and the page says so, because a stale link should show a board rather
    than a 400.

    The window is the same rolling-window / fixed-period pair the Analytics page uses (#351), so a
    figure on this page and a figure on that page over the same range agree rather than each
    carrying its own idea of "the last week". `?window=` is read in the handler, not bound by the
    framework (#771): a value that is not a number of hours falls back to a week and names itself.
    """
    if user is None:
        return RedirectResponse("/login", status_code=303)
    start, until, note = _period(request)
    window, window_note = _window_filter(request, _LEADERBOARD_DEFAULT_HOURS)
    if until is not None:
        window_note = None
    note = _join_notes(window_note, note)
    window = max(1, min(window, analytics.MAX_PERIOD_HOURS))
    since = start or utcnow() - timedelta(hours=window)
    metric = analytics.parse_leaderboard_metric(metric)
    # The boards are named here rather than derived from the query functions, so the links on the
    # page and the reads behind them cannot drift: an unknown `board` falls back to the first.
    boards: dict[str, tuple[str, Any]] = {
        "users": ("users", analytics.leaderboard_users),
        # #812's second way to count accounts: what their machines served, whoever held the key.
        "contributed": ("contributed", analytics.leaderboard_users_contributed),
        "servers": ("servers", analytics.leaderboard_servers),
        "keys": ("keys", analytics.leaderboard_keys),
        "models": ("models", analytics.leaderboard_models),
    }
    if board not in boards:
        board = "users"
    board_label, reader = boards[board]
    # `?model=` narrows every board to one model's traffic, the same narrow question the model board
    # answers for the whole ranked population. Blank means un-narrowed, which is what the page opens on.
    # There is no control that sets it — it is reached from a model's own row elsewhere in the app — but
    # once it is in the query the page says so and every link on it carries it, so a narrowed board
    # cannot be clicked back to a wider one by accident.
    narrowed = model.strip() or None
    rows = await reader(db, since=since, until=until, metric=metric, limit=50, model=narrowed)
    # Which metric the reader asked for, and whether the page had to fall back. `metric_asked` is
    # the raw value so the note can name what was rejected rather than only that something was.
    metric_asked = (request.query_params.get("metric") or "").strip()
    # `?model=` survives every in-page link, the same way the period does through `_bounds_query`:
    # a board reached narrowed stays narrowed when the reader clicks a window, a board or a metric,
    # or the first of those clicks would answer a wider question than the one they asked. Empty when the
    # board is un-narrowed, so no link carries a dangling `&model=`.
    model_query = f"&amp;model={quote(narrowed, safe='')}" if narrowed else ""
    # The graph and the table are the same rows (#990): the bars are the leading entries of `rows`,
    # sized against the leader. Assembled here rather than in the template because "which key of a
    # board row holds this metric's figure" is the analytics module's knowledge — it is the same
    # mapping `LEADERBOARD_METRICS` and `_LEADERBOARD_ORDER` encode for SQL — and a template that
    # restated it would be a third copy to disagree when the next metric lands.
    leaders, ranked_total = analytics.leaders_chart(rows, metric)
    return render(
        request, "leaderboard.html", user=user, window=window, metric=metric,
        metric_asked=metric_asked, metric_fell_back=bool(metric_asked) and metric_asked != metric,
        board=board_label,
        metrics=list(analytics.LEADERBOARD_METRICS),
        leaders=leaders, ranked_total=ranked_total,
        rows=rows, period=_period_label(since, until), note=note,
        period_scope=_period_scope(since, until, window),
        view_query=_bounds_query(since, until, window),
        narrowed_model=narrowed,
        model_query=model_query,
        opt_out=user.hide_from_leaderboard,
        profile_url="/profile#leaderboard",
    )


@router.post("/profile/leaderboard")
async def profile_leaderboard(
    request: Request,
    hide: str = Form(default=""),
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """Set or clear this account's leaderboard opt-out.

    A checkbox posts nothing when unticked, so the form's value is read as "ticked or not" rather
    than as a boolean the browser happens to send: an unticked box has to mean *visible*, not
    "field missing, leave it alone", or the account could never turn the flag back off.
    """
    if user is None:
        return RedirectResponse("/login", status_code=303)
    validate_csrf(request, csrf_token)
    user.hide_from_leaderboard = hide.strip().lower() in ("1", "true", "on", "yes")
    db.add(user)
    await db.commit()
    if user.hide_from_leaderboard:
        message = (
            "You are off the leaderboard: your user row, your servers and your keys are hidden from "
            "every board."
        )
    else:
        message = "You are back on the leaderboard."
    return await _redirect(request, "/profile#leaderboard", category="success", message=message)


@router.post("/profile/blacklist")
async def profile_blacklist_add(
    request: Request,
    # Two forms, one endpoint: the server form posts only `server`, the owner form only `owner`,
    # so a normal submission carries exactly one. A crafted post that carries neither or both is
    # refused in words rather than guessed at — the same door the REST API's schema answers.
    server: str = Form(default=""),
    owner: str = Form(default=""),
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """Add one routing-blacklist exclusion by name (#691).

    Names are resolved the way every name on this router is resolved: case-insensitively, among
    live rows only (#677's fold). An unknown or tombstoned name is refused on the page rather
    than stored as a row that could never act, and blacklisting one's own account as an owner is
    refused for the reason the REST route states: the exclusion exists to keep *another* account's
    fleet out, and a self-row would take the account's own traffic down with no sentence to
    explain it.
    """
    if user is None:
        return RedirectResponse("/login", status_code=303)
    validate_csrf(request, csrf_token)
    # #292's rule, on this page's half of the door (#956): adding an exclusion is producing something
    # new, and `admin/blacklist.py` already refused it over REST, so a parked account could reach its
    # own blacklist only through here. Removing one stays open — that recourse is why the door is
    # unlocked.
    if (resp := await _refuse_suspended_write(request, user, "/profile#blacklist")) is not None:
        return resp

    errors: list[str] = []
    server_wanted = server.strip()
    owner_wanted = owner.strip()
    row: UserBlacklist | None = None
    added_name = ""
    if bool(server_wanted) == bool(owner_wanted):
        errors.append(
            "Name one server or one account to blacklist — the two forms are separate, and this "
            "submission carried neither or both."
        )
    elif server_wanted:
        # Two names, not one `match` rebound per arm (#838's review): the arms resolve different
        # tables, and a single variable mypy has already typed `Server | None` takes a `User | None`
        # in the second arm.
        server_match = (
            await db.exec(
                select(Server).where(
                    func.lower(Server.name) == fold_name(server_wanted),
                    Server.deleted_at.is_(None),
                )
            )
        ).first()
        # #1017: a server the caller cannot see is refused with the same sentence as one that does
        # not exist, so this form cannot distinguish "not live" from "not yours".
        if server_match is None or not await analytics.server_is_visible(
            db, server_match.id, user_id=user.id, is_admin=admin_authority_holds(user)
        ):
            errors.append(f"No server you can see is named \"{server_wanted}\".")
        elif (
            await db.exec(
                select(UserBlacklist).where(
                    UserBlacklist.user_id == user.id,
                    UserBlacklist.server_id == server_match.id,
                )
            )
        ).first() is not None:
            errors.append(f"Server \"{server_match.name}\" is already blacklisted.")
        else:
            row = UserBlacklist(user_id=user.id, server_id=server_match.id)
            added_name = server_match.name
    else:
        owner_match = (
            await db.exec(
                select(User).where(
                    func.lower(User.username) == fold_name(owner_wanted),
                    User.deleted_at.is_(None),
                )
            )
        ).first()
        if owner_match is None:
            errors.append(f"No live account is named \"{owner_wanted}\".")
        elif owner_match.id == user.id:
            errors.append(
                "You cannot blacklist your own account as an owner — the exclusion exists to keep "
                "another account's servers out of your routing. To keep your own servers out of "
                "your own rotation, blacklist them one by one."
            )
        elif (
            await db.exec(
                select(UserBlacklist).where(
                    UserBlacklist.user_id == user.id,
                    UserBlacklist.owner_id == owner_match.id,
                )
            )
        ).first() is not None:
            errors.append(f"Account \"{owner_match.username}\" is already blacklisted.")
        else:
            row = UserBlacklist(user_id=user.id, owner_id=owner_match.id)
            added_name = owner_match.username

    if errors:
        return await _profile_render(request, user, db, errors=errors, status_code=422)

    db.add(row)
    await db.commit()
    if row.server_id is not None:
        message = f"Server \"{added_name}\" is blacklisted: your requests will never route through it."
    else:
        message = (
            f"All of {added_name}'s servers are blacklisted, present and future: your requests "
            "will never route through them."
        )
    return await _redirect(request, "/profile#blacklist", category="success", message=message)


@router.post("/profile/blacklist/remove")
async def profile_blacklist_remove(
    request: Request,
    # Read as text, not bound as `int` (#778/#745's rule for numeric form fields): as a bare
    # `Form(...)` the framework's parse answered a malformed value with JSON where the page came
    # from, and a value the storage cannot hold reached the row lookup. Parsed here, the same
    # sentence answers every way an id can fail to name one of this account's entries — which is
    # what an id that cannot be parsed, or cannot be stored, is.
    entry_id: str = Form(...),
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """Remove one of this account's own exclusions; an entry that is not theirs is refused with a flash.

    The list is private state: an id naming another account's entry — or no entry at all — is the
    same "not found" here as on the REST route, and the page says so rather than rendering a list
    the account cannot act on.
    """
    if user is None:
        return RedirectResponse("/login", status_code=303)
    validate_csrf(request, csrf_token)

    row: UserBlacklist | None = None
    try:
        wanted = int(entry_id.strip())
    except ValueError:
        wanted = None
    if wanted is not None and SQLITE_INT_MIN <= wanted <= SQLITE_INT_MAX:
        row = await db.get(UserBlacklist, wanted)
    if row is None or row.user_id != user.id:
        return await _profile_render(
            request, user, db,
            errors=["That blacklist entry is not yours, or it no longer exists."],
            status_code=422,
        )

    await db.delete(row)
    await db.commit()
    return await _redirect(request, "/profile#blacklist", category="success",
                           message="Blacklist entry removed: those servers are routable again.")


# --------------------------------------------------------------------------- notification channels (#683)
async def _profile_render(
    request: Request,
    user: User,
    db: AsyncSession,
    *,
    errors: list[str],
    status_code: int = 200,
):
    """The profile page with this account's channels on it — the page's one render shape.

    Extracted rather than copied three times: the page's render shape already carries arguments from
    three other tickets, and a seventh that every new handler has to repeat correctly is how a section
    ends up missing from one of them. That is not a hypothetical — #1228 found exactly that failure:
    the five handlers that kept their own calls each forgot `channels`, so the page answered every
    ordinary visit with the empty branch however many channels the account had stored. Every render
    of `profile.html` goes through here now, and a new argument belongs here once, not five times.
    """
    return render(
        request, "profile.html", user=user, errors=errors, status_code=status_code,
        revoked=(await latest_revolutions(db, [user.id] if user.id is not None else [])).get(user.id),
        can_erase=await _has_other_admin(db, user),
        erase_consequence=SELF_DELETE_CONSEQUENCE,
        erase_refusal=LAST_ADMIN_SELF_REFUSAL,
        locale_options=i18n.locale_options(),
        default_locale=get_settings().ui_locale,
        **await _blacklist_view(db, user),
        **await _channels_view(db, user),
    )


async def _channels_view(db: AsyncSession, user: User) -> dict[str, Any]:
    """#683: this account's own channels, for the profile page's one render shape.

    Through `channel_out`, which is the only outward shape a channel has: the target arrives masked and
    the token never arrives at all. A page reading the row directly would print a webhook URL whose path
    **is** the credential, and this page is rendered while the account is signed in — a screen a
    colleague can see over their shoulder, and one that ends up in the screenshot they post somewhere.
    """
    return {"channels": [channel_out(row) for row in await rows_for(db, user.id)]}


@router.post("/profile/channels")
async def profile_channel_add(
    request: Request,
    provider: str = Form(default=""),
    label: str = Form(default=""),
    target: str = Form(default=""),
    # Text, like every field on this page: an empty box posts empty, and the rules below decide whether
    # that is a refusal. A Gotify app token lives here; a Discord form leaves it blank on purpose.
    token: str = Form(default=""),
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """Add one notification channel to this account (#683).

    The rules are `notify/channels.prepare_channel`'s, the same ones the REST route runs, so the page
    cannot accept a target the API would refuse — an account that believes it has a webhook while it has
    configured a URL nothing can dial is worse than an account told to try again.
    """
    if user is None:
        return RedirectResponse("/login", status_code=303)
    validate_csrf(request, csrf_token)
    # #292's rule, on this page's half of the door (#956): a channel is a new thing, and
    # `admin/channels.py` refused it over REST with `require_active_account`, so the Profile page was the
    # only way a parked account could still register an outbound webhook.
    if (resp := await _refuse_suspended_write(request, user, "/profile#channels")) is not None:
        return resp

    try:
        row = await prepare_channel(
            db,
            user_id=user.id,
            provider=provider.strip().lower(),
            label=label,
            target=target,
            token=token,
        )
    except ValueError as exc:  # ChannelRefusal; the wording names what to fix
        return await _profile_render(request, user, db, errors=[str(exc)], status_code=422)

    db.add(row)
    await db.commit()
    return await _redirect(
        request, "/profile#channels", category="success",
        message=(
            f"Channel \"{row.label}\" added. Your own alerts now go there — *Send a test* beside it "
            "confirms the provider answered."
        ),
    )


@router.post("/profile/channels/test")
async def profile_channel_test(
    request: Request,
    # Text rather than `int` (#778's rule for numeric form fields): the framework's parse would answer a
    # malformed value with JSON on a page that came from a form.
    channel_id: str = Form(...),
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """Send one test notification to this account's own channel (#683, under #390's rule).

    The send is the answer: the outcome is what the provider returned, read through the same
    `deliver` a real event travels. Nothing here consults the router-wide Gotify channel — that is
    somebody else's webhook, and this account's button has no business reporting anything about it.
    """
    if user is None:
        return RedirectResponse("/login", status_code=303)
    validate_csrf(request, csrf_token)
    # #292's rule, on this page's half of the door (#956). The button is the part that matters: it dials
    # the stored target, and `POST /admin/api/v1/channels/{id}/test` already refused a parked account,
    # so this was the one route where a suspended account could still make the router POST to a host.
    if (resp := await _refuse_suspended_write(request, user, "/profile#channels")) is not None:
        return resp

    row = await _own_channel(db, channel_id, user.id)
    if row is None:
        return await _profile_render(
            request, user, db,
            errors=["That notification channel is not yours, or it no longer exists."],
            status_code=422,
        )
    outcome, detail = await test_channel(row)
    if outcome == "sent":
        return await _redirect(
            request, "/profile#channels", category="success",
            message=f"Test sent to \"{row.label}\": the provider answered.",
        )
    category = "warn" if outcome == "skipped" else "error"
    return await _redirect(
        request, "/profile#channels", category=category,
        message=f"Test to \"{row.label}\" did not go: {detail}.",
    )


@router.post("/profile/channels/remove")
async def profile_channel_remove(
    request: Request,
    channel_id: str = Form(...),
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """Remove one of this account's channels (#683).

    The row is deleted, not disabled: the ruling named adding and removing a provider, and nothing keys
    off a channel row, so there is no history a tombstone would protect (the reason a client key is
    revoked rather than deleted, #168, does not carry here).

    Another account's id answers the same "not yours" sentence an unknown id does — and an
    administrator's id answers it too, which is #683's override of #141. Nothing on this path reads
    `user.is_admin`.
    """
    if user is None:
        return RedirectResponse("/login", status_code=303)
    validate_csrf(request, csrf_token)

    row = await _own_channel(db, channel_id, user.id)
    if row is None:
        return await _profile_render(
            request, user, db,
            errors=["That notification channel is not yours, or it no longer exists."],
            status_code=422,
        )
    label = row.label
    await db.delete(row)
    await db.commit()
    return await _redirect(
        request, "/profile#channels", category="success",
        message=f"Channel \"{label}\" removed. Nothing is delivered there any more.",
    )


async def _own_channel(db: AsyncSession, raw_id: str, user_id: int) -> NotifyChannel | None:
    """The channel this account owns that `raw_id` names, or None for every way it can fail.

    One answer for all three shapes — not a number, outside what the storage can hold, or not this
    account's — because the page's remedy is the same sentence for all of them, and because separating
    them would tell a caller which ids exist. `user.is_admin` is never read.
    """
    try:
        wanted = int(raw_id.strip())
    except ValueError:
        return None
    if not SQLITE_INT_MIN <= wanted <= SQLITE_INT_MAX:
        return None
    row = await db.get(NotifyChannel, wanted)
    return row if row is not None and row.user_id == user_id else None


async def _deployment_channel(db: AsyncSession, raw_id: str) -> NotifyChannel | None:
    """The deployment's channel `raw_id` names, or None for every way it can fail (#1230).

    The mirror of `_own_channel` with the sentinel inverted: only a row with `user_id IS NULL` is the
    deployment's, and an account's channel id answers the same "not the deployment's" sentence an
    unknown id does — the Settings card's remedy is one sentence for all of them.
    """
    try:
        wanted = int(raw_id.strip())
    except ValueError:
        return None
    if not SQLITE_INT_MIN <= wanted <= SQLITE_INT_MAX:
        return None
    row = await db.get(NotifyChannel, wanted)
    return row if row is not None and row.user_id is None else None


# --------------------------------------------------------------------------- request log (§11)
MAX_TEXT_MATCH_LEN = 128
"""The `q` box's bound (#764), and why a filter box has one at all.

`q` matches four columns with `ILIKE '%…%'`, which no index serves, so one submit is a scan of the
window. The cost is already the page's to take — but an *arbitrarily long* string is the worst case
of it, and #338's 140k-row day made every submit of one noticeably slow. 128 characters is several
times the longest model id, server name, key label or username this router has seen, so nothing
honest is refused; what is refused is a wall of text pasted into a search box.
"""


@router.get("/requests")
async def requests_page(
    request: Request,
    error_class: str | None = None,
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    if user is None:
        return RedirectResponse("/login", status_code=303)
    # #351: the same period the Analytics bars link to, so the attempts listed here are the ones
    # the bar the operator clicked counted — the page used to be pinned to "last N hours" alone.
    start, until, note = _period(request)
    # #771: `window` and `errors_only` are read here rather than bound by the framework, so a value
    # the reader mistyped is the page's own fallback with that value named, not a page of JSON.
    window, window_note = _window_filter(request)
    if until is not None:
        window_note = None  # the period replaced the window, so nothing fell back
    errors_only, errors_note = _q_flag(request, "errors_only", noun=_FLAG_NOUN,
                                       fallback="listing every attempt, not only the failed ones")
    # #764: the filter parameters join the same rule. They were bound by FastAPI when this surface
    # landed, so `?key_id=abc` answered with a 422 JSON page and lost the list, the chips and the
    # navigation with it — the failure #771 is about, on the one page that grew the most filters.
    server_id, server_note = _q_id(request, "server_id", noun="a number",
                                   fallback="listing every server")
    key_id, key_note = _q_id(request, "key_id", noun="a number",
                             fallback="listing every key")
    user_id, user_note = _q_id(request, "user_id", noun="a number",
                               fallback="listing every account")
    model = (request.query_params.get("model") or "").strip() or None
    q = (request.query_params.get("q") or "").strip() or None
    note = _join_notes(window_note, errors_note, server_note, key_note, user_note, note)
    window = max(1, min(window, 24 * 30))
    since = start or utcnow() - timedelta(hours=window)
    scope = None if admin_authority_holds(user) else user.id
    # #764: filter parameters become URL parameters so a filtered view is bookmarkable.
    server_ids = [server_id] if server_id is not None else None
    # `q` is a four-way `ILIKE '%…%'` over the ledger, which no index serves, so one submit is a
    # full scan of the window. A long string is the worst case of a cost the page cannot bound
    # itself, and #338's 140k-row day made each submit of one noticeably slow, so the box is
    # capped rather than trusted with the query. The cap is generous — a model id, a server name or
    # a username is a handful of characters — and over-long input is refused rather than truncated,
    # because a truncated match would silently narrow to a different set than the one typed.
    if q is not None and len(q) > MAX_TEXT_MATCH_LEN:
        q = None
        q_refused = True
    else:
        q_refused = False
    requests = await analytics.recent_requests(
        db, since=since, until=until, user_id=scope, limit=100, errors_only=errors_only,
        error_class=error_class,
        server_ids=server_ids, key_id=key_id, user_filter=user_id, model=model, text_match=q,
    )
    period = _period_label(since, until)
    # #764: fetch filter options for the dropdowns. A non-admin sees only their own keys/users
    # (#206 privacy boundary); an admin sees everything.
    filter_servers, filter_keys, filter_users, filter_models = await _filter_options(
        db, user, since
    )
    return render(
        request, "requests.html", user=user, window=window, requests=requests,
        errors_only=errors_only, period=period, note=note, error_class=error_class,
        period_in=_period_in(since, until, window),
        view_query=_bounds_query(since, until, window),
        range_url=f"/requests?{urlencode({'window': window})}" if period else None,
        filter_servers=filter_servers, filter_keys=filter_keys,
        filter_users=filter_users, filter_models=filter_models,
        server_id=server_id, key_id=key_id, user_id=user_id, model=model, q=q,
        q_refused=q_refused, q_max_len=MAX_TEXT_MATCH_LEN,
        period_from=_utc_stamp(since) if period else None,
        period_to=_utc_stamp(until) if until else None,
    )


# --------------------------------------------------------------------------- one request (#408)
@router.get("/requests/{log_id}")
async def request_detail_page(
    request: Request,
    log_id: RowId,
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """One ledger row and everything the router decided about it, including the shadow verdicts.

    The listing shows a row's outcome; it has never shown the counterfactuals. A refused request carries
    which depth of admission ruled every host out (#341), what a fleet-wide queue would have chosen
    instead (#315), and whether that machine could really have started the model it preferred (#397) —
    all written, all invisible. The digest says how often a shadow found something; this page is where a
    single strange row gets explained.

    Visibility is the listing's scope rule, so a row that exists but belongs to someone else answers the
    same sentence as a row that does not, mirroring REST's 404 rather than saying which of the two it
    was — the pattern `tokens_revoke` and `keys_revoke` set. #206's masking is about what a server owner
    may *see*; advertising that a particular row id exists is a different question, and it is not
    answered here either.
    """
    if user is None:
        return RedirectResponse("/login", status_code=303)
    row = await analytics.request_detail(db, log_id=log_id, user_id=None if admin_authority_holds(user) else user.id)
    if row is None:
        return await _redirect(request, "/requests", category="error", message="Request not found.")
    return render(request, "request_detail.html", user=user, row=row)


# --------------------------------------------------------------------------- routing digest (#408)
# The queue work that lands next (#381's lease, #393's pool, #411's calibration) is sized from
# measurements, and the deployment producing those measurements is a container nobody can shell into.
# So `/digest` is the surface that makes the shadows readable at all: one window, every shadow verdict,
# the wait and load distributions, per machine and per name — and the same block as plain text, because
# the reader on the other side of a container deployment is a chat window with an agent in it, not a
# metrics stack. Admin-only by decision: these are fleet-wide counts, and the page deliberately shows no
# request bodies, no key names and no identities, so there is nothing here a scoped viewer could read
# from the listing anyway.
# The switches the verdict sections depend on, printed beside the numbers because "judged 0 rows" and
# "this switch is off" are one figure and two different facts (#66).
_DIGEST_SWITCHES = (
    ("shared backlog", "backlog_shadow_enabled"),
    ("pin displacement", "pin_flip_shadow_enabled"),
    ("chain reconstructability", "chain_shadow_enabled"),
    ("chain re-home", "chain_rehome_enabled"),
    ("eviction", "model_evict_shadow_enabled"),
    ("rotation lease", "lease_shadow_enabled"),
    ("start now or wait", "warm_wait_shadow_enabled"),
    ("residency", "conv_shadow_enabled"),
    ("conversation telemetry", "conv_telemetry_enabled"),
)


def _shadow_switches() -> dict[str, bool]:
    """The shadow kill switches as the digest should name them, read from the live settings."""
    settings = get_settings()
    return {label: bool(getattr(settings, key, False)) for label, key in _DIGEST_SWITCHES}


async def _read_digest(request: Request, db: AsyncSession) -> dict[str, Any]:
    """One window's digest: the numbers, their plain text, and the same period labels the other pages use.

    One function because the page and `/digest.txt` must not be able to disagree — which is why it reads
    `?window=` itself rather than taking it as an argument. The text is computed here rather than in the
    template so the block a viewer reads, the block the clipboard receives, and the block a script
    fetches are literally the same string.

    A `?window=` the reader mistyped (#771) joins the period note into the page's one warning line, and
    is dropped when a fixed `?from=&to=` period is in force because then the window was replaced, not
    substituted. It also goes inside the text block: this block is pasted into tickets and chat windows
    (#408), and a block that says "the last 24 hours" while describing something else is the silent
    substitution #229 refuses.
    """
    window, filter_note = _window_filter(request)
    window = max(1, min(window, 24 * 30))
    # #351's period handling, so an Analytics-style link and the window chips ask the same question.
    start, until, period_note = _period(request)
    if until is not None:
        filter_note = None
    note = _join_notes(filter_note, period_note)
    since = start or utcnow() - timedelta(hours=window)
    data = await analytics.routing_digest(db, since=since, until=until, user_id=None)
    # #413's measured block comes from its own table, and is passed separately for the same reason it
    # is printed separately: these are costs an operator asked for, not costs traffic paid.
    measured = await benchmark.measured_facts(db, since=since, until=until)
    return {
        # Only the rendered block and the period labels go to the template: the numbers themselves are
        # in the text, and a second rendering of them from the dict would be a second answer to the
        # same question for a reviewer to reconcile.
        "digest_text": digest_text(data, period=_period_in(since, until, window),
                                   switches=_shadow_switches(), measured=measured,
                                   registry=conversation_registry.snapshot(), note=note),
        "window": window,
        "note": note,
        "period": _period_label(since, until),
        "period_in": _period_in(since, until, window),
        "view_query": _bounds_query(since, until, window),
        "range_url": f"/digest?{urlencode({'window': window})}" if until else None,
    }


@router.get("/digest")
async def digest_page(
    request: Request,
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """The routing digest page: the numbers, in a block with a Copy button over it.

    Admin-only (`_require_admin_page`, so a suspended admin loses it like Users and Settings).
    """
    denied = await _require_admin_page(request, user)
    if denied is not None:
        return denied
    return render(request, "digest.html", user=user, **(await _read_digest(request, db)))


@router.get("/digest.txt")
async def digest_text_page(
    request: Request,
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """The same digest as a `text/plain` document, for a `curl` or a browser's "view source".

    Kept as a route rather than only as the page's `<pre>` because the thing being measured is a fleet
    the operator cannot log into: a single GET with an admin cookie and no HTML is the shortest path from
    that container to an answer, and it is the one form that survives being pasted into a ticket.
    """
    denied = await _require_admin_page(request, user)
    if denied is not None:
        return denied
    bundle = await _read_digest(request, db)
    return PlainTextResponse(bundle["digest_text"])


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
    if not admin_authority_holds(user):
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


def _tri_state(value: str | None) -> bool | Literal["family"]:
    """One of the three positions of a lever that has a family default: on, off, or "family".

    A select, not a checkbox: an unchecked box cannot say "hand it back", and the third position is the
    one every server row starts in (#434 — ruling 23215 makes the default per engine family, not one
    value for the fleet). Anything the form did not render reads as "family", which is harmless on the
    only surface that ignores it: a foreign server's disabled select submits nothing, and the save route
    treats that as *not touching the owner's column* rather than as a reset.
    """
    word = (value or "").strip().lower()
    if word in {"on", "true", "1", "yes"}:
        return True
    if word in {"off", "false", "0", "no"}:
        return False
    return "family"


def _enum_choice(enum, value: str | None, label: str) -> tuple[Any, str | None]:
    """The enum member a submitted form field names, or the sentence refusing the one that names none.

    Returns `(member, None)`, `(None, None)` when the field said nothing (empty, so the caller applies
    its own default or leaves the row alone), and `(None, sentence)` for a value that names none. The
    sentence lists the accepted values off the enum itself, so it cannot go stale when a value is added.

    This is the server settings form's guard (#141), shared: that handler wrapped each of its three enum
    fields in `try/except ValueError` and flashed `Unknown share scope 'everyone'.`, while the profile
    routes called the constructors bare — a bogus `strategy` was a 500 page, and a bogus `share_scope`
    was *worse*, because it flashed "Profile updated." over a sharing change that had not happened (#660).
    Sharing state is the last place a silent fallback earns keep.

    Case and surrounding space are tolerated, following the ruling #659 made for `?format=`: a form field
    is where a caller cannot see what it submitted, and `Fastest` names one thing. Refusing it would be a
    refusal nobody can act on without reading the source.
    """
    text = (value or "").strip().lower()
    if not text:
        return None, None
    try:
        return enum(text), None
    except ValueError:
        accepted = " or ".join(repr(member.value) for member in enum)
        return None, f"Unknown {label} {text!r}: expected {accepted}."


def _form_number(
    model: type[BaseModel], field: str, raw: str | None, *, required: bool = False
) -> tuple[Any, str | None]:
    """The number a numeric form field means, or **the REST door's own sentence** refusing it (#745).

    Returns `(value, None)` for a value the door accepts, and `(None, sentence)` for one it refuses,
    the sentence being pydantic's from `model` — `max_concurrent: Input should be less than or equal
    to 64` — so the web form and `PATCH /admin/api/v1/servers/{id}` cannot tell two stories about the
    same field, and a bound that moves in `schemas/admin.py` moves the flash with it.

    This is `_parse_token_expiry`'s rule (#60: *"a browser post and a JSON body refuse the same value
    with the same words"*) read off the door instead of hand-copied from it, applied to the two forms
    that never got it. Measured on `devnext` before this helper existed: `1e2` — which a
    `<input type=number>` really does submit — was FastAPI's JSON 422 rendered as a page of raw JSON,
    with the card gone and nothing naming the box, while a letter in the neighbouring `share_scope`
    select was a flash naming the value; and `max_concurrent=0` answered **"Server updated."** and
    stored 1 where the REST door *at that time* answered 422 naming the bound. #660 and #661 removed
    that shape from the profile and Costs forms. (#697 has since made `0` a meaningful value — it
    means unlimited — so both doors now accept it, and the reading-off is what keeps them agreeing
    about that too.)

    A field that arrived **empty** cannot be told from one the request omitted: FastAPI 0.165 reports an
    empty form value as `missing`, so both reach this helper as `None` — measured, not assumed. What
    happens then is the field's own binding. `required=True` refuses it with the door's `Field required`
    sentence, which is what the server card wants: that form writes replace semantics for every field it
    renders, so reading an empty cap as "leave it alone" would flash success for an edit that did not
    happen. With no `required`, `None` is what the REST door itself was not given, and the model's default
    stands. Either way the answer stays a flash on the page rather than a page of JSON — trading a loud
    failure for a quiet success is the mistake #660 refused, and the fix removes the JSON, not the noise.
    """
    if required and raw is None:
        return None, f"{field}: Field required"
    try:
        parsed = model(**{field: raw})
    except ValidationError as exc:
        error = exc.errors()[0]
        return None, f"{field}: {error['msg']}"
    return getattr(parsed, field), None


def _form_word(field: str, raw: str | None) -> tuple[str, str | None]:
    """The text a **mandatory** form field means, or the page's own sentence refusing it (#755).

    FastAPI 0.165 reports an empty form value as `missing` — the same fact #745 measured for a number
    — so a field bound as `Form(...)` never shows its handler a cleared box: the framework answers its
    JSON 422, and a browser renders that as a page of JSON, with the card gone, the other edits on it
    gone, and no sentence naming the box. Binding the field as `str | None` and refusing the blank
    here moves the answer onto the page while keeping the refusal as loud as #660 required.

    A value of only spaces is the same refusal. It is *not* blank to the framework, so it used to
    reach the handler and be swallowed by a `raw.strip() or <previous value>` fallback: the card
    flashed **"Server updated."** over an edit that had not happened, which is the quiet success #660
    refused. One sentence covers both shapes: `<field>: Field required`, the wording
    :func:`_form_number` already uses, so the fields that refuse a blank refuse it alike.
    """
    text = (raw or "").strip()
    if not text:
        return "", f"{field}: Field required"
    return text, None


def _form_length(model: type[BaseModel], field: str, text: str) -> str | None:
    """Refuse text that this surface's **own REST door** refuses for length, in the door's words (#756).

    #745 read the numeric bounds off `schemas/admin.py` so a page could not clamp what the door
    refused. Text fields were left with only their shape checks — the slug pattern, uniqueness — so the
    length lived solely in the door model, and the measured result was a page that created a
    200-character server slug (the public-id prefix, so it appears in front of every model id on that
    machine) while `PATCH /admin/api/v1/servers/{id}` answered that same row with
    `String should have at most 120 characters`. One number, two doors: a page that copies the figure
    is a page that drifts the first time the figure moves.

    Only a too-long value is borrowed from the door, and only for the field asked about. The shape rules
    stay this surface's own: `ServerCreate`'s slug validator raises the same `SLUG_HINT` a page already
    flashes but with the door's prefix, and the grandfathered-name rule — a stored name with spaces may
    stay — lives in the handler rather than the model, so taking every error here would rewrite
    refusals this surface has already chosen. `string_too_long` is the one no page has wording for.
    """
    try:
        model(**{field: text})
    except ValidationError as exc:
        for error in exc.errors():
            if error["loc"] == (field,) and error["type"] == "string_too_long":
                return f"{field}: {error['msg']}"
    return None


async def _owned_server(
    server_id: int, user: User, db: AsyncSession, *, include_deleted: bool = False
) -> Server | None:
    server = await db.get(Server, server_id)
    if server is None or (server.owner_id != user.id and not admin_authority_holds(user)):
        return None
    if server.deleted_at is not None and not include_deleted:
        return None
    return server


async def _render_servers(
    request, user, db, *, command=None, created_name=None, renamed_from=None, status_code=200,
    status="all", enabled="all", share_q="", nested_notice=None, nested_refused=False,
    router_url_derived=False, router_url_insecure=False,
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
    # #434: the stream-and-reassemble lever per card — the verdict in effect and the sentence naming whose
    # it was. Computed here because the column's third state (nobody has overridden it) resolves through
    # the engine family's adapter, and reading a registry is not the template's job.
    stream_states = {s.id: stream_to_upstream_state(s) for s in servers}
    # #693: the sharing schedule per card. Two facts, both read through the same functions the admission
    # door reads, so a card and a refusal cannot disagree about one blob: the windows for the builder, and
    # whether another account may route *at this instant* for the badge (ruling 23305 ¶3 — "outside it shows
    # not-shared, so the badge never claims a sharing that is not active at the moment it is read"). The
    # open/closed answer is deliberately not cached across requests: a schedule has no clock of its own, and
    # a badge that lags by a page load is the wrong instrument for a rule that turns on and off all day.
    share_hours = {s.id: share_windows.payloads_of(s.share_windows_json) for s in servers}
    share_hours_open = {s.id: share_windows.shared_now(s.share_windows_json) for s in servers}
    # #197: the route matrix, read-only. An empty view is the state "the battery has never run here",
    # which the card renders as *not measured* rather than as a row of refusals (#239's rule for
    # protocols, carried onto the new dimension). Everything the card shows is built here from the stored
    # verdicts — each one's evidence, the probe stamp and the key caveat — because a badge has to say how
    # it was reached (#197 comment 8060's item 4) and reading a storage shape is not the template's job.
    # #332: one query for the page's whole fleet, assembled into the document `matrix_view` reads.
    # Nothing on this page can write those rows: discovery's fingerprint cycle is their only writer.
    matrices = await load_matrices(db, [s.id for s in servers])
    route_matrix_map = {s.id: matrix_view(matrices.get(s.id, "{}")) for s in servers}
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
    # #626: what each live tunnel agent reported about its own build, read from the in-process registry
    # rather than the database — it is a property of the connection that is up right now. A server whose
    # tunnel is down, or whose agent predates the field, is simply absent from this map: the card says
    # nothing, which beats showing the build that happened to be connected before the link dropped.
    # Display-only on purpose. The value is written by the machine it describes, so it is telemetry about
    # what that host claims, never evidence for a decision — `tests/test_agent_build_report.py` keeps it
    # out of the routing and admission modules, and the card's tooltip says the same thing in one sentence.
    agent_builds = {}
    for s in servers:
        reported = registry.agent_build(s.id)
        if reported is not None:
            agent_builds[s.id] = reported
    # #125: recent failed attempts per server, for the card mini-tables. The 24 h window is
    # fixed — a card answers "what did this server fail on recently?", independent of filters.
    server_errors = await analytics.recent_errors(
        db, since=utcnow() - timedelta(hours=24), user_id=None if admin_authority_holds(user) else user.id
    )
    owner_ids = {s.owner_id for s in servers}
    owner_rows = (
        list((await db.exec(select(User).where(User.id.in_(owner_ids)))).all()) if owner_ids else []
    )
    # #489 put the name back on a shared card, so this map serves that chip as well as the sharing
    # editor's "exclude the owner" rule.
    owner_by_id = {u.id: u for u in owner_rows}
    # #292: which cards belong to an account that cannot route. Nothing about those server rows has
    # changed — a suspension excludes them from candidacy rather than switching them off — so the
    # page has to say it, or an owner reads an unchanged card as a broken engine and a grantee sees
    # a route that quietly answers 403. The owner's username travels only to that owner and to an
    # admin, which is #206's read rule: a grantee needs to know the route is parked, not whose
    # account did it.
    parked_owners = {
        s.id: (owner_by_id[s.owner_id].username if s.owner_id in owner_by_id else None)
        if (admin_authority_holds(user) or s.owner_id == user.id)
        else None
        for s in servers
        if not account_may_route(owner_by_id.get(s.owner_id))
    }
    # #489: the name on a shared card. #206 had this branch say "shared" and nothing more, on the
    # reasoning that pairing an identity with a server the viewer has no rights on is what the REST
    # surface refuses; the maintainer's ruling is that a grantee spends this machine's capacity and
    # may want to know whose, and an account that would rather not be identified need not share.
    # Names only, for the servers a viewer neither owns nor is an admin over — and only because
    # `shared_owners` feeds the chip beside those cards, not because a grantee can act on it:
    # `GET /admin/api/v1/servers/{foreign_id}` still answers 404, and every operating field on the
    # row stays withheld (#206's read rule is unchanged apart from this name).
    shared_owners = {
        s.id: (owner_by_id[s.owner_id].username if s.owner_id in owner_by_id else None)
        for s in servers
        if not (admin_authority_holds(user) or s.owner_id == user.id)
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
        if s.id is None or (s.owner_id != user.id and not admin_authority_holds(user)):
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
        ) = await _share_candidates(db, q=share_q, exclude_rows=exclude_rows, is_admin=admin_authority_holds(user))
    # #202: average tokens/sec per (server, model) for the card model tables, over the same fixed
    # window the recent-error mini-tables use (a card answers "what does this model do here?").
    # The report's own gates travel with it, so the card prose states the same ones the numbers
    # were computed with (#216).
    model_speeds, _bare_speeds, speed_report = await _speed_maps(db, user)
    speed_min_samples = speed_report["min_samples"]
    speed_min_text_tokens = speed_report["min_text_tokens"]
    # #413: the measured column beside those observed ones, for the cards this viewer may act on. Same
    # scope as the eight-column table above — a benchmark figure describes how an owner runs their
    # engine, so it is #206's read rule that a grantee does not get it.
    benchmark_facts = await _benchmark_cells(
        db, [s.id for s in servers if s.id is not None and (admin_authority_holds(user) or s.owner_id == user.id)]
    )
    # #204: the shared per-server stat set, so this page shows runtime state as well as config.
    # Same fixed window as the model speeds and the recent-error tables above.
    server_rows = await analytics.server_rollup(
        db, since=utcnow() - timedelta(hours=_SPEED_WINDOW_HOURS),
        user_id=user.id, is_admin=admin_authority_holds(user), min_samples=speed_min_samples,
    )
    # #243 D: an owner reads their card to find out whether somebody else got at their server. One
    # query for the whole page, newest edit per server. Only the owner is told: rows are filtered to
    # servers they own, so a grantee never reads another account's operating history (#206's read
    # rule), and an owner's own edits write no rows, so a clean server carries no line.
    owned = [s for s in servers if s.owner_id == user.id and s.id is not None]
    admin_edits = await latest_edits(
        db,
        [s.id for s in owned],
        # #978: the owner's dismiss stamp per server, so a line they have dismissed stays gone until
        # somebody edits the machine again. Only servers they own carry a stamp, because only they can
        # see the line.
        {s.id: s.edits_acknowledged_at for s in owned if s.edits_acknowledged_at is not None},
    )
    return render(
        request, "servers.html", user=user, servers=servers, models=models,
        server_rows=server_rows,
        admin_edits=admin_edits,
        share_selected=share_selected,
        share_candidates=share_candidates, share_remaining=share_remaining,
        share_more=share_more, share_q=share_q,
        model_selections=selections, model_availabilities=availabilities, model_counts=model_counts,
        parked_owners=parked_owners,
        shared_owners=shared_owners,
        model_speeds=model_speeds, speed_hours=_SPEED_WINDOW_HOURS,
        speed_min_samples=speed_min_samples, speed_min_text_tokens=speed_min_text_tokens,
        # #413: measured costs, in their own column beside the observed ones above.
        benchmark_facts=benchmark_facts,
        protocols_map=protocols_map,
        stream_states=stream_states,
        # #693: the sharing schedule (the builder's rows) and whether it is open now (the badge).
        share_hours=share_hours, share_hours_open=share_hours_open,
        # #626: what each live tunnel agent reported about its own build (the `agent …` tag).
        agent_builds=agent_builds,
        # #197: the route matrix's read-only view (the badge row on the card).
        route_matrix_map=route_matrix_map,
        node_preference=NODE_PREFERENCE,
        command=command, created_name=created_name, renamed_from=renamed_from,
        router_url_insecure=router_url_insecure,
        router_url_derived=router_url_derived,
        router_url_warning=PUBLIC_URL_DERIVED_WARNING,
        # #296: the nested-router outcome, said at the action rather than three minutes later on a tag.
        nested_notice=nested_notice, nested_refused=nested_refused,
        suggested_name=suggested_server_name(),
        # #346: the Display name box's placeholder and the regenerate button's answer are the space-joined
        # pair, not the slug suggestion above. Same words, different join, because this box is a label.
        suggested_label=suggested_display_name(),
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
    server_id: RowId,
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


@router.post("/servers/{server_id}/edits/dismiss")
async def server_edit_dismiss(
    request: Request,
    server_id: RowId,
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """#978: stamps "I have read the administrator's changes to this machine" on the owner's server.

    Owner only, not owner-or-admin. The card's line exists so an owner learns that somebody else
    touched their machine; an administrator clearing it for them would remove the notice before the
    person it is addressed to has read it, which is the opposite of what #243 D ruled. An administrator
    who wants to see the trail has the trail page and the REST door, and needs no stamp.

    Writes one timestamp and nothing else. The recorded rows are audit (#243 D) and stay readable
    everywhere; a dismiss that cleared nothing says so with an `info` flash rather than claiming a
    success the reader cannot see, the pattern `clear_sign_in_failures` uses.
    """
    if user is None:
        return RedirectResponse("/login", status_code=303)
    validate_csrf(request, csrf_token)
    server = await _owned_server(server_id, user, db, include_deleted=True)
    if server is None:
        return await _redirect(request, "/servers", category="error", message="Server not found.")
    if server.owner_id != user.id:
        return await _redirect(
            request, "/servers", category="error",
            message="Only the owner can dismiss this notice. The changes are recorded either way — "
                    "you can read the full trail, but clearing the alert is the owner's decision.",
        )
    sid = server.id
    if sid is None:
        return await _redirect(request, "/servers", category="error", message="Server not found.")
    latest = await latest_edits(db, [sid])
    if not latest:
        # Nothing to acknowledge: an owner's own edits write no rows, so a clean card never shows the
        # line and reaching here means the card changed under the click.
        return await _redirect(
            request, "/servers", category="info",
            message="There is nothing to dismiss on this server — no administrator has changed it.",
        )
    server.edits_acknowledged_at = utcnow()
    await db.commit()
    return await _redirect(
        request, "/servers", category="success",
        message=f"Hid the notice about {latest[sid]['actor_name']}'s changes. A later change "
                "to this server shows it again.",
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


@router.get("/labels/name-suggestion")
async def label_name_suggestion(
    request: Request,
    user: User | None = Depends(get_current_user),
):
    """#346: one fresh `<Verb> <Creature>` **label** as JSON, for the boxes that are not ids.

    Deliberately not the same route as `/servers/name-suggestion`, and deliberately without a
    database round trip: this answer fills the instance-name box on Settings → Branding and a
    server's Display name box, neither of which is a namespace prefix. A server name has to be free
    against both halves of `<prefix>/<rest>` and walk the `-2` counter; a label cannot collide, so
    asking the database would invent a check that means nothing and cost a query per click.

    Space-joined for the same reason (`names.suggested_display_name`): these fields take spaces, and
    the dashed form reads like a hostname in a box whose hint invites `Studio Mac`. Session cookie or
    Bearer admin token like every handler here, and nothing is written — the value lands in the box
    only when the operator saves the form.
    """
    if user is None:
        return JSONResponse({"detail": "login required"}, status_code=401)
    return JSONResponse({"name": suggested_display_name()})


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
        db, q=q, exclude_rows=exclude_rows, is_admin=admin_authority_holds(user)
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
    label = display_name.strip()
    # #756: the door owns the length, so this page reads it off the door. A blank is never too long —
    # blank name means "generate one" (#207) and blank label means "no label" — so only a value the
    # operator actually typed is offered to the model.
    for over_long in (
        _form_length(ServerCreate, "name", name) if name else None,
        _form_length(ServerCreate, "display_name", label) if label else None,
    ):
        if over_long is not None:
            return await _redirect(request, "/servers", category="error", message=over_long)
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
    else:
        # #951: this route prints the value back as the agent command, and the form accepted anything for a
        # tunnel row. Loopback stays fine — the shape guard is about quotes and metacharacters, not address.
        try:
            validate_tunnel_engine_url(engine_url)
        except ValueError as exc:
            return await _redirect(
                request, "/servers", category="error", message=f"Unsafe engine URL: {exc}"
            )

    token = None
    engine_key = upstream_api_key.strip() if upstream_api_key else ""
    tunnel_insecure = tunnel_router_url_insecure(get_settings(), request) if mode == ConnectMode.tunnel else False
    server = Server(
        owner_id=user.id,
        name=name,
        # #207: label if the operator gave one; blank leaves the row without a label so the card
        # keeps rendering the slug.
        display_name=label or None,
        connect_mode=mode,
        engine_url=engine_url,
        # #284/#1039: guard verdict for direct rows; ws:// ROUTER_URL scheme for tunnel rows.
        insecure_transport=(verdict.insecure_transport if verdict is not None else tunnel_insecure),
        engine_address_public=bool(verdict and verdict.public),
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
        # #413: a newly registered server is measured as it arrives, in the background (#413's
        # 2026-12-11 ask: "Benchmark servers button and on adding/updating").
        if server.enabled:
            benchmark.schedule_auto_benchmark(server.id, user_id=user.id)
        nested_refused = nested_router_verdict(server) == NESTED_REFUSED
        nested_notice = nested_router_notice(nested_router_verdict(server))
        command = None
    else:
        command = generate_docker_command(get_settings(), token, engine_url, request, server.name, server.id)
    _, derived = tunnel_ws_url_with_source(get_settings(), request) if command else (False, False)
    return await _render_servers(request, user, db, command=command, created_name=name,
                                 renamed_from=renamed_from, nested_notice=nested_notice,
                                 nested_refused=nested_refused,
                                 router_url_derived=derived,
                                 router_url_insecure=bool(command and tunnel_router_url_insecure(get_settings(), request)))


@router.post("/servers/{server_id}")
async def servers_update(
    request: Request,
    server_id: RowId,
    # #755: text, not `Form(...)`, for the three mandatory boxes on this card. FastAPI 0.165 reports an
    # empty form value as *missing*, so a box the operator cleared was answered by the framework with a
    # page of JSON — the card gone, the other edits on it gone, nothing naming the box — while the same
    # card refused a bad `share_scope` *value* with a flash. #745 ruled this shape for the numeric box
    # below; `None` is refused with `_form_word`'s sentence before anything is read or mutated.
    name: str | None = Form(default=None),
    # #207: label, replace semantics like the other settings on this form: the field always
    # renders, so a blank submit clears the label and the card falls back to the slug.
    display_name: str = Form(default=""),
    # #243 A: a blank value means "unchanged". The owner's form always renders the field; the reduced
    # form an admin sees for someone else's server omits it, because re-pointing the engine is the
    # owner's decision — and a crafted POST naming a different URL is refused below.
    engine_url: str = Form(default=""),
    # #745: text, not `int`. The type FastAPI bound this field to decided what a *malformed* value
    # answered — FastAPI's JSON 422, which a browser shows as a page of JSON, with the card gone and no
    # sentence naming the box — while the same card refused a bad `share_scope` with a flash. It is read
    # through `ServerUpdate`, the REST door's model, so `0` and `65` are refused with that door's words
    # rather than clamped into 1 and 64 behind "Server updated." It stays mandatory: an omitted or
    # cleared value is refused loudly, not taken as "leave the cap alone", because this card writes
    # replace semantics for every field it renders. The loudness just moves from a page of JSON to the
    # page's own flash.
    max_concurrent: str | None = Form(default=None),
    node_type: str | None = Form(default=None),
    share_scope: str | None = Form(default=None),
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
    # #439: conversation residency checkbox — same replace semantics as the #98 and #139 boxes:
    # checked → True, absent (unchecked) → False. Owner-only on a foreign server, where the
    # authority rule below additionally refuses switching it *on*: it spends that owner's other
    # callers' waiting time.
    residency_enabled: str | None = Form(default=None),
    # #434: the stream-and-reassemble lever, a select rather than a checkbox because its third state is
    # an answer — `family` hands the decision back to what the engine family's probe measured, and
    # `on`/`off` are the operator's override in either direction. Owner-only on a foreign server, where the
    # authority rule below additionally refuses switching it *on*: it changes how that owner's engine is
    # asked, which is their call and not an administrator's.
    stream_to_upstream: str | None = Form(default=None),
    # #693: the sharing schedule, as the builder's rows. FastAPI binds *names*, and a card cannot declare a
    # name per row when JavaScript adds rows, so the row number travels inside the day tick's value
    # (`"2:1"` = row 2, Tuesday) while the two time lists arrive in document order: index *i* of each list is
    # row *i*. `share_window_tz` and `share_window_offset` are what the browser knows about its own clock —
    # the zone name first, and the numeric offset as the fallback when this router's tz database does not
    # know that name (an unresolved name with no fallback would store the owner's wall-clock times as UTC and
    # slide their hours). A browser without JavaScript sends none of the three, and its times mean UTC.
    #
    # `share_hours_form` is the marker saying this card *rendered* the builder. Without it an absent schedule
    # is ambiguous between "the owner turned the hours off" and "this page was open before the feature
    # existed", and the second reading would clear somebody's windows on a save that never mentioned them
    # (#660's quiet success, one field later).
    share_hours_form: str | None = Form(default=None),
    share_hours_on: str | None = Form(default=None),
    share_window_day: list[str] = Form(default=[]),
    share_window_start: list[str] = Form(default=[]),
    share_window_end: list[str] = Form(default=[]),
    share_window_tz: str | None = Form(default=None),
    share_window_offset: str | None = Form(default=None),
    # There is no protocol field on this form (#239): what the engine speaks is reported, not set.
    # A crafted POST naming `protocols` therefore binds to nothing and cannot write the column.
    # #243: the marker saying this POST came from the full settings form. An admin editing someone
    # else's server gets a form whose owner-only fields render **disabled** (#671: they used to be
    # absent, which left the configuration unreadable) — engine URL, engine key and the
    # single-model/nesting boxes are the owner's to set (answers A and C3). Disabled controls do not
    # submit and the marker is not rendered on a foreign card, so on a foreign server an omitted
    # field is *inert*: a hand-crafted POST naming it cannot write it, and naming it *with* the
    # marker is refused by the authority rule below. The owner's own form is the only form there is,
    # so its fields are live with or without the marker.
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

    # #755: the three mandatory boxes first, so a cleared one is this page's refusal rather than the
    # framework's JSON. The card writes replace semantics for every field it renders, so a blank Name
    # is not "leave the slug alone" — the fallback that used to read it that way flashed
    # **"Server updated."** over a name that had not changed (#660's quiet success).
    # #1205: a peer's catalog card has no Name box to fill — its name is the peer's handle, and the
    # guard below refuses any change to it — so an omitted or blank `name` on that row is inert and
    # keeps the handle. This is #243 A's rule for a field the card does not render live, not the
    # `or server.name` fallback #755 deleted: that one swallowed a *cleared* box on a row which did
    # render it, and flashed "Server updated." over an edit that had not happened. Here there is no
    # box, so a blank reaches this line only from a hand-crafted POST — and it cannot widen anything:
    # a POST naming a different slug still meets `federated_rename_refusal`, and a POST naming nothing
    # writes no name at all.
    if server.peer_id is not None and not (name or "").strip():
        name_form, name_error = server.name, None
    else:
        name_form, name_error = _form_word("name", name)
    node_word, node_error = _form_word("node_type", node_type)
    scope_word, scope_error = _form_word("share_scope", share_scope)
    for blank_error in (name_error, node_error, scope_error):
        if blank_error is not None:
            return await _redirect(request, "/servers", category="error", message=blank_error)

    # #756: every value this card submits is checked against `ServerUpdate`, the model behind the door
    # that owns the row — including the value the card re-submits unchanged. There is no path that
    # lets an over-bound value stay: the maintainer ruled out a compatibility case on #756 (this fleet
    # has one server and it holds no value over the bound), and a card that refuses while the name is
    # illegal is still fixable, because the box that fixes it accepts a legal name. #207's
    # grandfathering of an old name with *spaces* is a charset rule and is untouched.
    label_form = display_name.strip()
    for over_long in (_form_length(ServerUpdate, "name", name_form),
                      _form_length(ServerUpdate, "display_name", label_form)):
        if over_long is not None:
            return await _redirect(request, "/servers", category="error", message=over_long)

    # #141: the settings form posts the full sharing state; validate it before anything is
    # mutated — an admin editing someone else's server may narrow sharing, never widen it.
    try:
        scope_form = ShareScope(scope_word)
    except ValueError:
        return await _redirect(
            request, "/servers", category="error", message=f"Unknown share scope {scope_word!r}."
        )
    # #693: the schedule joins the scope and the grant list in the one #141 check below, so an edit that
    # narrows one cannot widen another in the same save. The rows are read before anything is mutated, and a
    # row that cannot be read is a refusal rather than a dropped window: a schedule that lost a window in
    # transit is a machine that stops sharing hours its owner believes are open, which is the one mistake this
    # feature cannot make (see `share_windows.windows_from_form`).
    #
    # `None` — no marker — means the card never rendered the builder, so the save says nothing about the
    # schedule: same PATCH semantics the REST door uses.
    windows_form: str | None = None
    if share_hours_form is not None:
        try:
            hours = share_windows.windows_from_form(
                share_hours_on, share_window_day, share_window_start, share_window_end
            )
        except share_windows.WindowError as exc:
            return await _redirect(request, "/servers", category="error", message=str(exc))
        # Then the clock. The owner stated these windows in their own time (ruling 24662 ¶1) and the minutes
        # the narrowing test compares are UTC, so the shift happens *before* the gate: an administrator west
        # of the owner could otherwise add hours to somebody else's schedule by editing in their own evening.
        try:
            offset_form: int | None = int(share_window_offset) if share_window_offset else None
        except ValueError:
            offset_form = None
        windows_form = (share_windows.dump_windows(
            share_windows.shift_to_utc(hours, share_window_tz, offset_minutes=offset_form)
        ) if hours else "[]")
    error = await sharing_widen_check(db, server, user.id, scope_form, set(share_user_ids), windows_form)
    if error is not None:
        return await _redirect(request, "/servers", category="error", message=error)

    # #243: the form an admin gets for someone else's server shows the owner-only fields disabled
    # (#671) and posts no `full_settings` marker, because a disabled control does not submit. For an
    # owner the full form is the only form there is, so its fields are always live — the marker is
    # what stops a hand-crafted POST against a *foreign* server from writing fields its card never
    # rendered as live. The authority rule below is then checked on the values this handler *would*
    # write, parsed and clamped exactly as further down, so a refusal cannot be talked past by a
    # value normalized into something wider afterwards.
    full = server.owner_id == user.id or full_settings is not None
    try:
        node_form = NodeType(node_word)
    except ValueError:
        return await _redirect(
            request, "/servers", category="error", message=f"Unknown node type {node_word!r}."
        )
    try:
        mode_form = ModelAccessMode(model_access_mode)
    except ValueError:
        return await _redirect(
            request, "/servers", category="error", message=f"Unknown model availability mode {model_access_mode!r}."
        )

    url_form = (engine_url.strip() or server.engine_url) if full else server.engine_url
    # `name_form` is already this card's value or a refusal (#755): the `or server.name` fallback that
    # sat here was unreachable for a cleared box — the framework answered that first — and read a
    # whitespace-only name as "unchanged", so it is gone rather than revived.
    # #745: refused here, with the three enum fields above it and before anything is mutated — the
    # value is also what the authority check below is run against, so a refusal cannot be reached past
    # by a number that would have been clamped into something permitted.
    max_form, max_error = _form_number(ServerUpdate, "max_concurrent", max_concurrent, required=True)
    if max_error is not None:
        return await _redirect(request, "/servers", category="error", message=max_error)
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
    # #439: same replace semantics, and same inertness on a foreign server's reduced form.
    residency_form = _checked(residency_enabled) if full else server.residency_enabled
    # #434: replace semantics like the boxes above, but with the third position a checkbox cannot express.
    # On a foreign server the select is disabled and submits nothing, so nothing is proposed and the
    # owner's column is left exactly as it was; on the owner's own card the select always submits one of
    # the three positions. The authority gate is given `"default"` as a proposal in its own right, because
    # handing the decision back can switch the lever on for a family a probe has turned on.
    stream_choice = _tri_state(stream_to_upstream)
    stream_wanted: bool | Literal["default"] | None = (
        None if not full else ("default" if stream_choice == "family" else stream_choice)
    )
    changes = ServerChanges(
        name=name_form,
        display_name=label_form,
        engine_url=url_form,
        max_concurrent=max_form,
        node_type=node_form,
        single_model_mode=single_form,
        residency_enabled=residency_form,
        stream_to_upstream=stream_wanted,
        allow_nested_router=nested_wanted,
        model_access_mode=mode_form,
        model_selection=selection_form,
        share_scope=scope_form,
        share_user_ids=list(share_user_ids),
        # #693: in the change set for the audit sentence (`describe` names the old and new schedule), not
        # for the authority gate — #141's narrowing test for the hours already ran above, through the same
        # call that judges the scope.
        share_windows_json=windows_form,
        upstream_api_key=key_form,
    )
    refusal = await foreign_edit_refusal(db, server, user.id, changes)
    if refusal is not None:
        return await _redirect(request, "/servers", category="error", message=refusal)
    before = await snapshot(db, server)

    url_changed = url_form != server.engine_url
    if url_changed:
        # A peer's row dials the peer's own address, which the Peers page owns (#1177 part 3).
        address_refusal = federated_address_refusal(server, url_form)
        if address_refusal is not None:
            return await _redirect(request, "/servers", category="error", message=address_refusal)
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
        server.engine_address_public = url_verdict.public
    elif url_changed:
        # #951: a tunnel row's URL is re-printed as the agent command on this page and on
        # *Regenerate token*, so a re-pointed tunnel row gets the shape check even though nothing here
        # dials it.
        try:
            validate_tunnel_engine_url(url_form)
        except ValueError as exc:
            return await _redirect(
                request, "/servers", category="error", message=f"Unsafe engine URL: {exc}"
            )
    if server.connect_mode == ConnectMode.tunnel:
        server.insecure_transport = tunnel_router_url_insecure(get_settings(), request)
    new_name = name_form
    # Grandfathered names (e.g. ones with spaces) may stay; a new/changed name must be a slug.
    if new_name != server.name and not is_slug(new_name):
        return await _redirect(request, "/servers", category="error", message=f"Server name: {SLUG_HINT}")
    # A peer's row carries the peer's handle as its name (#1177 part 3), so the card cannot rename it.
    refusal = federated_rename_refusal(server, new_name)
    if refusal is not None:
        return await _redirect(request, "/servers", category="error", message=refusal)
    # A changed name cannot collide with another live server, nor take a live account's username
    # (#207 — `<username>/<profile>` model ids share the same first-slash prefix namespace).
    if new_name != server.name:
        taken = await server_name_taken(db, new_name, exclude_id=server.id)
        if taken is not None:
            return await _redirect(request, "/servers", category="error", message=f"{taken}.")
    server.name = new_name
    # #207: replace semantics for the label (the form always renders the field). Nothing else on
    # this form depends on it: the slug above is what addresses the server's models.
    server.display_name = label_form or None
    server.engine_url = url_form
    server.max_concurrent = max_form
    server.node_type = node_form
    server.share_scope = scope_form
    # #693: the schedule, replaced whole (the card renders its rows on every save, which is this form's
    # replace semantics for everything it shows). `"[]"` is the owner saying "share whenever the scope
    # allows" and is a real write; `None` is the older card that never rendered the builder, and an edit that
    # never mentioned the hours must not retire them.
    if windows_form is not None:
        server.share_windows_json = windows_form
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
    # #139: same replace semantics; flipping the nested-router override is a discovery decision, and
    # #328's field set is what makes the save below re-run the forced re-probe in either direction.
    server.allow_nested_router = nested_wanted
    # #439: residency enforcement, replace semantics like the two flags above. No ownership stamp:
    # nothing is inferred here, so there is no later inference for a save to retire (#255's concern
    # applies only to `single_model_mode`). Enforcement still requires the fleet-wide
    # `conv_residency_enabled`, so ticking this box on a server cannot on its own make anything wait.
    server.residency_enabled = residency_form
    # #434: the lever, replace semantics like the three flags above, and with the same inertness on a
    # foreign save (`stream_wanted` is None there, so the owner's column is not written at all). Nothing
    # is inferred into it, so there is no ownership stamp for a Save to retire; the next dispatch reads the
    # column and that is the only thing that has to notice.
    if stream_wanted is not None:
        server.stream_to_upstream = None if stream_wanted == "default" else stream_wanted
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

    # #636: the gate is whether the engine can be asked, not how the row is wired. A tunnel engine
    # is reachable while its agent is connected — the same route the *Refresh models* button takes on
    # that card — so a save that moved the answers re-probes it now instead of waiting on the
    # multi-minute cycle and leaving the operator to press the button. With the agent away there is
    # nobody to ask, and the flash says so: the row is saved, and its answers arrive on the agent's
    # next cycle (§4.5).
    reprobe_deferred = False
    if engine_answers_may_have_moved(before, server):
        if engine_can_be_asked_now(server):
            # #328: any accepted edit that could have moved the engine's answers re-runs the full
            # forced re-probe, exactly as *Refresh models* does — fingerprint, models, context and
            # capabilities, and #197's route battery. #139's nested-router override is one of those
            # answers: checked routes the detected nesting, unchecked reinstates the refusal.
            await discover_server(server.id, force_reprobe=True)
            await db.refresh(server)  # the verdict this probe just wrote, for the flash below
            # #413: a save that moved where the engine answers is measured again, in the background.
            benchmark.schedule_auto_benchmark(server.id, user_id=user.id)
        else:
            reprobe_deferred = True
    # #243 D: an admin's accepted reduction of someone else's server is recorded and announced, with
    # the old → new values read from the snapshot taken before the write.
    await record_edit(db, server, user, describe(before, changes), source=EDIT_SOURCE_WEB)
    # #296: a save that re-probed has an outcome worth stating, and the flash is where the operator is
    # already looking. "Server updated." alone sends them back to the list to find the tag themselves,
    # which is the gap this closes. The override being *on* is said too: an operator who meant the
    # nesting must be able to see it applied rather than infer it from a card that looks healthy.
    verdict = nested_router_verdict(server)
    notice = nested_router_notice(verdict)
    if reprobe_deferred:
        # #636: the edit changed something only the engine can answer, and its agent was not
        # connected to be asked. Saying so here is the point — a save that quietly did not re-read
        # the model list is what had the operator pressing *Refresh models* and wondering whether
        # the row had saved at all, with nothing on the page naming the agent as the reason.
        deferred = ("Server updated. Its agent is not connected, so the engine was not re-tested: "
                    "the model list updates when the agent reconnects.")
        return await _redirect(
            request, "/servers", category="warn",
            message=deferred if notice is None else f"{deferred} {notice}",
        )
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
    server_id: RowId,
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
    server.insecure_transport = tunnel_router_url_insecure(get_settings(), request)
    db.add(server)
    await db.commit()
    conn = registry.get(server.id)
    if conn is not None:
        await conn.close(1000, "token regenerated")
    command = generate_docker_command(get_settings(), token, server.engine_url, request, server.name, server.id)
    _, derived = tunnel_ws_url_with_source(get_settings(), request)
    return await _render_servers(request, user, db, command=command, created_name=server.name,
                                 router_url_derived=derived,
                                 router_url_insecure=tunnel_router_url_insecure(get_settings(), request))


@router.post("/servers/{server_id}/roll-name")
async def servers_roll_name(
    request: Request,
    server_id: RowId,
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """#220: the no-JavaScript path for Regenerate — rename to a fresh generated name now.

    With JS the dice button only *fills* the Name box, so the operator reads the public-id
    consequence and confirms before anything is written. That control cannot exist without JS, so
    the action row posts here instead: rename immediately and state in the flash what just changed,
    the same way Delete server and Regenerate token report themselves.

    A name the operator typed is never replaced **by this handler** (the #207 rule that a chosen name
    is theirs to resolve): only a name of the generated shape is rollable, and anything else is an
    error that points at the Name box. #346 widened the *dice* to every name, because that button only
    fills the box and the operator still submits; this path renames on click, which is where #207's
    rule belongs, so the asymmetry is deliberate rather than an oversight.
    """
    if user is None:
        return RedirectResponse("/login", status_code=303)
    validate_csrf(request, csrf_token)
    server = await _owned_server(server_id, user, db)
    if server is None:
        return await _redirect(request, "/servers", category="error", message="Server not found.")
    if server.peer_id is not None:
        # #1205: this row's name is the peer's handle, the namespace root of every federated id
        # (docs/peering.md §4), so there is no generated name it could roll to. The Servers card no
        # longer offers this button for such a row, and a hand-crafted POST must not move a
        # federation's namespace root either — `POST /admin/api/v1/servers/{id}` already refuses a
        # renamed peer row through `federated_rename_refusal`, so this door answers the same sentence
        # rather than being the one path that lets the rename through. Checked before the generated-shape
        # test below: that sentence points an operator at the Name box, which a peer's card does not
        # render, so it would send them looking for a control that is deliberately absent.
        return await _redirect(request, "/servers", category="error", message=FEDERATED_ROW_RENAME)
    if not is_generated_name(server.name):
        return await _redirect(
            request, "/servers", category="error",
            message=f"'{server.name}' is a name you chose, not a generated one. This button renames "
                    "the server straight away, so it only rolls generated names. To keep the choice, "
                    "use the Regenerate name button in the Identity section: it fills the Name box, and "
                    "nothing happens until you save.",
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
    server_id: RowId,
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
                    "someone else's machine back into rotation is their decision.",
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
                    "switch.",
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
    # #406: the panel's switch is the same switch as REST's, so it cuts the same way — a real 1→0 ends
    # the machine's hold on its waiters and its residency, and leaves the request in flight untouched.
    if not want_enabled and was_enabled:
        take_out_of_service(
            server.id,
            reason="panel switch" if server.owner_id == user.id else "administrator")
    elif want_enabled and not was_enabled:
        return_to_service(server.id)
    # #328/#636/#1044: an enable is a save like any other, so it re-asks the engine the questions
    # *Refresh models* does whenever the engine can be asked right now — direct rows always, tunnel
    # rows whose agent is connected (#1044 removed the direct-only skip: a disabled row gets no
    # periodic probes, so a re-enabled tunnel row would otherwise keep its stale list). The off
    # direction asks nothing: nothing routes to a disabled server, so probing it would spend engine
    # time no request can use. With the tunnel agent away there is nobody to ask.
    if want_enabled and not was_enabled and engine_can_be_asked_now(server):
        await discover_server(server.id, force_reprobe=True)
        await db.refresh(server)
    state = "enabled" if server.enabled else "disabled"
    # #243 D: disabling is the enable/disable direction an admin keeps (#194), so it is recorded —
    # an owner reading `disabled` on their card can see who switched it off. Only a real change
    # writes a row: a second disable announces nothing.
    if not want_enabled and was_enabled:
        await record_edit(
            db, server, user, [], source=EDIT_SOURCE_WEB, action="took it out of rotation: only its owner can put it back"
        )
    return await _redirect(request, "/servers", category="success", message=f"Server {state}.")


@router.post("/servers/{server_id}/refresh")
async def servers_refresh(
    request: Request,
    server_id: RowId,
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
                    "account first.",
        )
    ok = await discover_server(server.id, force_reprobe=True)
    if ok:
        # #243 D: a forced re-probe rewrites the owner's model rows (context, capabilities,
        # tombstoned models, the observed protocol set), so an admin doing it on someone else's
        # engine is recorded even though no setting was edited.
        await record_edit(
            db, server, user, [], source=EDIT_SOURCE_WEB, action="forced a model re-probe: the engine's answers rewrote its model rows"
        )
        return await _redirect(request, "/servers", category="success", message=f"Models refreshed for {server.name}.")
    return await _redirect(
        request, "/servers", category="error", message=f"Refresh failed: {server.name} is unreachable."
    )


@router.post("/servers/{server_id}/benchmark")
async def servers_benchmark(
    request: Request,
    server_id: RowId,
    model: str = Form(...),
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """Measure what one model costs on this machine, now, on demand (#413).

    The relationship this button has to the engine is the one *Refresh models* has to discovery's
    cadence: a deliberate override of a measurement the router otherwise only takes from traffic. Three
    identical round trips against one fixed prompt answer what a load costs here, what prefill costs per
    kilobyte of prompt, **what a hand-over throws away in prefix cache** — the last of which traffic can
    never show, because traffic never re-sends the same prompt across a swap.

    Which is also why it is guarded rather than merely convenient. A press takes this machine's only
    slot, and asking for a model that is not resident *is* an eviction: the router refuses while
    anything is in flight or queued, holds the pair on the warm gate's own lock so same-model arrivals
    wait instead of being refused, aborts the run if real traffic arrives mid-measurement, and bounds
    presses per machine per day. A benchmark that displaced a caller's warm answer would be the router
    spending someone else's cache to fill in a number for itself.

    One model per press, like the admin route. Nothing here sweeps a fleet.
    """
    if user is None:
        return RedirectResponse("/login", status_code=303)
    validate_csrf(request, csrf_token)
    server = await _owned_server(server_id, user, db)
    if server is None:
        return await _redirect(request, "/servers", category="error", message="Server not found.")
    if not await owner_account_active(db, server.owner_id):
        # #292, for the same reason *Refresh models* says it: the router does not dial a suspended
        # account's engine, so "the engine did not answer" would describe a call nobody made.
        return await _redirect(
            request, "/servers", category="error",
            message=f"Not benchmarked: the account that owns {server.name} is deactivated, so the "
                    "router does not ask its engine anything. An administrator has to reactivate the "
                    "account first.",
        )
    try:
        row = await benchmark.run_benchmark(db, server, model, user_id=user.id)
    except benchmark.BenchmarkRefused as refused:
        # Every refusal says which one it was, because the four have different answers: wait and press
        # again, raise the bound, or stop asking for a model this machine does not have.
        return await _redirect(request, "/servers", category="error", message=refused.message)
    await record_benchmark_press(db, server, user, model, source=EDIT_SOURCE_WEB)
    if row.ok:
        # The flash names one figure and points at the column. A flash is read while the page reloads, so
        # the card is where the three figures belong — and a gap there prints as `—`, which a flash
        # building a sentence out of all three would have to invent a word for.
        return await _redirect(
            request, "/servers", category="success",
            message=f"Measured {model} on {server.name}: first answer {human_ms(row.first_answer_ms)}. "
                    f"It is in the Measured column on {server.name}'s card now — read it beside the "
                    "Tok/s column, never merged with it: a benchmark runs with nothing waiting.",
        )
    detail = f"the engine answered {row.status}" if row.status is not None else "the engine never answered"
    return await _redirect(
        request, "/servers", category="error",
        message=f"Benchmark of {model} on {server.name} did not complete ({detail}): {row.note} "
                "The run is recorded, with no figures where none were measured.",
    )


@router.post("/servers/{server_id}/delete")
async def servers_delete(
    request: Request,
    server_id: RowId,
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
    refusal = federated_delete_refusal(server)
    if refusal is not None:
        return await _redirect(request, "/servers", category="error", message=refusal)
    await tombstone_server(db, server.id)  # #168 gap 1: tombstone now also closes the live tunnel socket
    await db.commit()
    # #243 D: an admin deleting someone else's server is the least recoverable foreign action there is.
    await record_edit(db, server, user, [], source=EDIT_SOURCE_WEB, action="deleted the server (tombstone)")
    return await _redirect(request, "/servers", category="success", message="Server deleted.")


# --------------------------------------------------------------------------- client keys (§10.1)
async def _list_keys(user: User, db: AsyncSession, *, deleted: str = "all") -> list[ClientKey]:
    stmt = select(ClientKey).order_by(ClientKey.id)
    stmt = _apply_deleted(stmt, ClientKey.revoked_at, deleted)
    if not admin_authority_holds(user):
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
    # #821: an admin's list holds every account's keys, so the page needs each row's owner to
    # label the table. A plain account's list is already its own and this map is unused there.
    owners = await owner_names_by_key(db, [k.id for k in keys])
    return render(request, "keys.html", user=user, keys=keys, new_key=None, deleted=deleted,
                  last_used=last_used, key_owners=owners,
                  # #710: the Waiting box's placeholder is the number an empty box means, so the
                  # operator reads the inherited value instead of guessing it.
                  waiting_inherit=get_settings().queue_per_key_depth)


@router.post("/keys")
async def keys_create(
    request: Request,
    # #755: `None` is a cleared box, refused with the page's flash instead of the framework's JSON
    # (see `_form_word`). The `or "key"` fallback this field used to have is gone: an unnamed
    # credential is the thing an operator cannot tell apart from the next one.
    name: str | None = Form(default=None),
    priority: str = Form(default="medium"),
    privacy_mode: str | None = Form(default=None),
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    if user is None:
        return RedirectResponse("/login", status_code=303)
    validate_csrf(request, csrf_token)
    name, name_error = _form_word("name", name)
    if name_error is not None:
        return await _redirect(request, "/keys", category="error", message=name_error)
    # #756: 80 characters is `KeyCreate.name`'s bound, and until now the only door that read it. The
    # page minted a 201-character label and printed it back in full; the first caller to touch the row
    # through the REST API was refused on a field it had not sent.
    too_long = _form_length(KeyCreate, "name", name)
    if too_long is not None:
        return await _redirect(request, "/keys", category="error", message=too_long)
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
        name=name,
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
                  last_used=last_used,
                  # #821: the re-render after a mint shows the same table as a plain GET does, so
                  # it needs the owner map too — an admin who just minted sees their own key in the
                  # right section rather than an unlabeled row.
                  key_owners=await owner_names_by_key(db, [k.id for k in keys]))


@router.post("/keys/identify")
async def keys_identify(
    request: Request,
    # #755's shape: a missing or empty box is the page's to answer, not the framework's JSON to
    # raise — and here the answer is the uniform miss, because an empty box is a value that was
    # never a key and #793's ruling wants one answer for every miss.
    key: str | None = Form(default=None),
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """The page half of #793's paste-a-key lookup; the REST half is `POST /keys/identify`.

    Same lookup, same bound, same words (#60): the form posts the whole value, the answer on a match
    is the key's **name** and nothing of the value (#675's rule), and every miss — never-a-key,
    another account's key, an empty box — flashes one identical sentence with no timing difference,
    so the door is not an oracle over the key table. The bound is the same per-account bucket the
    REST route charges, and a deactivated account is refused here with the sentence the REST door's
    `require_active_account` answers with — "a valid user", the ruling's own word (#292).
    """
    if user is None:
        return RedirectResponse("/login", status_code=303)
    validate_csrf(request, csrf_token)
    if (resp := await _refuse_suspended_write(request, user, "/keys")) is not None:
        return resp
    retry_after = charge_key_identify(user.id)
    if retry_after is not None:
        return await _redirect(request, "/keys", category="error",
                               message=f"Too many key lookups. Try again in {retry_after} seconds.")
    record = await identify_own_key(db, user.id, key or "")
    if record is None:
        return await _redirect(request, "/keys", category="error", message="No such key.")
    refund_key_identify(user.id)
    return await _redirect(request, "/keys", category="success",
                           message=f'That key is named "{record.name}".')


@router.post("/keys/{key_id}/revoke")
async def keys_revoke(
    request: Request,
    key_id: RowId,
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    if user is None:
        return RedirectResponse("/login", status_code=303)
    validate_csrf(request, csrf_token)
    record = await db.get(ClientKey, key_id)
    if record is None or (record.user_id != user.id and not admin_authority_holds(user)):
        return await _redirect(request, "/keys", category="error", message="Key not found.")
    if record.revoked_at is None:
        record.revoked_at = utcnow()
        db.add(record)
        await db.commit()
    # Only this key's cached principal is dropped: the page lets any account revoke its own key, and a
    # whole-cache flush there makes every other caller pay a database read for the rest of the TTL (#449).
    evict_client_key(record.key_hash)
    return await _redirect(request, "/keys", category="success", message="Key revoked.")


@router.post("/keys/{key_id}/bound")
async def keys_bound(
    request: Request,
    key_id: RowId,
    # #710: the box always renders on an admin's view of the row, so an empty one is the admin
    # *clearing* the exception rather than a field that never arrived — the same reading as
    # `waiting_bound: null` on `PATCH /admin/api/v1/keys/{id}`.
    waiting_bound: str | None = Form(default=None),
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """Set or clear one key's exception to the waiting bound, from the page (#710).

    `PATCH /admin/api/v1/keys/{id}` has written this field since #342 and the page never had a control
    for it: an operator could mint a key with an exception and then neither see it nor change it, so the
    only way back to inheriting the router-wide number was a JSON call. The confinement is the other
    writable field now — #748's ruling made `privacy_mode` editable — and it has its own route below,
    because a checkbox and a number box are two different acts with two different warnings.

    Three readings, the same ones the door gives: a number is that key's bound, `0` is the named lift
    (unbounded whatever the router says), and a blank box puts the key back under
    `queue_per_key_depth`. The value is checked against `KeyUpdate`'s own bounds so the two doors refuse
    `1e2` or `-1` with the same words (#745's rule), and the auth cache entry for **this key only** is
    dropped after the write: the bound is read from the cached principal, so a save that waited out the
    60 s lookup TTL would look like it had not worked (#342, and #449's scope rule on the cache).

    **Admin-only**, for the reason the door gives: a bound an account can lift for its own keys protects
    nobody. `_require_admin_page` is the page's own gate — the same role sentence as every other
    administrative page, and the same suspended-admin rule as `require_admin` on the REST door — and a
    refusal is answered with that sentence rather than by quietly ignoring the post: #660's rule that a
    silent no-op reads to the operator as a save that happened.
    """
    if (resp := await _require_admin_page(request, user)) is not None:
        return resp
    validate_csrf(request, csrf_token)
    record = await db.get(ClientKey, key_id)
    if record is None:
        return await _redirect(request, "/keys", category="error", message="Key not found.")
    if record.revoked_at is not None:
        # A revoked key authenticates nothing, so there is no waiting line for a bound to describe, and
        # flashing "updated" over a row that can never use one is the quiet success #660 refused.
        return await _redirect(request, "/keys", category="error",
                               message="That key is revoked, so it has no waiting line to bound.")
    value, error = _form_number(KeyUpdate, "waiting_bound", waiting_bound)
    if error is not None:
        return await _redirect(request, "/keys", category="error", message=error)
    record.waiting_bound = value
    db.add(record)
    await db.commit()
    evict_client_key(record.key_hash)
    if value is None:
        message = (f"{record.name} inherits the router-wide waiting bound again "
                   f"({get_settings().queue_per_key_depth} waiting at once).")
    elif value == 0:
        message = f"{record.name} is unbounded: its requests may queue without a per-key cap."
    else:
        message = f"{record.name} may hold {value} requests waiting."
    return await _redirect(request, "/keys", category="success", message=message)


@router.post("/keys/{key_id}/privacy")
async def keys_privacy(
    request: Request,
    key_id: RowId,
    # #748: replace semantics like every other checkbox on this router (#98, #139) — checked sends
    # "on"/"true", unchecked sends nothing, and the box that renders always renders, so an absent field
    # is the owner *clearing* confinement rather than a field that never arrived.
    privacy_mode: str | None = Form(default=None),
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """Change one key's privacy confinement after minting, from the page (#748's ruling).

    #342 held a credential's privacy confinement fixed at minting, which meant an owner who wanted to
    share a key they had minted private had to revoke it and mint another — changing the key value every
    client holding it must update. The 2026-12-13 ruling reversed that, and named the page's warning as
    the compensating control: the change is made deliberately by the owner in their own admin session,
    and this handler's job is to record what they decided and to say it back to them.

    **The warning is the second step, and it is sufficient.** No re-authentication, no cooling-off window
    and no notification to the clients already holding the key — that is what the ruling decided, not a
    step this handler forgot. What it does instead is refuse to be quiet: the flash names the direction
    the key moved in, so a private→shared change reads back as a widening rather than as a save.

    Both directions are writable. An owner tightening a shared key back to private is the safer move and
    refusing only the widening half would leave no way back from a mistake in the other one.

    **Owner-only** (#748's revised ruling, 2026-12-14): the key's owner changes the confinement from
    the owner's own table, and an administrator may not change another account's key — a confinement
    edited by anyone but its owner is edited by someone the setting does not bind. The foreign table
    (#821) shows the state and no box, and an admin posting directly to another account's key is
    refused with the sentence that says why. A revoked key is refused rather than flashed "updated" —
    it authenticates nothing, so there is no routing this box could change, and #660's rule is that a
    quiet success reads to the operator as a save that happened. The key's own cached principal is
    dropped after the write: the confinement is read from it, so a change that waited out the 60 s
    lookup TTL would look like it had not worked (#342, and #449's rule that only this key's entry
    goes).
    """
    if user is None:
        return RedirectResponse("/login", status_code=303)
    validate_csrf(request, csrf_token)
    record = await db.get(ClientKey, key_id)
    if record is None or (record.user_id != user.id and not admin_authority_holds(user)):
        return await _redirect(request, "/keys", category="error", message="Key not found.")
    if record.user_id != user.id:
        # An admin on another account's key: #821's table shows the row, and the admin may still
        # revoke it and set its waiting bound, but the confinement is the owner's to change (#748's
        # revised ruling). The refusal names the door that is open — the owner's own table.
        return await _redirect(request, "/keys", category="error",
                               message="Only the key's owner may change its privacy confinement.")
    if record.revoked_at is not None:
        return await _redirect(request, "/keys", category="error",
                               message="That key is revoked, so its privacy mode routes nothing.")
    wanted = _checked(privacy_mode)
    if wanted == record.privacy_mode:
        # Not an error and not a success: the box already read the way the row reads, so there is
        # nothing to flash in either voice.
        return await _redirect(request, "/keys", category="success",
                               message=f"{record.name} was already "
                                       f"{'private' if record.privacy_mode else 'shared'}.")
    record.privacy_mode = wanted
    db.add(record)
    await db.commit()
    evict_client_key(record.key_hash)
    if wanted:
        # Narrowing: the key gave up reach. Worth naming, because it is the direction a client notices
        # as refusals rather than as a save.
        message = (f"{record.name} is private now: it routes only to servers its owner owns, and no "
                   f"longer to any server shared with it.")
    else:
        # Widening — the act #748's ruling named as needing the warning, so the read-back names it too
        # rather than reading like any other save.
        message = (f"{record.name} is shared now: any server its owner can reach may answer it, "
                   f"including machines other people run.")
    return await _redirect(request, "/keys", category="success", message=message)


@router.post("/keys/{key_id}/priority")
async def keys_priority(
    request: Request,
    key_id: RowId,
    # #823: the select always sends a value, unlike #832's checkbox — but a crafted post can still
    # name a fourth, so the server applies the mint door's rule rather than trusting the form.
    priority: str = Form(...),
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """Change one key's queue priority after minting, from the page (#823's ruling).

    The ask: *"Keys and tokens should be editable by the owner, to change priority ... To avoid
    having to remint and carry secrets around."* Changing a key's tier used to mean revoking it and
    minting another — a brand-new `sk-lr-…` every client must carry — for an attribute that could
    just as well be written on the existing row. The ruling (2026-12-14, comment 24435) re-screened
    the ticket: build as described, the key's **attributes** editable in place, its **secret value**
    un-editable and un-re-readable per #675's rule. This handler writes the tier and touches nothing
    else on the row; the key hash is byte-identical after the edit.

    The shape is #832's privacy edit, because that is the pattern this repo settled on for editable
    key properties:

    - **Owner-only** (#748's revised ruling, the axis the sibling answer on #748 settled): the
      owner sets their own key's tier, and an administrator may not change another account's key.
      The foreign table (#821) shows the tier and no control.
    - The **mint door's validation**, not the form's: three mintable priorities, and #208's keyless
      tier is not one of them (#292-era rule, applied at the door that writes).
    - A **revoked key is refused** rather than flashed "updated" — it authenticates nothing, so
      there is no queue this box could move it in, and #660's rule is that a quiet success reads to
      the operator as a save that happened.
    - The key's cached principal is **evicted** after the write: `KeyPrincipal.priority` is read
      from it, so a change that waited out the 60 s lookup TTL would look like it had not worked
      (#342, and #449's rule that only this key's entry goes).

    **No confirm dialog, deliberately.** #832's warning exists because #748's ruling named it as the
    compensating control for the widening direction, and the repo refuses a confirm that fires on
    every save (#832's test: it trains the reader to click through it). A priority form's direction
    depends on the selected option, which a static attribute cannot know; a value-compare confirm
    would be new JS for an act this ruling did not name. The read-back is the compensating control
    here: it names the tier and the direction the key moved, so a raise reads back as a raise.
    """
    if user is None:
        return RedirectResponse("/login", status_code=303)
    validate_csrf(request, csrf_token)
    record = await db.get(ClientKey, key_id)
    if record is None or (record.user_id != user.id and not admin_authority_holds(user)):
        return await _redirect(request, "/keys", category="error", message="Key not found.")
    if record.user_id != user.id:
        # An admin on another account's key: #821's table shows the row, and the admin may still
        # revoke it, but the tier is the owner's to set (#748's revised owner-only rule). The
        # refusal names the door that is open — the owner's own table.
        return await _redirect(request, "/keys", category="error",
                               message="Only the key's owner may change its priority.")
    if record.revoked_at is not None:
        return await _redirect(request, "/keys", category="error",
                               message="That key is revoked, so its priority ranks nothing.")
    try:
        wanted = KeyPriority(priority)
    except ValueError:
        return await _redirect(request, "/keys", category="error",
                               message="Priority must be high, medium or low.")
    if wanted is KeyPriority.anonymous:
        return await _redirect(request, "/keys", category="error",
                               message="Anonymous is the keyless queue tier and cannot be given "
                                       "to a key.")
    if wanted is record.priority:
        # Not an error and not a success: the row already read the way the form reads, so the
        # read-back says so rather than flashing a save that moved nothing.
        return await _redirect(request, "/keys", category="success",
                               message=f"{record.name} was already {wanted.value}.")
    previous = record.priority
    record.priority = wanted
    db.add(record)
    await db.commit()
    evict_client_key(record.key_hash)
    _rank = {"low": 1, "medium": 2, "high": 3}
    moved = "raised" if _rank[wanted.value] > _rank[previous.value] else "lowered"
    message = (f"{record.name} is {wanted.value} now, {moved} from {previous.value}: its requests "
               f"{'rank higher' if moved == 'raised' else 'yield first'} when a server's slots are "
               f"contended. The key value does not change, so clients pick this up on their next "
               f"call.")
    return await _redirect(request, "/keys", category="success", message=message)


@router.get("/keys/{key_id}/config")
async def keys_config(
    request: Request,
    key_id: RowId,
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
    base_url: str | None = Query(None),
    model: str | None = Query(None),
):
    """Per-key ready-to-paste client configs for common tools (#123): OpenCode, Codex, Claude
    Code, Open WebUI and a generic OpenAI-compatible block. Snippets reference the key only as
    ``$BUNCHA_AI_API_KEY`` — the secret was shown once at creation and is never re-read here.
    ``?base_url=`` overrides the public base the snippets print, within the limit #450 puts on it: the
    host has to be the one this router would print anyway, and a refused value is named on the page
    rather than quietly dropped. Its path is held to the characters a shell acts on (#952), because
    Claude Code prints that base as an unquoted argument.
    ``?include_params=1`` embeds the baked model's pinned generation params (#150/#151).
    ``?model=`` picks which model the snippets bake, from the ids this key can address (#350);
    an id outside the catalog is still baked and the page says it is unknown (#123), but text that is
    not an id at all — a quote, a backtick, `$`, `;` or a pipe — is refused on the page, since the card
    holds the model inside a double-quoted line the reader pastes into a shell (#952).
    ``?include_models=1`` writes those ids into OpenCode's ``models`` block, which is the only way
    its picker has anything to offer. Both flags are read by the handler (#771): a value that is
    neither yes nor no is off, and the page names the value it refused rather than answering the
    framework's JSON where the snippets were."""
    if user is None:
        return RedirectResponse("/login", status_code=303)
    include_params, params_note = _q_flag(request, "include_params", noun=_FLAG_NOUN,
                                          fallback="leaving the pinned generation params out")
    include_models, models_note = _q_flag(request, "include_models", noun=_FLAG_NOUN,
                                          fallback="leaving the model list out of OpenCode's block")
    flag_note = _join_notes(params_note, models_note)
    record = await db.get(ClientKey, key_id)
    if record is None or (record.user_id != user.id and not admin_authority_holds(user)):
        return await _redirect(request, "/keys", category="error", message="Key not found.")
    own_base = client_base_url(get_settings(), request)
    refusal_parts: list[str] = []
    override: str | None = None
    wanted: str | None = None
    try:
        override = validated_base_override(base_url, allowed_netloc=base_netloc(own_base))
    except ValueError as exc:
        # Refused, and said: silently falling back left the operator reading snippets they believed
        # were built from the host they typed (#450). The page keeps its other query params live by
        # re-rendering here instead of redirecting.
        override = None
        refusal_parts.append(str(exc))
    try:
        # The same argument one line further down the template: this value is baked into
        # `export ANTHROPIC_MODEL="…"`, so a quote in it ends the quoting and the reader pastes a second
        # command. Nothing of it is echoed back — the refusal names the rule, not the payload (#952).
        wanted = validated_model_override(model)
    except ValueError as exc:
        refusal_parts.append(str(exc))
    base = override or own_base
    # The catalog is the key's, not the viewer's: these snippets are for a credential, and the ids
    # it can route are what eligibility resolves for it (#350).
    principal, catalog = await key_config_view(db, record)
    ids = [m.public_id for m in catalog]
    chosen = wanted or (ids[0] if ids else None)
    # An id outside the catalog is still printed rather than dropped (#123's REST contract): the
    # page says so, because a snippet that names an unroutable id is a 404 waiting for the operator.
    known = chosen is not None and chosen in ids
    params = await pinned_params(db, principal, chosen) if include_params else None
    tools: list[dict[str, str]] = []
    try:
        tools = render_snippets(base, chosen, params, catalog if include_models else None,
                                # Same figure the dropdown prints beside each id (#391), now also in the
                                # configs themselves: an operator reads the window in the file they paste
                                # rather than in the control they copied the file from (#709).
                                context=model_context(catalog, chosen))
    except ValueError as exc:
        # The renderer's grammar caught the base this page derived — a `public_url` set to something a
        # shell acts on (#952). Printing the cards would hand every key owner that payload, so the page
        # says what is wrong with the setting instead of printing nothing at all.
        tools = []
        refusal_parts.append(str(exc))
    return render(
        request,
        "keys_config.html",
        user=user,
        key=record,
        base_url=base,
        model=chosen,
        model_known=known,
        catalog=catalog,
        include_params=include_params,
        include_models=include_models,
        params_injected=bool(params),
        snippet_refusal=_join_notes(*refusal_parts),
        note=flag_note,
        tools=tools,
    )


# --------------------------------------------------------------------------- admin API tokens (§10.2, #347)
# #347: the REST surface has minted these credentials since #60 and the web panel has never offered
# them, so an account that wanted to hand the router to its own agent had to know the endpoint exists
# and drive it from curl or Swagger. The mint and revoke handlers below mirror `admin/api.py`'s
# `POST /tokens` and `DELETE /tokens/{id}` rather than inventing a second contract, including the
# #292 asymmetry: minting is gated on a live account, revoking is not. #822 added the containment
# shape on both doors: minting is for the caller only, and an administrator's list sees every
# account's rows with their owners named — visibility, never proxy.
# The mint card arrives pre-filled with this rather than blank (#347). #60's own default is *no*
# expiry, which is the right default for a headless `POST` and the wrong one for a form: an agent
# credential that outlives the agent is the accident an operator does not notice, and #60's
# least-privilege pattern is a time-boxed operator token. Deliberate recovery for the operator who
# wants #60's default is clearing the box, which the field's hint says. The bounds themselves
# (1-3650) stay in `TokenCreate`; this is only the pre-fill.
DEFAULT_TOKEN_EXPIRY_DAYS = 30


class _TokenRow(NamedTuple):
    """One token as the page lists it — `TokenOut`'s fields, plus #288's retirement, and no secret (#123).

    `owner_id`/`owner_username` are #822's visibility half: an administrator's list is every account's
    rows, each naming the account the credential speaks as, which is what makes a leaked row stoppable
    and attributable. An ordinary account's list is its own (#206), so the owner there is the caller.

    `expired` is #60's arithmetic on `expires_at`. `retired` is the other way a token stops: the
    **owner's** account changed its password with *Require all clients to log in again*, which stamps
    `credentials_invalidated_at` and cuts every credential minted before it. The REST auth layer
    (`auth/deps.py`) already refuses such a token with a 401 that says so; without this flag the row
    would read **active** while the agent holding it gets 401, which is the confusing half of #288 —
    the list and the call disagreeing about the same credential. #822 keeps that agreement for the
    administrator too: the stamp read is the owner's, not the reader's, so both lists tell one story.
    """

    id: int
    name: str
    owner_id: int
    owner_username: str | None
    created_at: datetime
    last_used_at: datetime | None
    created_by: int | None
    created_by_username: str | None
    expires_at: datetime | None
    expired: bool
    retired: bool


def _parse_token_expiry(raw: str | None) -> tuple[int | None, str | None]:
    """`expires_in_days` out of a form field, as ``(days, refusal)`` — blank is #60's "no expiry".

    The bounds sentences are pydantic's own, prefixed with the field name the way the server form
    prefixes its slug rule: a browser post and a JSON body refuse the same value with the same words,
    so an account cannot get two different stories about why nothing was minted. The range is #60's
    (1–3650), and an expiry is enforced at auth (`auth/deps.py`), not merely reported here.
    """
    text = (raw or "").strip()
    if not text:
        return None, None
    try:
        days = int(text)
    except ValueError:
        return None, "expires_in_days: Input should be a valid integer"
    if days < 1:
        return None, "expires_in_days: Input should be greater than or equal to 1"
    if days > 3650:
        return None, "expires_in_days: Input should be less than or equal to 3650"
    return days, None


def _parse_token_name(raw: str | None) -> tuple[str, str | None]:
    """The token's label, as ``(name, refusal)``. Same max length as `TokenCreate.name` (#60)."""
    name = (raw or "").strip()
    if not name:
        return "", "name: Field required"
    if len(name) > 80:
        return "", "name: String should have at most 80 characters"
    return name, None


async def _mint_token(db: AsyncSession, *, minter: User, target_id: int,
                      name: str, days: int | None) -> tuple[AdminApiToken, str]:
    """Mint one admin API token and return ``(row, secret)`` — the secret exists only here.

    Only the SHA-256 hash is stored (#247), so the caller must render the secret in the same response
    that minted it: there is no route that can read it back, and re-minting is the recovery (#123).
    `created_by` records who minted it, which is what makes an admin's hand-out to an operator account
    auditable (#60) from the other account's list.
    """
    raw = generate_admin_token()
    record = AdminApiToken(
        user_id=target_id,
        created_by=minter.id,
        name=name,
        token_hash=hash_token(raw),
        expires_at=utcnow() + timedelta(days=days) if days is not None else None,
    )
    db.add(record)
    await db.commit()
    await db.refresh(record)
    return record, raw


async def _token_rows(db: AsyncSession, user: User) -> list[_TokenRow]:
    """The tokens the page lists, newest first — #822's containment shape.

    An ordinary account sees only its own rows (#206, kept for everyone else). An **administrator**
    sees every account's, each row naming its owner, so a leaked or abandoned credential under any
    account is visible and stoppable from the page. Visibility is containment, not proxy: the same
    ruling that gives an admin this list refuses it a credential that speaks as another account
    (#822, and `users_mint_token` below).

    `retired` is read off **the owning account's own** `credentials_invalidated_at` (#288) — the same
    comparison `auth/deps.py` makes when it refuses a bearer call — so the list cannot say a token is
    live while a call with that same value answers 401, whichever account's list is reading it.
    """
    stmt = select(AdminApiToken).order_by(AdminApiToken.id.desc())
    if not admin_authority_holds(user):
        stmt = stmt.where(AdminApiToken.user_id == user.id)
    rows = (await db.exec(stmt)).all()
    people_ids = {r.user_id for r in rows} | {r.created_by for r in rows if r.created_by}
    people: dict[int, User] = {}
    if people_ids:
        people = {u.id: u for u in (await db.exec(
            select(User).where(User.id.in_(people_ids)))).all()}
    now = utcnow()

    def _retired(row: AdminApiToken) -> bool:
        owner = people.get(row.user_id)
        return (owner is not None and owner.credentials_invalidated_at is not None
                and row.created_at <= owner.credentials_invalidated_at)

    return [
        _TokenRow(
            id=r.id, name=r.name, owner_id=r.user_id,
            owner_username=people[r.user_id].username if r.user_id in people else None,
            created_at=r.created_at, last_used_at=r.last_used_at,
            created_by=r.created_by,
            created_by_username=people[r.created_by].username if r.created_by in people else None,
            expires_at=r.expires_at,
            expired=r.expires_at is not None and r.expires_at <= now,
            retired=_retired(r),
        )
        for r in rows
    ]


@router.get("/tokens")
async def tokens_page(
    request: Request,
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """The account's agent tokens: metadata only, with the minted secret shown once by POST below.

    #822's containment view: an administrator's list is every account's rows, each naming its owner,
    so a credential under any account is visible and stoppable from here; an ordinary account's list
    stays its own (#206).
    """
    if user is None:
        return RedirectResponse("/login", status_code=303)
    return render(request, "tokens.html", user=user, tokens=await _token_rows(db, user),
                  minted=None, default_days=DEFAULT_TOKEN_EXPIRY_DAYS)


@router.post("/tokens")
async def tokens_create(
    request: Request,
    # #755: a cleared box is `None` here, which `_parse_token_name` already refuses with the door's
    # own `name: Field required`. Bound `Form(...)` it was the framework's JSON page instead.
    name: str | None = Form(default=None),
    expires_in_days: str = Form(default=""),
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """Mint a token for the calling account and show its value once (#347).

    Mirrors `POST /admin/api/v1/tokens`: #60's 1–3650-day expiry, blank for none, and the same refusal
    wording. Minting is gated on a live account (`_refuse_suspended_write`, the page half of
    `require_active_account`) for #292/#356's reason: a credential for an account whose every write
    refuses is a delegation that does nothing. Minting **for another account** is not here and is not
    anywhere (#822): an admin never holds a credential that speaks as another account, and the
    operator pattern is the operator account minting its own time-boxed token on this very page.
    """
    if user is None:
        return RedirectResponse("/login", status_code=303)
    validate_csrf(request, csrf_token)
    if (resp := await _refuse_suspended_write(request, user, "/tokens")) is not None:
        return resp
    token_name, name_refusal = _parse_token_name(name)
    if name_refusal is not None:
        return await _redirect(request, "/tokens", category="error", message=name_refusal)
    days, expiry_refusal = _parse_token_expiry(expires_in_days)
    if expiry_refusal is not None:
        return await _redirect(request, "/tokens", category="error", message=expiry_refusal)
    record, raw = await _mint_token(db, minter=user, target_id=user.id,
                                    name=token_name, days=days)
    return render(request, "tokens.html", user=user, tokens=await _token_rows(db, user),
                  minted={"name": record.name, "secret": raw, "expires_at": record.expires_at},
                  default_days=DEFAULT_TOKEN_EXPIRY_DAYS)


@router.post("/tokens/{token_id}/revoke")
async def tokens_revoke(
    request: Request,
    token_id: RowId,
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """Delete a token: the next call that presents it answers 401 (there is no credential cache).

    Owner-or-admin, and a row that is not yours answers the same sentence as a row that does not exist,
    mirroring REST's 404 rather than saying which of the two it was. **Deliberately ungated for a
    suspended account** (#356, and the same asymmetry `keys_revoke` documents): revoking is the recourse
    a parked account keeps, so refusing it would strand a credential its owner cannot retire. A token
    past its expiry is already inert, and revoking is what clears the row.
    """
    if user is None:
        return RedirectResponse("/login", status_code=303)
    validate_csrf(request, csrf_token)
    record = await db.get(AdminApiToken, token_id)
    if record is None or (record.user_id != user.id and not admin_authority_holds(user)):
        return await _redirect(request, "/tokens", category="error", message="Token not found.")
    await db.delete(record)
    await db.commit()
    return await _redirect(request, "/tokens", category="success",
                           message="Token revoked. Anything holding it answers 401 on its next call.")


# --------------------------------------------------------------------------- users (§10.1, §10.4)
async def _require_admin_page(request: Request, user: User | None):
    if user is None:
        return RedirectResponse("/login", status_code=303)
    if not user.is_admin:
        return await _redirect(request, "/", category="error", message="Admin access required.")
    # #292: administrative authority travels with the account's live state, not with the flag. A
    # suspended admin keeps their own pages — Servers, Keys, Profile — and loses the Users and
    # Settings surfaces, where one account acts on everybody else's. `last_admin_guard` guarantees an
    # active administrator always exists, so this can never be the router's lockout; the same rule is
    # on the REST side in `auth/deps.require_admin`.
    if not admin_authority_holds(user):
        return await _redirect(request, "/", category="error", message=DISABLED_ADMIN_REFUSAL)
    return None


async def _render_users(request: Request, user: User, db: AsyncSession, *, deleted: str):
    """The Users page's context, assembled in one place.

    #822 removed the `minted` block this function used to carry: the Users page no longer mints
    tokens for another account, so there is no shown-once secret to render here — the administrator's
    containment view of every account's tokens lives on the Tokens page, where the rows are.
    """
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


@router.get("/users")
async def users_page(
    request: Request,
    deleted: str = Query("all"),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    if (resp := await _require_admin_page(request, user)) is not None:
        return resp
    return await _render_users(request, user, db, deleted=_norm_deleted(deleted))


@router.post("/users")
async def users_create(
    request: Request,
    # #755: `None` is a cleared box. `validate_username_password` below already refuses an empty
    # username and an empty password in words, so binding these as mandatory only meant the framework
    # answered first, with its JSON body rather than this page's flash.
    username: str | None = Form(default=None),
    password: str | None = Form(default=None),
    email: str | None = Form(default=""),
    is_admin: str | None = Form(default=None),
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    if (resp := await _require_admin_page(request, user)) is not None:
        return resp
    validate_csrf(request, csrf_token)
    username = (username or "").strip()
    secret = password or ""  # `None` is a cleared box, and #246's validator below refuses it
    email_raw = (email or "").strip()
    account_errors = validate_username_password(username, secret)  # the same rule as signup (#246)
    if account_errors:
        return await _redirect(
            request, "/users", category="error", message=" ".join(account_errors.values()))
    # #756: #246's rule is the minimum and the charset; the *maximum* is `UserCreate`'s, and this page
    # was the way past it. #770 extended the same reading to the password. Nothing the overflow
    # produces is unusable — argon2 hashes a 3000-character password and that account signs in with it,
    # and it can be changed again — so this is the two-doors-one-value rule rather than a lockout: a
    # credential this form can write and `PATCH /admin/api/v1/users/{id}` refuses is still a credential
    # the product says cannot exist.
    for field, value in (("username", username), ("password", secret)):
        refusal = _form_length(UserCreate, field, value)
        if refusal is not None:
            return await _redirect(request, "/users", category="error", message=refusal)
    # Admin-created accounts are trusted, so we normalize the email (syntax) but skip the
    # MX deliverability check — internal mailboxes need not be publicly reachable.
    email = email_validation.normalize_email(email_raw) if email_raw else None
    if email_raw and email is None:
        return await _redirect(request, "/users", category="error", message=email_validation.EMAIL_HINT)
    refusal = await account_name_taken(db, username)
    if refusal is not None:
        return await _redirect(request, "/users", category="error", message=f"{refusal}.")
    if email and await email_taken(db, email):
        return await _redirect(request, "/users", category="error", message="That email is already registered.")
    db.add(User(
        username=username, email=email, password_hash=await hash_password_async(secret),
        is_admin=is_admin is not None,
    ))
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        return await _redirect(request, "/users", category="error",
                               message="That username is already taken.")
    return await _redirect(request, "/users", category="success", message=f"User {username} created.")


@router.post("/users/{user_id}/toggle-admin")
async def users_toggle_admin(
    request: Request,
    user_id: RowId,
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
    # #967: the decision is the reservation itself, so two administrators demoting each other at
    # the same moment cannot both pass a count taken before either committed.
    if not await reserve_admin_slot(db, target):
        return await _redirect(request, "/users", category="error", message="Cannot remove the last admin.")
    target.is_admin = not target.is_admin
    db.add(target)
    await db.commit()
    return await _redirect(request, "/users", category="success", message="Admin flag updated.")


@router.post("/users/{user_id}/toggle-active")
async def users_toggle_active(
    request: Request,
    user_id: RowId,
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
    if not await reserve_admin_slot(db, target):        # #967, as on the toggle above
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
    user_id: RowId,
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
                    "your password.",
        )
    if target.deleted_at is not None:
        return await _redirect(request, "/users", category="error", message="User is already deleted.")
    if not await reserve_admin_slot(db, target):        # #967, as on the toggles above
        return await _redirect(request, "/users", category="error", message="Cannot delete the last admin.")
    facts = await delete_account(db, target, user)
    return await _redirect(request, "/users", category="success", message=facts.message())


@router.post("/users/{user_id}/mint-token")
async def users_mint_token(
    request: Request,
    user_id: RowId,
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
):
    """The retired hand-out door — #822's containment rule, answered with the rule's own sentence.

    This route minted an admin API token **for another account** (#60's least-privilege hand-out,
    #347's UI). The ruling ends that shape on every surface: an admin never holds a credential that
    speaks as another account, so the form is gone from the Users page and the door answers any
    administrator with the containment sentence — the same one `POST /admin/api/v1/tokens` gives a
    `user_id` that is not the caller's own. Non-administrators are still refused by role first
    (the route stays on the admin-only census), so the two refusals never mix into one story.

    The operator pattern is the replacement: the operator account signs in, mints its own
    time-boxed token on its Tokens page, and hands it over out of band.
    """
    if (resp := await _require_admin_page(request, user)) is not None:
        return resp
    validate_csrf(request, csrf_token)
    return await _redirect(request, "/users", category="error", message=TOKEN_MINT_REFUSAL)


async def _has_other_admin(db: AsyncSession, target: User) -> bool:
    """True if removing target's admin/active status leaves at least one active admin.

    Read-only on purpose (#967): this is the hint that decides whether the Profile page shows the
    erasure control (#294), and a page render must not take SQLite's write lock. The doors that
    *change* something go through `reserve_admin_slot()`, which decides the same question inside the
    statement it writes — the version of the rule a concurrent act cannot slip between.
    """
    return await has_other_admin(db, target)


@router.post("/users/pending/deny-older")
async def users_deny_pending_older(
    request: Request,
    days: str = Form(default=""),
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """Bulk-deny pending signup requests older than N days (#1041).

    Only `PendingSignup` rows are deleted — never a live account — and the form carries a confirm
    step naming that boundary. Retention expiry (#1023) still bounds the queue on its own; this is
    the operator's fast way to clear a backlog before it ages out.
    """
    if (resp := await _require_admin_page(request, user)) is not None:
        return resp
    validate_csrf(request, csrf_token)
    try:
        n = int((days or "").strip())
    except ValueError:
        n = 0
    if n < 1 or n > 3650:
        return await _redirect(request, "/users", category="error",
                               message="Enter a whole number of days between 1 and 3650.")
    cutoff = utcnow() - timedelta(days=n)
    result = await db.exec(delete(PendingSignup).where(PendingSignup.requested_at < cutoff))
    await db.commit()
    count = int(result.rowcount or 0)
    if count == 0:
        return await _redirect(request, "/users", category="info",
                               message=f"No pending requests are older than {n} day(s).")
    return await _redirect(request, "/users", category="success",
                           message=f"Denied {count} pending request(s) older than {n} day(s).")


@router.post("/users/pending/{pending_id}/approve")
async def users_approve(
    request: Request,
    pending_id: RowId,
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
    refusal = await account_name_taken(db, pending.username)
    if refusal is not None:
        return await _redirect(request, "/users", category="error", message=f"{refusal}.")
    db.add(User(username=pending.username, email=pending.email,
                password_hash=pending.password_hash, is_admin=False))
    await db.delete(pending)
    try:
        await db.commit()
    except IntegrityError:
        # The folded index (#1015) is the last word, and it can arrive after the check above: a case
        # variant approved from another worker or this one's second request commits in the gap. The
        # page said 500 for that, where every other approve door answers the same sentence, and the
        # rollback keeps the request pending rather than consuming it (#1015's review).
        await db.rollback()
        return await _redirect(request, "/users", category="error",
                               message="That username is already taken.")
    return await _redirect(request, "/users", category="success", message=f"Approved {pending.username}.")


@router.post("/users/pending/{pending_id}/deny")
async def users_deny(
    request: Request,
    pending_id: RowId,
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
    # #745: read as text and validated through `InviteCreate`, the model behind
    # `POST /admin/api/v1/invite-codes`, for the same reason as the server card's `max_concurrent`
    # above: `abc` was FastAPI's JSON page, and `0` was a code that quietly became 1 use.
    #
    # `None` is what FastAPI 0.165 delivers for **both** a box the operator cleared and a field the
    # request omitted (measured: an empty form value is reported as `missing`, so the default binding
    # wins). The handler cannot tell those apart, so it does what the REST door does with a limit it
    # was not given — take the model's default — and the flash now states both numbers it applied
    # ("valid for 1 sign-up(s), expires in 7 day(s)"), which is what made the old behaviour a defect
    # rather than a preference: the page used to quote only the use count, and only ever the clamped
    # one. Every value that *is* offered is refused with the door's sentence if the door would refuse
    # it, so `2.5`, `0` and `99999` no longer reach a row.
    max_uses: str | None = Form(default=None),
    expires_in_days: str | None = Form(default=None),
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
    name = name.strip()
    # #756: the `[:120]` that sat here was #745's quiet clamp wearing a text costume — a 200-character
    # campaign label became a 120-character one, and the flash printed the truncated name back as
    # though it had been typed. `InviteCreate.name` owns the bound; the page now refuses at it.
    over_long = _form_length(InviteCreate, "name", name)
    if over_long is not None:
        return await _redirect(request, "/users", category="error", message=over_long)
    # Both bounds are read before the row is built: half a code — one limit accepted, the other
    # refused — is #325's half-applied document again, and here it would also be a secret in the flash.
    # `None` means no number was offered (a cleared box reads to FastAPI exactly like an omitted
    # field), and then the model's default is what the REST door would have used.
    if max_uses is None:
        max_uses = "1"
    if expires_in_days is None:
        expires_in_days = "7"
    uses, uses_error = _form_number(InviteCreate, "max_uses", max_uses)
    if uses_error is not None:
        return await _redirect(request, "/users", category="error", message=uses_error)
    days, days_error = _form_number(InviteCreate, "expires_in_days", expires_in_days)
    if days_error is not None:
        return await _redirect(request, "/users", category="error", message=days_error)
    code = new_invite_code()
    db.add(InviteCode(
        code=code, name=name, created_by=user.id, max_uses=uses,
        expires_at=utcnow() + timedelta(days=days),
    ))
    await db.commit()
    label = f"{name} ({code})" if name else code
    return await _redirect(
        request, "/users", category="success",
        message=f"Invite code {label} created — valid for {uses} sign-up(s), expires in {days} day(s).",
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
    if profile is None or (profile.owner_id != user.id and not admin_authority_holds(user)):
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
    show_unavailable: bool = Query(False),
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
    if not admin_authority_holds(user):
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
        db, q=share_q, exclude_rows=[user], is_admin=admin_authority_holds(user)
    )
    share_selected: dict[int, list[User]] = {}
    share_candidates: dict[int, list[User]] = {}
    share_remaining: dict[int, int | None] = {}
    share_more: dict[int, bool] = {}
    for p in profiles:
        if p.id is None or (p.owner_id != user.id and not admin_authority_holds(user)):
            continue
        granted = set(grants.get(p.id) or [])
        share_selected[p.id] = [user_by_id[uid] for uid in sorted(granted) if uid in user_by_id]
        exclude_rows = [user_by_id[i] for i in ({p.owner_id} | granted) if i in user_by_id]
        (
            share_candidates[p.id],
            share_remaining[p.id],
            share_more[p.id],
        ) = await _share_candidates(db, q=share_q, exclude_rows=exclude_rows, is_admin=admin_authority_holds(user))
    # Known model ids on servers this user can route to, offered as prefixed `server/model`
    # ids so a pool entry can pin a specific server (or stay bare to span servers).
    # #944: the pool page offers `server/model` ids from every machine this caller may route to, and
    # an admin's principal spans the fleet. On the raw flag a suspended administrator was still
    # offered another account's servers as pool candidates.
    principal = KeyPrincipal(
        key_id=0, user_id=user.id, priority=KeyPriority.medium,
        privacy_mode=False, is_admin=admin_authority_holds(user),
    )
    servers = await authorized_servers(db, principal)
    server_names = {s.id: s.name for s in servers}
    available_models: list[str] = []
    unavailable_models: list[str] = []
    if servers:
        server_by_id = {s.id: s for s in servers}
        rows = (await db.exec(select(ServerModel).where(ServerModel.server_id.in_(list(server_names))))).all()
        # #99: models blocked by a server's availability mode are not offered as pool candidates.
        # #817: always populate unavailable_models so the template can render the toggle;
        # only show them in the picker when show_unavailable is set.
        available_models = sorted({
            public_id(server_names[sm.server_id], sm.model_id)
            for sm in rows
            if sm.server_id in server_names
            and model_is_available(server_by_id[sm.server_id], sm.model_id)
        })
        unavailable_models = sorted({
            public_id(server_names[sm.server_id], sm.model_id)
            for sm in rows
            if sm.server_id in server_names
            and not model_is_available(server_by_id[sm.server_id], sm.model_id)
        })
    # Per-model offline highlight (#36): classify every pool entry against what a request would hit.
    all_entries = [m for pool in entries.values() for m in pool]
    entry_status = await _entry_availability(db, principal, all_entries)
    # #992: each profile's stored generation defaults, rendered with the shared knob fieldset.
    param_views = {p.id: _params_fields(stored_params(p)) for p in profiles}
    return render(
        request, "virtual.html", user=user, profiles=profiles, entries=entries,
        fields=list(KNOWN_PARAM_FIELDS.values()), param_views=param_views,
        tombstones=tombstones,
        share_selected=share_selected, share_candidates=share_candidates,
        share_remaining=share_remaining, share_more=share_more, share_q=share_q,
        create_candidates=create_candidates, create_more=create_more,
        create_remaining=create_remaining, owner_names=owner_names,
        available_models=available_models, unavailable_models=unavailable_models,
        show_unavailable=show_unavailable, entry_status=entry_status,
    )


@router.post("/virtual")
async def virtual_create(
    request: Request,
    # #755: a cleared box arrives as `None` and the slug check below refuses it with the same hint the
    # empty value always deserved; bound mandatory it was the framework's JSON page first.
    name: str | None = Form(default=None),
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

    name = (name or "").strip()
    # #756: `VirtualProfileCreate.name` caps at 80 and this form did not, so the profile was created
    # with a name the door then refused to rewrite — and a pool name is what every caller types.
    too_long = _form_length(VirtualProfileCreate, "name", name)
    if too_long is not None:
        return await _redirect(request, "/virtual", category="error", message=too_long)
    if not is_slug(name):
        return await _redirect(request, "/virtual", category="error", message=f"Virtual model name: {SLUG_HINT}")
    # #168 gap 2: the slot is active-scoped, so a tombstone frees it. #677: the match folds case.
    if await profile_name_taken(db, user.id, name):
        return await _redirect(request, "/virtual", category="error", message="You already have a profile with that name.")
    models = [m.strip() for m in entries.splitlines() if m.strip()]
    # Both enum fields are refused here, before the row is built (#660). `VirtualStrategy(strategy)` used
    # to sit bare in the constructor, so a value the select never offers was a 500 page, and a bogus
    # `share_scope` fell back to `owner` behind a "created" flash — a pool the operator believed shared
    # with everyone, and which was not.
    strategy_choice, error = _enum_choice(VirtualStrategy, strategy, "pool strategy")
    if error is not None:
        return await _redirect(request, "/virtual", category="error", message=error)
    scope, error = _enum_choice(ShareScope, share_scope, "share scope")
    if error is not None:
        return await _redirect(request, "/virtual", category="error", message=error)
    try:
        params_json = _profile_params_from_form(await request.form()) or "{}"
    except ParamsError as exc:
        return await _redirect(request, "/virtual", category="error", message=str(exc))
    profile = VirtualProfile(
        owner_id=user.id, name=name,
        strategy=strategy_choice or VirtualStrategy.any,
        entries_json=json.dumps([{"model": m} for m in models]),
        params_json=params_json,
        share_scope=scope or ShareScope.owner,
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
    return await _redirect(request, "/virtual", category="success", message=f"Virtual model {public_id(user.username, name)} created.")


@router.post("/virtual/{profile_id}")
async def virtual_update(
    request: Request,
    profile_id: RowId,
    # #757: bound mandatory it was the framework's JSON 422 first — the page of JSON #745 removed
    # from every other mandatory field. Bound optional, the blank is refused here with the page's own
    # sentence, and the refusal stays as loud as #660 required: a 303 carrying the flash, not a quiet
    # success, and not a page of JSON with the card gone.
    strategy: str | None = Form(default=None),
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
        return await _redirect(request, "/virtual", category="error", message="Virtual model not found.")
    models = [m.strip() for m in entries.splitlines() if m.strip()]
    # Both enum fields are read before anything is mutated (#660), for the same reason #325 and #658
    # refuse a config document whole: a request that changes the pool's strategy and then is refused over
    # its sharing scope would leave a half-applied edit, and the flash would describe only one of them.
    #
    # `VirtualStrategy(strategy)` used to sit here bare, so a value the select never offers was a 500 page
    # with no word about the field; and a bogus `share_scope` was guarded by `in ShareScope.__members__`,
    # whose else-branch is "change nothing" — the handler then flashed **"Profile updated."** over a
    # sharing change that had not happened (#660). A field the caller cannot see it is wrong is the last
    # place a silent fallback earns keep, so both fields are now refused naming the value and the set.
    #
    # `strategy` is mandatory on this form: create applies its default, update refuses a blank. A
    # cleared or whitespace-only box is the same refusal, #755's one sentence covering both shapes —
    # it used to be the framework's 422 JSON (cleared) or a silent no-op (whitespace, which read as
    # "leave the column alone" over an edit that had not happened); both are now the flash below,
    # which is #757's ruling: #745's flash wins, and #660's loudness survives as the 303 + flash
    # rather than the status code.
    strategy_word, error = _form_word("strategy", strategy)
    if error is not None:
        return await _redirect(request, "/virtual", category="error", message=error)
    strategy_choice, error = _enum_choice(VirtualStrategy, strategy_word, "pool strategy")
    if error is not None:
        return await _redirect(request, "/virtual", category="error", message=error)
    scope, error = _enum_choice(ShareScope, share_scope, "share scope")
    if error is not None:
        return await _redirect(request, "/virtual", category="error", message=error)
    try:
        params_json = _profile_params_from_form(await request.form())
    except ParamsError as exc:
        return await _redirect(request, "/virtual", category="error", message=str(exc))
    if strategy_choice is not None:
        profile.strategy = strategy_choice
    profile.entries_json = json.dumps([{"model": m} for m in models])
    if params_json is not None:
        profile.params_json = params_json
    if scope is not None:
        profile.share_scope = scope
    db.add(profile)
    await db.commit()
    await db.exec(delete(ProfileUser).where(ProfileUser.profile_id == profile.id))
    if profile.share_scope == ShareScope.specific:
        valid_ids = {u.id for u in await _shareable_users(db)}
        for uid in share_user_ids:
            if uid != profile.owner_id and uid in valid_ids:
                db.add(ProfileUser(profile_id=profile.id, user_id=uid))
    await db.commit()
    return await _redirect(request, "/virtual", category="success", message="Virtual model updated.")


@router.post("/virtual/{profile_id}/delete")
async def virtual_delete(
    request: Request,
    profile_id: RowId,
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    if user is None:
        return RedirectResponse("/login", status_code=303)
    validate_csrf(request, csrf_token)
    profile = await _owned_profile(profile_id, user, db, include_deleted=True)
    if profile is None:
        return await _redirect(request, "/virtual", category="error", message="Virtual model not found.")
    # #168 gap 2: tombstone instead of hard-deleting; tombstone_profile also wipes the
    # ProfileUser grant rows and no-ops on an already-deleted profile (idempotent delete).
    await tombstone_profile(db, profile.id)
    await db.commit()
    return await _redirect(request, "/virtual", category="success", message="Virtual model deleted.")


# --------------------------------------------------------------------------- model cost (§6.5, §10.1)
@router.get("/model-costs")
async def model_costs_page(
    request: Request,
    q: str | None = Query(default=None),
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
    # #771: `?server=` is read here, not bound by the framework. Absent or empty means every server,
    # which is what the page shows anyway; a value that is not an id lists every server and says which
    # filter it dropped. The server chips stay clickable either way, so the page is one click from the
    # narrowing the reader meant.
    server, server_note = _q_id(request, "server", noun="a server id",
                                fallback="listing every server")
    stmt = (
        select(ServerModel, Server)
        .join(Server, Server.id == ServerModel.server_id)
        .where(ServerModel.deleted_at.is_(None), Server.deleted_at.is_(None))
        .order_by(Server.name, ServerModel.model_id)
    )
    # #944: `is_admin` is the flag, `admin_authority_holds` is the rule. A suspended administrator
    # keeps the flag, and this page reads the whole fleet on it — every account's prices, which is
    # exactly the fleet-wide read #292 says an offboarded account no longer has.
    if not admin_authority_holds(user):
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
                  q=(q or "").strip(), priced=priced, server_filter=server, note=server_note)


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
    # A discount is a comparison between two finite numbers, and this page has to survive rows that
    # are not (#667). `round()` raises on a non-finite value — `round(-inf)` is an `OverflowError`,
    # `round(nan)` a `ValueError` — so one poisoned price took the whole Costs page down with a 500.
    # That page is how an operator clears such a row, which made the poison unrecoverable from the UI:
    # `DELETE /models/{id}/cost` or sqlite, to mend something the router's own import route wrote.
    # The price itself still renders as `$inf`, which is the honest display of a poisoned row and the
    # thing that tells someone to go and clear it.
    if (in_price and cached is not None and math.isfinite(in_price) and math.isfinite(cached)):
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
    row_id: RowId,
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
                                       "priced on it.")
    if server.owner_id != user.id:
        return await _redirect(request, target, category="error", message=PRICE_RULE)
    if row.deleted_at is not None:
        return await _redirect(request, target, category="error",
                               message="That model is no longer advertised by its engine, so nothing "
                                       "can be priced on it.")
    # #203: "Clear" is an explicit affordance (`name=clear`), so an operator does not have to
    # blank three fields to unprice a model. The blank-means-unset contract is unchanged:
    # each individual field still clears by emptying it.
    if clear:
        row.cost_in_per_mtok = row.cost_cached_in_per_mtok = row.cost_out_per_mtok = None
        message = "Costs cleared."
    else:
        # All three fields are read before any of them is written (#661), for the reason #325 gives for
        # a config document and #660 for a profile form: a refusal that saved the prices which happened
        # to parse reports neither what changed nor what did not, and the operator is left to diff the
        # page against their memory of the form.
        prices = []
        for label, raw in (("Cost in", cost_in), ("Cost cached in", cost_cached),
                           ("Cost out", cost_out)):
            price, error = _price_field(raw, label)
            if error is not None:
                return await _redirect(request, target, category="error", message=error)
            prices.append(price)
        (row.cost_in_per_mtok, row.cost_cached_in_per_mtok,
         row.cost_out_per_mtok) = prices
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


def _price_field(value: str, label: str) -> tuple[float | None, str | None]:
    """The price a Costs-page field states, or the sentence refusing the one that states none.

    Returns `(price, None)`, `(None, None)` when the field said nothing — blank means unpriced, which
    is #203's rule and stays — and `(None, sentence)` for a field that names something the router
    cannot read a price out of. The sentence names the field as the page labels it and quotes the value
    back, because the alternative is the operator guessing which of three boxes they mistyped.

    This is `_enum_choice`'s shape (#660, same file) applied to a number. The old `_parse_cost` folded
    three meanings into one `None`: unpriced, *and* unparseable. Its caller wrote all three columns and
    flashed "Cost updated." whichever way the `None` arrived, so `cost_in=1,5` — what a European-locale
    keyboard produces, and what the field's own `pattern` rejects client-side — **deleted the price that
    was already there** under a green banner (#661).

    Non-finite is refused rather than stored. `float()` accepts `inf` and `1e999`, and
    `routing/virtual.py:32` sums the stored float straight into the cost tie-breaker, so one infinite
    price wins every cost comparison that model appears in, permanently and silently. `nan` was worse:
    `max(0.0, float("nan"))` is `0.0`, so a model priced at 1.5 became *free* — a billing change
    reported as a save. The REST door has the same hole and is closed the same way, in its schema.

    The sign is refused too, and the old clamp is gone (#662). `max(0.0, float(value))` folded a
    fourth meaning into the same silent `None`: `-5` became `0.0` and was filed under "Cost updated.",
    which is this file's own erase-behind-a-green-banner pattern one branch over — and `0.0` is not the
    unset state, it is a real price of free, which beats every paid candidate in the tie-breaker, so a
    mistyped minus and a deliberately free model ended up indistinguishable in routing. The maintainer
    ruled a price is non-negative or unset, the same rule `schemas/admin.py`'s `ge=0.0` encodes and the
    field's own `pattern` already enforces in the browser; the config door says it too.
    """
    text = (value or "").strip()
    if not text:
        return None, None
    try:
        price = float(text)
    except ValueError:
        return None, (f"{label}: {text!r} is not a price. Expected a number in USD per million "
                      f"tokens, or empty to leave the model unpriced.")
    if not math.isfinite(price):
        return None, (f"{label}: {text!r} is not a price. A price must be finite — an infinite one "
                      f"beats every other model on cost forever, and a model that costs nothing is "
                      f"priced by entering 0.")
    if price < 0:
        return None, (f"{label}: {text!r} is not a price. A price is zero or more. A negative one is "
                      f"not a discount — the cost comparison adds it, so this model would win every "
                      f"comparison it appears in — and it is not the same as leaving the field empty, "
                      f"which means unpriced. Enter 0 for a model that costs nothing.")
    return price, None


# --------------------------------------------------------------------------- model params (#150)
async def _visible_model_rows(db: AsyncSession, user: User) -> list[tuple[ServerModel, Server, str]]:
    """Live model rows the viewer may edit: their own servers' for a normal user, every
    server's for an admin — the same scope the REST mirror applies. Tombstoned models and
    soft-deleted servers are excluded.

    The owner's username travels with each row (#678). The page groups by server, so an
    administrator sees foreign groups among their own, and a group that is not theirs has to say
    whose machine it is: the same reason a foreign server card prints its owner. Joined rather than
    looked up per group because this listing is already a join, and the row's owner is a name the
    page needs for every group, not for some.
    """
    stmt = (
        select(ServerModel, Server, User.username)
        .join(Server, Server.id == ServerModel.server_id)
        .join(User, User.id == Server.owner_id)
        .where(ServerModel.deleted_at.is_(None), Server.deleted_at.is_(None))
    )
    if not admin_authority_holds(user):        # #944, as on the costs page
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
    if not admin_authority_holds(user) and server.owner_id != user.id:   # #944
        return None
    return row, server


@router.get("/model-params")
async def model_params_page(
    request: Request,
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
    ``?server=`` narrows the page to one server — the link from that server's card; a value that
    is not an id lists every server and names the filter it dropped (#771).
    The page also answers "who may change a model's params" in its own copy (#678): the rule is
    stated above the list, and each group that is not the viewer's machine names its owner, because
    an administrator sees foreign servers among their own and is about to write on one.
    """
    if user is None:
        return RedirectResponse("/login", status_code=303)
    pairs = await _visible_model_rows(db, user)
    server, server_note = _q_id(request, "server", noun="a server id",
                                fallback="listing every server")
    if server is not None:
        pairs = [p for p in pairs if p[1].id == server]
    groups: list[dict] = []
    by_id: dict[int, dict] = {}
    for model_row, srv, owner_name in pairs:
        group = by_id.get(srv.id)
        if group is None:
            # Named for the viewer only when the machine is not theirs (#678). On their own server the
            # name would be their own, printed back at them.
            group = {"server": srv, "models": [],
                     "owner_name": None if srv.owner_id == user.id else owner_name}
            by_id[srv.id] = group
            groups.append(group)
        group["models"].append(_param_model_view(model_row))
    return render(request, "model_params.html", user=user, groups=groups,
                  fields=list(KNOWN_PARAM_FIELDS.values()), server_filter=server,
                  note=server_note)


def _is_param_scalar(value: object) -> bool:
    """True for values a single-line input can represent (bool is a typo here, not a scalar)."""
    return isinstance(value, (str, int, float)) and not isinstance(value, bool)


def _param_input_text(value: object) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))  # 20.0 → "20": inputs show numbers as operators type them
    return str(value)


def _params_fields(stored: dict) -> dict:
    """Split a stored generation-params blob into the structured-field inputs' values, the
    advanced-JSON remainder, and the collapsed-summary chip — shared by the Model params page and
    the virtual-model cards (#992). A known knob holding something an input cannot represent (an
    old hand-edited blob) rides in the advanced section and its input stays Default — the next
    save forces it to resolve, so the structured view never silently drops a stored value."""
    values = {k: _param_input_text(v) for k, v in stored.items()
              if k in KNOWN_PARAM_FIELDS and _is_param_scalar(v)}
    extras = {k: v for k, v in stored.items() if k not in values}
    chips = [f"{k} {_param_input_text(v)}" if _is_param_scalar(v)
             else f"{k} {json.dumps(v, separators=(',', ':'))}" for k, v in stored.items()]
    return {
        "values": values,
        "extra_json": json.dumps(extras) if extras else "",
        "summary": " · ".join(chips),  # no stored defaults -> empty summary -> no chip (#170)
        "has_defaults": bool(stored),
    }


def _param_model_view(row: ServerModel) -> dict:
    """One model row's view for the Model params page (#170)."""
    return {"row": row, **_params_fields(stored_params(row))}


def _profile_params_from_form(form: Any) -> str | None:
    """Parse the /virtual form's shared generation-params fields (#992).

    Returns None when the submission carried none of the params inputs (an older/partial POST), so
    an update that did not name them leaves the stored blob alone; otherwise runs build_params on
    the same structured knobs + custom-fields box the Model params page uses.
    """
    if not (any(f"f_{key}" in form for key in KNOWN_PARAM_FIELDS) or "params_extra" in form):
        return None
    known_raw = {key: str(form.get(f"f_{key}") or "") for key in KNOWN_PARAM_FIELDS}
    return build_params(known_raw, str(form.get("params_extra") or ""))


@router.post("/model-params/{row_id}")
async def model_params_update(
    request: Request,
    row_id: RowId,
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    if user is None:
        return RedirectResponse("/login", status_code=303)
    # #258: Starlette buffers a form — including any file field — with no limit, and this route only
    # reads a handful of fields. Refuse an oversized submission before the form is read, the same way
    # the proxy refuses a body (§7). #953: `body_too_large` rather than the announced-header helper,
    # because a chunked submission announces nothing and Starlette would have buffered it whole.
    if body_too_large(request):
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
    row_id: RowId,
    copy_from: str | None = Form(default=None),
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """Copy another visible model's stored params into this row — the easy-copy affordance
    the picker list on each server's group feeds. ``copy_from`` is that source row's numeric id,
    not a model name, and it must be a row this viewer can see as well. The stored text moves
    verbatim, so a source that keeps no defaults clears this row's; copying a row onto itself is
    refused with an error flash.

    ``copy_from`` is read here rather than bound as ``int`` (#778). As a bare ``Form(...)`` it was
    the framework's parse: a value SQLite cannot store reached ``_visible_model_row`` and came back
    as **500**, and a blank or a letter came back as the framework's JSON — the page of raw JSON
    #745 and #755 removed from the other forms. Read through :func:`_form_number` it is refused with
    the REST door's own sentence over the page it came from, and a value the storage cannot hold is
    refused before it is asked for.
    """
    if user is None:
        return RedirectResponse("/login", status_code=303)
    validate_csrf(request, csrf_token)
    source_id, error = _form_number(ModelParamsCopy, "copy_from", copy_from, required=True)
    if error is not None:
        return await _redirect(request, "/model-params", category="error", message=error)
    found = await _visible_model_row(db, user, row_id)
    if found is None:
        return await _redirect(request, "/model-params", category="error",
                               message="Model row not found.")
    row, srv = found
    source = await _visible_model_row(db, user, source_id)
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
    row_id: RowId,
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
        reasons.append("the engine no longer advertises it")
    if not owner_active:
        reasons.append("its owner's account is deactivated, so nothing routes to it")
    if server.id not in routable and owner_active:
        reasons.append(_PREVIEW_ACCESS_REASON if preview else "not shared with this account")
    if not server.enabled:
        reasons.append("switched off by its operator")
    elif not is_live(server, owner_active=owner_active):
        reasons.append("offline right now, so there is no route to it")
    if door not in parse_protocols(server.protocols_json):
        # #239: an empty probe result is *unknown*, not "OpenAI only", so it is reported as such —
        # routing still sends such a server OpenAI traffic, which is why it is requestable there.
        spoken = ", ".join(sorted(stored_protocols(server.protocols_json))) or "no protocol probe yet"
        other = "Anthropic Messages" if door == OPENAI else "OpenAI"
        reasons.append(f"reachable only over the {other} door; this server reports {spoken}")
    if not model_is_available(server, row.model_id):
        reasons.append("hidden by the model access control on this server")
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
    if not admin_authority_holds(identity):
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
    virtual models (#163). ``privacy`` previews the identity as a privacy-mode key: that flag is the
    only thing that ever distinguishes a key from its owner, because sharing and profile access are
    per user and never per key; a value that is not one of the page's yes-or-no words falls back to off
    and says so (#771). ``as_user`` renders another account's view, for an admin only; it is a
    read-only diagnostic that changes no share state (#141, #243), and a non-admin passing it is
    ignored. In that preview mode the page answers *is this id requestable for that account* and stops
    there: a row's reason names no share scope and no grantee, because the Servers page already shows
    both for a foreign server (#238's answer).
    """
    if user is None:
        return RedirectResponse("/login", status_code=303)
    # #771: `privacy` is a checkbox the filter bar reaches as `?privacy=on`, and a value the reader
    # mistyped used to be the framework's `bool_parsing` refusal - a page of JSON where the catalog was.
    # Off is the page's ordinary view, so that is the fallback, and the note says which identity the
    # rows describe rather than leaving a privacy-mode list to be read as an ordinary one.
    privacy, privacy_note = _q_flag(request, "privacy", noun=_FLAG_NOUN,
                                    fallback="listing the catalog for an ordinary key, not a "
                                             "privacy-mode one")
    door = ANTHROPIC if protocol == ANTHROPIC else OPENAI
    show_all = view == "all"

    identity = user
    notice: str | None = None
    wanted = as_user.strip()
    if wanted and admin_authority_holds(user):
        found = (await db.exec(
            # #677: the admin typing `Alice` in the filter means the same account as `alice`.
            select(User).where(func.lower(User.username) == fold_name(wanted)).order_by(User.id)
        )).first()
        if found is None or found.deleted_at is not None:
            notice = f"No active account named \"{wanted}\" — showing your own view instead."
        else:
            identity = found

    principal = KeyPrincipal(
        key_id=0, user_id=identity.id, priority=KeyPriority.medium,
        privacy_mode=privacy, is_admin=admin_authority_holds(identity),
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
                "reasoning_levels_json": sm.reasoning_levels_json,
                "status": sm.status.value,
                "context_length": sm.effective_context_length(),
                "declared_context_length": sm.declared_context_length,
                "reported_context_length": sm.context_length,
                "row_id": sm.id,
                "editable": admin_authority_holds(user) or server.owner_id == user.id,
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
                "reasoning_levels_json": row.reasoning_levels_json,
                "status": row.status.value,
                "context_length": row.effective_context_length(),
                "declared_context_length": row.declared_context_length,
                "reported_context_length": row.context_length,
                "row_id": row.id,
                "editable": admin_authority_holds(user) or host.owner_id == user.id,
            })
        concrete.sort(key=lambda c: c["public_id"])

        # Bare engine ids (#34): the model id without the `server/` prefix. The same bare id hosted by
        # several authorized servers is grouped into one row listing every server that offers it, so a
        # repeated id is not duplicated. Virtual models are excluded — this is concrete engine ids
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
                  as_user=wanted, privacy=privacy, notice=notice, note=privacy_note,
                  identity_label=identity.username, viewing_as_other=identity.id != user.id,
                  model_speeds=model_speeds, model_speeds_bare=model_speeds_bare,
                  speed_hours=_SPEED_WINDOW_HOURS, speed_min_samples=speed_report["min_samples"],
                  speed_min_text_tokens=speed_report["min_text_tokens"])


@router.post("/models/{row_id}/context")
async def model_context_update(
    request: Request,
    row_id: RowId,
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """Set or clear one model row's declared context length (#1071)."""
    if user is None:
        return RedirectResponse("/login", status_code=303)
    if body_too_large(request):
        return await _redirect(
            request, "/models", category="error",
            message=f"Submission exceeds the {human_body_limit(MAX_ADMIN_BODY_BYTES)} form limit.",
        )
    form = await request.form()
    validate_csrf(request, str(form.get("csrf_token") or ""))
    found = await _visible_model_row(db, user, row_id)
    if found is None:
        return await _redirect(request, "/models", category="error", message="Model row not found.")
    row, srv = found
    raw = str(form.get("declared_context_length") or "").strip()
    try:
        if not raw:
            value = None
        else:
            try:
                parsed = int(raw)
            except ValueError:
                parsed = 0
            value = validate_declared_context_length(parsed)
    except CapabilitiesError as exc:
        return await _redirect(request, "/models", category="error", message=str(exc))
    before = row.declared_context_length
    if before != value:
        row.declared_context_length = value
        db.add(row)
        await db.commit()
        await record_edit(
            db, srv, user,
            [f"{row.model_id}: declared context length changed from "
             f"{before if before is not None else 'unset'} to "
             f"{value if value is not None else 'unset'}"],
            source=EDIT_SOURCE_WEB,
        )
    return await _redirect(request, "/models", category="success",
                           message=f"Context length updated for {srv.name} · {row.model_id}.")


# --------------------------------------------------------------------------- settings (§10.1, §6.2)
# The page's wording lives in `settings_catalog` (#303): the labels, the tooltip prose, the card
# and group membership, and the Advanced tier. This module renders those structures into controls
# and owns no sentence about a setting, so the settings reference can read the same catalogue
# without a second copy of any description to drift from the page.

# Which keys' refusals state a rule the operator can act on (#325: the Gotify URL's query-string
# shape, a credential submitted as its mask) — the page's flash carries that sentence instead of a
# bare "Invalid value for X". Everything else keeps the old wording, because that text can echo what
# was submitted and there is no reason to repeat it back (#195).
_FLASH_CARRIES_THE_RULE: frozenset[str] = (
    frozenset(settings_catalog.NOTIFY_SETUP) | frozenset(settings_catalog.NOTIFY_SECRET)
)

# How many keys a save is allowed to name in the flash (#372). Naming them is the point — an operator
# who edited one field should read that field's name rather than a count — but the Advanced sections
# hold dozens of rows between them and a flash is a sentence, not a changelog. Past this many the rest
# are counted.
_FLASH_NAMES_KEYS = 4


def _named_keys(keys: list[str]) -> str:
    """Name the settings a save moved: up to four keys, then a count of the rest (#372)."""
    if len(keys) <= _FLASH_NAMES_KEYS:
        return ", ".join(keys)
    return f"{', '.join(keys[:_FLASH_NAMES_KEYS])} and {len(keys) - _FLASH_NAMES_KEYS} more"


def _posture_display(value: Any) -> str:
    """How a posture value prints on the page: a list as its entries, or as `empty`; a bool as `true`/`false`.

    #443 made one of the three posture keys a list of addresses. `str([])` would print `[]`, which
    reads like a rendering bug rather than "this router believes no proxy", and `bool([])` reads as
    `false`, which reads like a switch that is off when the list is simply empty.
    """
    if isinstance(value, list):
        return "empty" if not value else ", ".join(str(entry) for entry in value)
    return "true" if value else "false"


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
        help_text = settings_catalog.SETTING_MEANINGS.get(key)
        # #205: the tooltip opens with the identifier — the settings key and the env variable that
        # seeds it — so an operator can match the control to .env or an API payload. `title` is the
        # same content on one line for the no-JS path, where the native tooltip is the only one.
        tip_id = f"{key} · {env_var_name(key)}"
        # #325: a credential is never shown as its value — not in the control, not in the Default
        # column, which would print the environment's token beside it. The page reports only whether
        # one is configured and whether this router can still read it.
        secret = key in SECRET_RUNTIME_SETTINGS
        stored = getattr(settings, key)
        return {
            "key": key, "label": settings_catalog.SETTING_LABELS[key], "env": env_var_name(key),
            "type": typ.__name__,
            "value": "" if secret else getattr(settings, key),
            "default": "" if secret else defaults_map.get(key),
            "default_hidden": bool(secret and defaults_map.get(key)),
            "overridden": key in overrides,
            "lo": lo, "hi": hi,
            "range_text": f"at most {LENGTH_BOUNDS[key]} characters"
                          if key in LENGTH_BOUNDS else None,
            "secret": secret,
            "configured": bool(stored) if secret else None,
            "readable": credential_readable(stored) if secret else None,
            "help": help_text,
            "tip_id": tip_id,
            "title": f"{tip_id} — {help_text}" if help_text else tip_id,
        }

    branding = [_field(k) for k in settings_catalog.BRANDING_HELP]
    disclosure = [_field(k) for k in settings_catalog.DISCLOSURE_HELP]
    deployment = [_field(k) for k in settings_catalog.DEPLOYMENT_HELP]
    account = [_field(k) for k in settings_catalog.ACCOUNT_HELP]
    # #279: the posture card's controls carry the value this router treats as protected, read from
    # `POSTURE_SETTINGS` rather than restated here, so the page cannot drift from the rule the config
    # importer applies. `at_risk` is the same comparison the refusal makes, shown as a chip. #443
    # widened this to a list-valued key, so the comparison is no longer `bool(...) !=`: an empty list
    # is falsy, and `bool([]) != []` would have tagged every hardened deployment "protection off".
    # `default_text` and `hardened_text` are the same two values as the page prints them — a list as
    # its entries or as `empty`, a bool as `true`/`false` — rather than Python's spellings.
    posture = [{**_field(k), "hardened": POSTURE_SETTINGS[k],
                "at_risk": getattr(settings, k) != POSTURE_SETTINGS[k],
                "default_text": _posture_display(defaults_map.get(k)),
                "hardened_text": _posture_display(POSTURE_SETTINGS[k])}
               for k in settings_catalog.POSTURE_HELP]
    # #205: one card per routing group. #251 splits each group at its advanced keys; #1124 renders
    # each split inside the group's own card — the plain keys at the top of the card, the demoted
    # ones in that card's collapsed Advanced section. A group whose every key is demoted still
    # renders its heading and blurb, because its blurb is what explains the constants inside it.
    groups: list[dict] = []
    for name, title, blurb, keys in settings_catalog.ROUTING_GROUPS:
        plain = [k for k in keys if k not in settings_catalog.ADVANCED_KEYS]
        demoted = [k for k in keys if k in settings_catalog.ADVANCED_KEYS]
        groups.append({
            "name": name, "title": title, "blurb": blurb,
            "fields": [_field(k) for k in plain],
            "advanced": [_field(k) for k in demoted],
        })
    # Anything the cards and groups do not claim (a registry key added without a group) still has
    # to be editable, so it lands in a trailing "Other" card instead of vanishing from the page.
    claimed = (
        {"ip_allowlist"} | set(settings_catalog.DEPLOYMENT_HELP)
        | set(settings_catalog.DISCLOSURE_HELP) | set(settings_catalog.ACCOUNT_HELP)
        | set(settings_catalog.BRANDING_HELP) | set(settings_catalog.POSTURE_HELP)
        | settings_catalog.NOTIFY_KEYS
        | {k for _, _, _, keys in settings_catalog.ROUTING_GROUPS for k in keys}
    )
    ungrouped = [_field(key) for key in RUNTIME_SETTINGS if key not in claimed]
    notify_toggles = [{**_field(key), "label": label}
                    for key, label in settings_catalog.NOTIFY_TOGGLES.items()]
    # #325: Gotify's credential rides the same card as its URL and renders as its own masked
    # control (`f.secret` in the table macro), so the two halves of "point alerts at this server"
    # are answered in one place.
    notify_setup = [_field(key) for key in settings_catalog.NOTIFY_SETUP] + [
        _field(key) for key in settings_catalog.NOTIFY_SECRET
    ]
    # #390: the shape a Gotify URL can have that saves cleanly and delivers nothing, named on the
    # card rather than only in the flash that follows the save. Gotify's own application screen shows
    # the address of its *web page*, an address that trips none of #325's write-time refusals, so the
    # panel has to say so where the operator is looking at the field.
    saved_gotify_url = str(getattr(settings, "notify_gotify_url", "") or "")
    notify_gotify_problems = gotify_url_problems(saved_gotify_url) if saved_gotify_url else ()
    # #1230: the deployment's own channels, through the one outward shape a channel has — masked
    # target, no token. The settings page is admin-gated above, which is the audience these rows have:
    # a sentinel row is the deployment's, not any account's, so it is listed where the deployment is
    # managed and nowhere else.
    deployment_channels = [channel_out(row) for row in await rows_for(db, None)]
    # #451, ruled 2026-12-13 option 1: `allow_private_engine_urls` stays on by default, so the control that
    # keeps a stranger off the operator's private network is registration itself. The warning is shown where
    # the risk is created — public signup on, while the dial flag is on — and only there: with signup closed
    # an account exists only because an operator issued an invite code or created it, so the chain the
    # ticket measured has no stranger in it. Auto-approve decides how much of that control is left, which is
    # why the card's warning says which of the two sentences applies rather than assuming one.
    signup_dials_private_network = bool(settings.allow_public_signup and settings.allow_private_engine_urls)
    # #251, reshaped by #1124: the notification tuning constants get their own collapsed Advanced
    # section on this card, under the group's own explanation, instead of joining a page-level card.
    notify_advanced = {
        "blurb": settings_catalog.NOTIFY_ADVANCED_GROUP[2],
        "fields": [_field(key) for key in settings_catalog.NOTIFY_ADVANCED_GROUP[3]],
    }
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
    # #908: the build identity the admin API already answers, on the page an operator looks at when
    # asking "what is this box running". Same reader as `GET /admin/api/v1/build` — one process, one
    # answer — and the page is already admin-gated, which is the audience #464 ruled for a build string.
    build = await buildinfo.as_dict(db)
    return render(
        request, "settings.html", user=user,
        branding=branding, disclosure=disclosure, deployment=deployment, account=account,
        posture=posture,
        public_lax=inspect_public_posture(settings),
        groups=groups,
        notify_advanced=notify_advanced,
        ungrouped=ungrouped,
        notify_toggles=notify_toggles, notify_setup=notify_setup,
        notify_gotify_problems=notify_gotify_problems,
        deployment_channels=deployment_channels,
        signup_dials_private_network=signup_dials_private_network,
        auto_approve_on=bool(getattr(settings, "signup_auto_approve", False)),
        ip_allowlist_field=_field("ip_allowlist"),
        allowlist=list(getattr(settings, "ip_allowlist", [])),
        engine_keys=engine_keys,
        session_epoch=session_epoch,
        build=build,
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
    # `body_too_large`, not the announced-header helper: this is a self-guarded path, so the floor reads
    # the body and leaves its measurement on the scope, and a chunked submission that announced nothing
    # is refused here with this page's own flash instead of being buffered whole (#258, #953).
    if body_too_large(request):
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
    # #325: a credential control posts an empty box when the operator did not type one, and empty has
    # to mean "leave it alone" rather than "clear it" — otherwise saving any other field on this page
    # would wipe the Gotify token, since every visible card is posted on every Save. The Reset button
    # beside the field is the way to clear a credential, and it falls back to the environment.
    for key in SECRET_RUNTIME_SETTINGS:
        if key in values and not str(values[key] or "").strip():
            del values[key]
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
        # Distinct from the `key` the loop above leaves bound: that one is always a settings key,
        # this one is `None` when the exception came from somewhere with no key to name.
        bad_key = getattr(exc, "key", None)
        # #325: these two keys refuse a *shape* rather than a bad number, and the sentence explains
        # the rule (a query string would carry the app token into the log; the mask is not a
        # credential). That wording is the router's own and quotes nothing the operator typed, so the
        # flash can carry it. Elsewhere the page still names only the key, because the text there is
        # free to repeat what was submitted (#195).
        rule = str(exc) if bad_key in _FLASH_CARRIES_THE_RULE else ""
        message = (
            f"Invalid value for {bad_key}: {rule}" if bad_key and rule
            else f"Invalid value for {bad_key}." if bad_key
            else "Invalid value."
        )
        return await _redirect(
            request,
            "/settings",
            category="error",
            message=message,
        )
    # #372: `actions` holds only the keys whose stored value moved, so this says what the save did
    # rather than what the page posted. The names are the point — an operator who edited one field
    # should read one field's name, and a Save bar that fired on an already-correct value should say
    # nothing happened. The list is capped because a whole-card save can name a dozen keys, and a
    # flash is not a changelog.
    updated = [key for key, action in actions.items() if action == "set"]
    cleared = [key for key, action in actions.items() if action == "cleared"]
    parts = []
    if updated:
        parts.append(f"updated {_named_keys(updated)}")
    if cleared:
        parts.append(f"reset {_named_keys(cleared)} to env default")
    message = "Saved: " + ", ".join(parts) if parts else "No changes."
    # #277: a switch move that stopped or restored machines is the half of this save an operator
    # cannot see on this page — the servers it names live on another one — so it is said in the
    # same flash rather than stacked under it as a second message.
    notice = guard_reports[0].notice() if guard_reports else None
    if notice:
        message = f"{message} {notice}"
    # #390: the shape #325's write does not refuse, because that guard checks the shape that would
    # leak the app token, not the shape that would arrive. Pasting the address off Gotify's own
    # application screen saves cleanly and delivers nothing, and every notification dies as a 404 in
    # a log the operator never opens. So the save that introduced it says so. Only a save that moved
    # this key warns: the page posts every visible field on every Save, so warning on the posted
    # value would nag on an unrelated edit, while the card itself carries the warning persistently.
    # Nothing here rewrites the URL — a channel aimed at the wrong place is the operator's fact to
    # fix, and silently editing a saved setting is how a router dials somewhere nobody wrote down.
    category = "success"
    if "notify_gotify_url" in updated:
        problems = gotify_url_problems(str(get_settings().notify_gotify_url or ""))
        if problems:
            category = "warn"
            message = f"{message} {' '.join(problems)}"
    return await _redirect(request, "/settings", category=category, message=message)


@router.post("/settings/notify/test")
async def settings_notify_test(
    request: Request,
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
):
    """One probe event to every notification provider, reported per provider (#390).

    The Notifications card had fields and no way to ask whether the channel those fields describe
    actually carries anything. That is not a missing nicety: the measurement that opened the ticket
    was an operator who pasted the address Gotify's own application screen shows —
    `https://host/#/applications`, the address of the **web page** — which saves cleanly, sends
    every notification to the web root, and fails as a `404` line in a log nobody reads. Absent a
    way to ask, a mis-pointed channel and a working one look identical from the panel.

    The probe is `manager.test_providers`, not `emit`: a button that queued an event and returned
    would answer with whatever the bus happened to do with it later — the queue, the storm guard and
    the per-event switches all being reasons an alert might not go out that say nothing about whether
    the channel is wired. Here the question is only "does this provider reach its target", so the
    providers are called directly and each one's answer is reported.

    Gotify's URL is re-checked against `gotify_url_problems` even when the provider reported `sent`:
    the provider treats only `>= 400` as failure, so a host whose web root answers `200` makes a
    send to a fragment-shaped URL **look** successful while delivering nothing. A green tile over
    that would be the same failure with better manners.
    """
    if (resp := await _require_admin_page(request, user)) is not None:
        return resp
    validate_csrf(request, csrf_token)
    actor_name = user.username if user is not None else "an operator"
    outcomes = await get_manager().test_providers(ProbeNotification(actor_name=actor_name))
    summary = "; ".join(f"{name}: {outcome}" for name, outcome in outcomes)
    # A provider that answered `n/a` has no deployment-wide channel to be wrong about (#683), so it
    # is not counted here: flash-error over a deployment whose Gotify and log channels both answered
    # would send an operator hunting for a broken webhook that does not exist, which is #390's failure
    # pointed the other way. What was dialled still has to have answered. The success sentence keeps
    # its exact wording — it is a translated catalog id, and the per-provider line above already shows
    # which entry the sentence is not speaking about.
    dialled = [outcome for _, outcome in outcomes if not outcome.startswith("n/a:")]
    problems = gotify_url_problems(str(get_settings().notify_gotify_url or ""))
    if problems:
        summary = f"{summary}. {' '.join(problems)}"
        category = "warn" if dialled and all(outcome == "sent" for outcome in dialled) else "error"
    elif not dialled or any(outcome != "sent" for outcome in dialled):
        summary = f"{summary}. Nothing was delivered — the answer above names why."
        category = "error"
    else:
        summary = f"{summary}. Each provider took the probe, so the channels are wired."
        category = "success"
    return await _redirect(request, "/settings", category=category, message=summary)


@router.post("/settings/deployment-channels")
async def settings_deployment_channel_add(
    request: Request,
    provider: str = Form(default=""),
    label: str = Form(default=""),
    target: str = Form(default=""),
    # Text, like every field on this page: an empty box posts empty, and the rules below decide
    # whether that is a refusal. A Gotify app token lives here; a Discord form leaves it blank.
    token: str = Form(default=""),
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """Add one deployment-wide notification channel (#1230).

    The rules are `notify/channels.prepare_channel`'s with `user_id=None` — the same ones the REST
    door runs — so the page cannot accept a target the API would refuse. Admin-gated like the rest of
    this page: a sentinel row is the deployment's, and there is no owner to attach it to.
    """
    if (resp := await _require_admin_page(request, user)) is not None:
        return resp
    validate_csrf(request, csrf_token)

    try:
        row = await prepare_channel(
            db,
            user_id=None,
            provider=provider.strip().lower(),
            label=label,
            target=target,
            token=token,
        )
    except ValueError as exc:  # ChannelRefusal; the wording names what to fix
        return await _redirect(
            request, "/settings", category="error", message=str(exc),
        )

    db.add(row)
    await db.commit()
    return await _redirect(
        request, "/settings", category="success",
        message=(
            f"Deployment channel \"{row.label}\" added. Every event reaches it now, beside the "
            "Gotify address above — *Send a test* beside it confirms the provider answered."
        ),
    )


@router.post("/settings/deployment-channels/test")
async def settings_deployment_channel_test(
    request: Request,
    # Text rather than `int` (#778's rule for numeric form fields): the framework's parse would answer
    # a malformed value with JSON on a page that came from a form.
    channel_id: str = Form(...),
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """Send one test notification to one of the deployment's channels (#1230, #390's rule).

    The send is the answer: the outcome is what the provider returned, read through the same
    `deliver` a real event travels. An account's channel id gets the same sentence an unknown id
    does — this card is the deployment's, and it says nothing about anyone else's rows.
    """
    if (resp := await _require_admin_page(request, user)) is not None:
        return resp
    validate_csrf(request, csrf_token)

    row = await _deployment_channel(db, channel_id)
    if row is None:
        return await _redirect(
            request, "/settings", category="error",
            message="That deployment channel no longer exists, or is an account's own.",
        )
    outcome, detail = await test_channel(row)
    if outcome == "sent":
        return await _redirect(
            request, "/settings", category="success",
            message=f"Test sent to \"{row.label}\": the provider answered.",
        )
    category = "warn" if outcome == "skipped" else "error"
    return await _redirect(
        request, "/settings", category=category,
        message=f"Test to \"{row.label}\" did not go: {detail}.",
    )


@router.post("/settings/deployment-channels/remove")
async def settings_deployment_channel_remove(
    request: Request,
    channel_id: str = Form(...),
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """Remove one of the deployment's channels (#1230).

    The row is deleted, not disabled: nothing keys off a channel row, so there is no history a
    tombstone would protect. An account's channel id gets the same sentence an unknown id does —
    this card is the deployment's, and #683's owner-only rule keeps everybody else's rows out of it.
    """
    if (resp := await _require_admin_page(request, user)) is not None:
        return resp
    validate_csrf(request, csrf_token)

    row = await _deployment_channel(db, channel_id)
    if row is None:
        return await _redirect(
            request, "/settings", category="error",
            message="That deployment channel no longer exists, or is an account's own.",
        )
    label = row.label
    await db.delete(row)
    await db.commit()
    return await _redirect(
        request, "/settings", category="success",
        message=f"Deployment channel \"{label}\" removed. Nothing is delivered there any more.",
    )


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


# --------------------------------------------------------------------------- peers (#1177 stage 1)
#
# The console half of a federation. Every write here goes through the same function the REST door
# uses (`admin/peering.py`), so the page cannot offer a button its own route would refuse, and a
# refusal arrives as that module's `HTTPException` in the door's own sentence — printed as a flash
# rather than reworded. `docs/peering.md` is the model; `docs/admin-api.md` §5 is the REST surface
# this mirrors.
#
# One rule no template gets to forget: a peering code exists in exactly one response. `new_code` is
# passed to the render that minted it and to no other, so "did this page ever print it" is answerable
# from this file rather than from the markup.

async def _peers_render(request: Request, user: User, db: AsyncSession, *,
                        new_code: str | None = None, new_code_for: str | None = None):
    """Render the peers this viewer may act on: their own, and every account's for an administrator.

    `owned` is what keeps the cards honest (#141): a card for somebody else's peer renders its state
    and its proof, and offers only the two writes an administrator holds — pause and delete. Rendering
    a Resume or a New-code button on a foreign card would advertise a write the route refuses with 403.
    `new_code` reaches exactly the one render that minted it, and carries the handle it belongs to so
    the shown-once box says which peer it opens (§7).
    """
    stmt = select(Peer).where(Peer.deleted_at.is_(None)).order_by(Peer.id)
    if not admin_authority_holds(user):
        stmt = stmt.where(Peer.owner_id == user.id)
    rows = (await db.exec(stmt)).all()
    usernames = {u.id: u.username for u in (await db.exec(select(User))).all()}
    return render(
        request, "peers.html", user=user,
        peers=[peer_view(row) for row in rows],
        owned={row.id: row.owner_id == user.id for row in rows},
        # Keyed by peer, not by account: `PeerOut` carries no `owner_id` on purpose (it is the operator's
        # view of a federation, not a row), and the card's "invited by X" line is the only place an
        # administrator sees whose relationship this is.
        owner_names={row.id: usernames.get(row.owner_id) for row in rows},
        # #1206: §8's check needs both fingerprints on two screens. This page already prints what a peer
        # proved about itself; `own_identity` is the same helper the REST door reads, so the string here is
        # byte-for-byte the one that peer's operator is holding. It is router-wide, so a second account
        # sees the same value it would get from `GET /admin/api/v1/peering/identity`.
        own_identity=await own_identity(db),
        new_code=new_code, new_code_for=new_code_for,
        handle_hint=HANDLE_HINT, https_hint=HTTPS_HINT,
    )


@router.get("/peers")
async def peers_page(
    request: Request,
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """Every federation this account invited, with what the other router has proved so far."""
    if user is None:
        return RedirectResponse("/login", status_code=303)
    return await _peers_render(request, user, db)


@router.post("/peers")
async def peers_invite(
    request: Request,
    # #755: a cleared box is this page's sentence, not the framework's JSON 422.
    handle: str | None = Form(default=None),
    base_url: str | None = Form(default=None),
    display_name: str | None = Form(default=None),
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """Invite a peer and print its peering code — the only time that value is ever shown (§7)."""
    if user is None:
        return RedirectResponse("/login", status_code=303)
    validate_csrf(request, csrf_token)
    # #292: an invite mints a credential, so a suspended account cannot open a federation.
    if (resp := await _refuse_suspended_write(request, user, "/peers")) is not None:
        return resp
    handle_word, error = _form_word("Handle", handle)
    if error is not None:
        return await _redirect(request, "/peers", category="error", message=error)
    too_long = _form_length(PeerCreate, "handle", handle_word)
    if too_long is not None:
        return await _redirect(request, "/peers", category="error", message=too_long)
    address_word, error = _form_word("Peer address", base_url)
    if error is not None:
        return await _redirect(request, "/peers", category="error", message=error)
    label = (display_name or "").strip() or None
    if label is not None:
        too_long = _form_length(PeerCreate, "display_name", label)
        if too_long is not None:
            return await _redirect(request, "/peers", category="error", message=too_long)
    try:
        row, code = await invite_peer(db, actor=user, handle=handle_word,
                                      base_url=address_word, display_name=label)
    except HTTPException as exc:
        # The slug hint, the namespace collision (#207) and the address guard (#284) all refuse in
        # their own words; the page repeats them rather than writing its own.
        return await _redirect(request, "/peers", category="error", message=str(exc.detail))
    await db.commit()
    return await _peers_render(request, user, db, new_code=code, new_code_for=row.handle)


@router.post("/peers/{peer_id}")
async def peers_edit(
    request: Request,
    peer_id: RowId,
    display_name: str | None = Form(default=None),
    base_url: str | None = Form(default=None),
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """Rename the label or re-point the address. Re-pointing is the owner's alone (#141, #822).

    Every write on this page takes `_refuse_suspended_write`, unlike the Servers page's create-only
    pattern: `admin/peering.py` gates all seven peer routes with `require_active_account`, and a page
    that let a parked account pause, resume, paste or delete from a card would be a second door with
    looser rules than the first (#1203's rule that a card cannot offer a write its own route refuses).
    """
    if user is None:
        return RedirectResponse("/login", status_code=303)
    validate_csrf(request, csrf_token)
    if (resp := await _refuse_suspended_write(request, user, "/peers")) is not None:
        return resp
    label = (display_name or "").strip() or None
    address = (base_url or "").strip() or None
    if label is not None:
        too_long = _form_length(PeerCreate, "display_name", label)
        if too_long is not None:
            return await _redirect(request, "/peers", category="error", message=too_long)
    if label is None and address is None:
        # An empty form is not an edit (#243): the route would stamp `updated_at` and flash "updated"
        # over a card that changed nothing.
        return await _redirect(request, "/peers", category="error",
                               message="Nothing to change: set the label or the address.")
    try:
        # `state=None` never moves a tenant, so the third element is always None here; the unpack
        # matches `edit_peer`'s shape anyway rather than a second signature to keep in step.
        row, cut_target, _tenant_evict = await edit_peer(db, await live_peer(db, peer_id, user),
                                                         actor=user, display_name=label,
                                                         base_url=address, state=None)
    except HTTPException as exc:
        return await _redirect(request, "/peers", category="error", message=str(exc.detail))
    await db.commit()
    if cut_target is not None:
        cut_peer_queue(cut_target[0] or 0, cut_target[1])
    return await _redirect(request, "/peers", category="success",
                           message=f"Peer {row.handle} updated.")


@router.post("/peers/{peer_id}/state")
async def peers_set_state(
    request: Request,
    peer_id: RowId,
    state: str | None = Form(default=None),
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """Pause or resume a federation, and cut or restore the queue parked on its catalog (#406).

    Pausing narrows, so an administrator may do it on a peer they do not own; resuming widens and is
    the owner's, and only for a peer that has already proved its key (§3). A paused peer that has never
    handshook has no `active` to return to, so its card posts `invited` instead — the state it was in
    before the pause (#1204). All three refusals are `edit_peer`'s sentences, so the card that offered
    the button and the code that refused it say the same thing.
    """
    if user is None:
        return RedirectResponse("/login", status_code=303)
    validate_csrf(request, csrf_token)
    if (resp := await _refuse_suspended_write(request, user, "/peers")) is not None:
        return resp
    choice, error = _enum_choice(PeerState, state, "peer state")
    if error is not None:
        return await _redirect(request, "/peers", category="error", message=error)
    if choice is None:
        return await _redirect(request, "/peers", category="error",
                               message="peer state: Field required")
    try:
        row, cut_target, tenant_evict = await edit_peer(db, await live_peer(db, peer_id, user),
                                                        actor=user, display_name=None,
                                                        base_url=None, state=choice)
    except HTTPException as exc:
        return await _redirect(request, "/peers", category="error", message=str(exc.detail))
    await db.commit()
    if cut_target is not None:
        cut_peer_queue(cut_target[0] or 0, cut_target[1])
    if tenant_evict is not None:
        # #1199: pausing deactivated the tenant, and its cached principals must go after the commit
        # — the ordering #959 fixed for every deactivation surface.
        evict_user_keys(tenant_evict)
    if row.state is PeerState.paused:
        sentence = f"Peer {row.handle} paused. Its models are out of rotation."
    elif row.state is PeerState.active:
        sentence = f"Peer {row.handle} resumed. Its models are routable as {row.handle}/… again."
    else:
        # The undo of a pause on a peer that has never handshook (#1204). Nothing was routing, so this
        # says what is possible again rather than what is routable, and names the one thing that could
        # still stop the next dial: an invite window that closed while the peer was held.
        sentence = (f"Peer {row.handle} is back to invited, and can be handshook again. If its peering "
                    "code has expired since, mint a fresh one first.")
    return await _redirect(request, "/peers", category="success", message=sentence)


@router.post("/peers/{peer_id}/rotate-code")
async def peers_rotate_code(
    request: Request,
    peer_id: RowId,
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """Replace the invite code and print the new one, once; the old paste stops working (§7)."""
    if user is None:
        return RedirectResponse("/login", status_code=303)
    validate_csrf(request, csrf_token)
    if (resp := await _refuse_suspended_write(request, user, "/peers")) is not None:
        return resp
    try:
        row, code = await rotate_code(db, row=await live_peer(db, peer_id, user), actor=user)
    except HTTPException as exc:
        return await _redirect(request, "/peers", category="error", message=str(exc.detail))
    await db.commit()
    return await _peers_render(request, user, db, new_code=code, new_code_for=row.handle)


@router.post("/peers/{peer_id}/remote-code")
async def peers_paste_code(
    request: Request,
    peer_id: RowId,
    code: str | None = Form(default=None),
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """Store the peering code *their* router minted for us. The value is never printed back."""
    if user is None:
        return RedirectResponse("/login", status_code=303)
    validate_csrf(request, csrf_token)
    if (resp := await _refuse_suspended_write(request, user, "/peers")) is not None:
        return resp
    code_word, error = _form_word("Their peering code", code)
    if error is not None:
        return await _redirect(request, "/peers", category="error", message=error)
    try:
        row = await accept_remote_code(db, row=await live_peer(db, peer_id, user),
                                       actor=user, code=code_word)
    except HTTPException as exc:
        return await _redirect(request, "/peers", category="error", message=str(exc.detail))
    await db.commit()
    return await _redirect(
        request, "/peers", category="success",
        message=f"Stored the code for peer {row.handle}. It is not shown again — start the handshake.",
    )


@router.post("/peers/{peer_id}/handshake")
async def peers_handshake(
    request: Request,
    peer_id: RowId,
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """Dial the peer, prove this instance, and record the identity it proved back (§8).

    The success flash carries the fingerprint: §8's trust-on-first-use is two operators reading one
    string, and this page is the half of that reading this side can do. A failed dial changes nothing
    and flashes the peer's own sentence, which is why `last_error` is also on the card — the operator
    cannot see the other machine.
    """
    if user is None:
        return RedirectResponse("/login", status_code=303)
    validate_csrf(request, csrf_token)
    if (resp := await _refuse_suspended_write(request, user, "/peers")) is not None:
        return resp
    try:
        row = await begin_handshake(db, row=await live_peer(db, peer_id, user), actor=user)
    except HTTPException as exc:
        return await _redirect(request, "/peers", category="error", message=str(exc.detail))
    view = peer_view(row)
    return await _redirect(
        request, "/peers", category="success",
        message=(f"Peer {row.handle} verified. Its key fingerprint is "
                 f"{view.remote_key_fingerprint} — read it against the other operator's screen."),
    )


@router.post("/peers/{peer_id}/delete")
async def peers_delete(
    request: Request,
    peer_id: RowId,
    csrf_token: str = Form(...),
    user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(session_scope),
):
    """Revoke a federation: both codes and the outstanding nonce are destroyed, and the handle frees.

    Deleting narrows, so an administrator may do it on a peer they do not own (#141). The catalog row
    goes through the ordinary server tombstone, so request history keeps its attribution while the
    federated ids leave the wire.
    """
    if user is None:
        return RedirectResponse("/login", status_code=303)
    validate_csrf(request, csrf_token)
    if (resp := await _refuse_suspended_write(request, user, "/peers")) is not None:
        return resp
    try:
        row = await live_peer(db, peer_id, user)
    except HTTPException as exc:
        return await _redirect(request, "/peers", category="error", message=str(exc.detail))
    handle = row.handle
    tenant_id = await revoke_peer(db, row)
    await db.commit()
    if tenant_id is not None:
        # #1199: the tenant's cached principals must go after the commit (#959's ordering), or the
        # next request re-caches a key the cascade just revoked.
        evict_user_keys(tenant_id)
    return await _redirect(
        request, "/peers", category="success",
        message=(f"Peer {handle} removed. Both peering codes are destroyed and the handle "
                 f"{handle} is free to invite again."),
    )
