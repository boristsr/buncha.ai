"""Runtime settings overrides (§6.2, §10.1 Settings page, §10.2 config).

A whitelist of ``Settings`` fields can be changed at runtime and persisted to the
``Setting`` table (key → JSON value). Overrides are applied to the cached ``Settings``
instance, which routing code reads fresh via ``get_settings()``, so a change takes effect
immediately without a restart. Secrets and boot-only fields (secret key, data dir, host/
port, bootstrap credentials) are deliberately excluded. The agent-command knobs (public
URL, agent image, container name) only shape the generated docker command, and the
``allow_private_engine_urls`` SSRF guard is read per request, so all four are safe to
override live and reset back to their env/default value.

Whole documents are written atomically (#259): ``apply_runtime_settings`` validates every
key against a staging copy of the effective settings and only then writes, so a refused
write leaves nothing live. The single-key helpers below stay for the surfaces that act on
one key at a time — the per-field Reset and the config importer's tolerant skip.

Three keys are **security posture** rather than tuning (`POSTURE_SETTINGS` below, #279): the
runtime write paths keep accepting them in either direction, because an operator editing the
Settings page or `PUT /settings` on this router is making that router's own decision, while the
bulk config document — which travels between machines — refuses a laxing move unless the call
acknowledges it (`posture_move` is what that importer consults).
"""
from __future__ import annotations

import copy
import json
import re
from typing import Any

from sqlmodel import select

from .config import ENV_PREFIX, Settings, get_settings, normalize_security_contact
from .db import get_session_factory
from .logging_config import get_logger
from .models import Setting
from .net import parse_allowlist

# key -> (type, min, max). None bounds are unbounded. Only these keys are runtime-editable.
RUNTIME_SETTINGS: dict[str, tuple[type, float | None, float | None]] = {
    "log_level": (str, None, None),
    "queue_global_depth": (int, 1, 100_000),
    "queue_per_server_factor": (int, 1, 1000),
    "queue_wait_timeout_s": (float, 0.0, 3600.0),
    "family_affinity_max_wait_s": (float, 0.0, 3600.0),  # #154, read per drain
    "cancel_queued_on_disconnect": (bool, None, None),  # #169 kill switch, read per admission
    "client_disconnect_poll_s": (float, 0.05, 30.0),  # #169 disconnect-check cadence
    "pin_ttl_s": (int, 1, 86_400),
    # Conversation identity telemetry (#165 Phase 1): all read per request, so web-UI edits take
    # effect immediately; with conv_telemetry_enabled off nothing is hashed and the identity
    # RequestLog columns stay NULL.
    "conv_telemetry_enabled": (bool, None, None),  # #165 kill switch, read per request
    "conv_block_chars": (int, 64, 262_144),  # #165 prefix-block granularity (canonical chars)
    "conv_ttl_s": (int, 60, 86_400),  # #165 conversation idle window
    # Residency shadow (#165 Phase 2b): read per dispatch, so a web-UI edit takes effect on the
    # next request. With conv_shadow_enabled off the planner does no work at all and the shadow
    # RequestLog columns stay NULL — routing is byte-identical to before the feature.
    "conv_shadow_enabled": (bool, None, None),  # #165 shadow kill switch, read per dispatch
    "conv_residency_floor_chars": (int, 1_024, 4_194_304),  # #165 residency floor (canonical chars)
    "conv_residency_window_s": (int, 1, 3600),  # #165 base protection horizon
    "conv_residency_deficit_turns": (int, 0, 100),  # #165 turns added to the horizon
    "conv_residency_hold_cap_s": (int, 1, 3600),  # #165 starvation floor for any shadow hold
    "conv_prefill_ms_per_kchar": (float, 1.0, 100_000.0),  # #165 price of a lost prefix
    "keepalive_interval_s": (float, 0.5, 300.0),
    "rate_limit_per_key_per_min": (int, 0, 1_000_000),
    # #212: two address buckets — keyless/bad-credential traffic (on by default) and
    # authenticated traffic (opt-in, since one address may be a whole office).
    "rate_limit_per_ip_unauth_per_min": (int, 0, 1_000_000),
    "rate_limit_per_ip_per_min": (int, 0, 1_000_000),
    # #270: live realtime sockets, counted per key and per address. The lower bound is 0 for both
    # (off), but the key one ships above 0 — a bound a deployment has to switch on protects nobody,
    # which is the whole complaint the ticket came from. The queue bound is bounded below by 1: a
    # bound of 0 would mean refusing every second event in a conversation, which is not a bound but
    # a broken session.
    "realtime_max_sessions_per_key": (int, 0, 10_000),
    "realtime_max_sessions_per_ip": (int, 0, 10_000),
    "realtime_max_queued_events": (int, 1, 10_000),
    # #208: keyless /v1 access, read per request. Its own guard is not a range but a pair — see
    # `SettingPolicyError` — because the knob is only safe beside the bucket above.
    "allow_anonymous_access": (bool, None, None),
    # #208's size half: the byte cap for a request that arrives with no credential, read per
    # request. The lower bound is 1 MB rather than 0 on purpose — a rate bucket says how often a
    # keyless client may ask, never how much one ask may cost, and this cap exists so that answer
    # always exists. It can be raised to (and past) `max_request_body_bytes` below; past that point
    # the general cap is what binds.
    "anonymous_max_request_body_bytes": (int, 1_048_576, 1_073_741_824),
    "health_check_interval_s": (float, 1.0, 3600.0),
    "health_failure_threshold": (int, 1, 100),
    # Slow-response guard (#221): read per request, so the threshold can be tightened to hunt a
    # regression and quieted again without a restart. 0 = guard off.
    "slow_response_log_ms": (float, 0.0, 60_000.0),
    # Warm-handoff guard (#103) + failover backoff (#104): all read per request / per
    # admission, so edits take effect immediately.
    "warm_guard_enabled": (bool, None, None),
    "warm_state_cache_s": (float, 0.25, 60.0),
    "warm_valid_s": (float, 1.0, 3600.0),
    "warm_probe_timeout_s": (float, 1.0, 900.0),
    "warm_probe_wait_s": (float, 0.1, 3600.0),  # #180 engine-wide probe gate bound, read per admission
    "warm_wait_timeout_s": (float, 0.0, 3600.0),
    "warm_cooldown_s": (float, 0.0, 3600.0),
    "warm_busy_cooldown_s": (float, 0.0, 3600.0),  # #181 swap-signature re-check window, read per probe
    "warm_instant_failure_ms": (int, 0, 60_000),
    "failover_backoff_s": (float, 0.0, 30.0),
    "request_log_retention_days": (int, 1, 3650),
    "retention_interval_s": (float, 60.0, 86_400.0),
    # Notification framework (#110): master switch + per-provider disable list; the spike
    # knobs are read fresh on every bus tick, so edits take effect within one cadence.
    # (notify_queue_max is boot-only: the bus queue is sized once at construction.)
    "notify_enabled": (bool, None, None),
    "notify_disabled_providers": (list, None, None),
    "notify_check_interval_s": (float, 5.0, 3600.0),
    "notify_rate_limit_per_min": (int, 0, 100_000),
    "notify_spike_enabled": (bool, None, None),
    "notify_spike_window_s": (int, 10, 3600),
    "notify_spike_factor": (float, 1.0, 100.0),
    "notify_spike_min_rpm": (int, 0, 1_000_000),
    "notify_spike_cooldown_s": (int, 0, 86_400),
    # Event gating + Gotify knobs (#111). The Gotify URL/token are deliberately absent:
    # provider secrets are env-only (config.py), so they are never Settings rows.
    "notify_status_enabled": (bool, None, None),
    "notify_signup_enabled": (bool, None, None),
    "notify_login_storm_enabled": (bool, None, None),  # #244
    "notify_server_edit_enabled": (bool, None, None),  # #243 D: admin edits of foreign servers
    "notify_servers": (list, None, None),
    "notify_gotify_priority": (int, 0, 10),
    "upstream_connect_timeout": (float, 0.5, 120.0),
    "upstream_read_timeout": (float, 1.0, 3600.0),
    # Request body cap (§7): rejected with 413 before the body is buffered.
    "max_request_body_bytes": (int, 1_048_576, 1_073_741_824),
    "score_w_tps": (float, 0.0, 1.0),
    "score_w_lat": (float, 0.0, 1.0),
    "score_w_err": (float, 0.0, 1.0),
    "score_w_load": (float, 0.0, 1.0),
    "score_w_node": (float, 0.0, 1.0),
    "node_fast_tps_threshold": (float, 0.0, 100_000.0),
    "response_state_ttl_s": (int, 1, 86_400),
    "cookie_secure": (bool, None, None),
    # Client IP allow list (§11): a list of addresses / CIDR ranges. Empty = allow all.
    "ip_allowlist": (list, None, None),
    "trust_forwarded_for": (bool, None, None),
    # Failed-sign-in guard (#244): read per attempt, so an operator can tighten the threshold
    # during an incident and loosen it again without a restart. 0 on the cap or the delay turns
    # that half of the guard off.
    "login_fail_threshold": (int, 1, 1000),
    "login_fail_window_s": (int, 1, 86_400),
    "login_backoff_max_s": (int, 0, 3600),
    "login_ip_limit_per_min": (int, 0, 100_000),
    # Sign-up throttle (#290): the same bucket shape as the login cap with its own figure, because
    # one human applying does not need 60 sign-ups a minute. Read per request, so tightening it
    # during a spam run takes effect on the next submission. 0 turns it off.
    "signup_ip_limit_per_min": (int, 0, 100_000),
    # Agent-command knobs: these only shape the generated docker command, so editing them
    # live is safe (they take effect on the next command generated). public_url empty → None.
    "public_url": (str, None, None),
    "agent_image": (str, None, None),
    "agent_container_name": (str, None, None),
    # Direct-mode SSRF guard (§11): read per request, so toggling it live takes effect at once.
    "allow_private_engine_urls": (bool, None, None),
    # Account signup gate (§10.4): read per signup request, so toggling it live takes effect at once.
    "allow_public_signup": (bool, None, None),
    # Signup auto-approval (#39): create the account active immediately, skipping admin approval.
    "signup_auto_approve": (bool, None, None),
    # Branding (#45): the instance name shown before the project name. A plain string; blank
    # server_name = just "LLM Router". Read at render time, so edits show up on the next page
    # load. (The project repo link is the fixed REPO_URL constant, not a runtime setting.)
    "server_name": (str, None, None),
    # Vulnerability-disclosure contact (#281): the one value `/.well-known/security.txt` publishes.
    # Blank — the default — means the path answers 404, so a deployment states nothing it has not
    # decided to state. It is runtime-editable because the contact is the thing an operator changes
    # when the person who reads it changes, and a restart should not be the price of that.
    # `normalize_security_contact` owns the shape (`mailto:` or `https://`), and it is enforced here on
    # the write as well as at the boot, so the Settings page refuses a bad value as a refusal row.
    "security_contact": (str, None, None),
}


# --------------------------------------------------------------------------- security posture (#279)
# Three of these keys are not tuning: their value decides what the router accepts from a client or
# agrees to dial out to, so moving one is a security decision rather than a preference.
# `RUNTIME_SETTINGS` cannot say that — it types and bounds a value, and every value here is a legal
# bool — so the direction rule lives beside the registry instead of inside it.
#
# The hardened value is stated per key because these three do not share a safe direction:
# `cookie_secure` is safer on (cookies stop crossing plain HTTP) while `allow_private_engine_urls`
# and `trust_forwarded_for` are safer off (an engine outside the private tier, and a client address
# read from a header the caller controls, are both things a router should not do by default).
POSTURE_SETTINGS: dict[str, bool] = {
    "cookie_secure": True,
    # Off is the hardened value: with it on, the SSRF guard (#277) lets a direct-mode server point
    # at a private or loopback address, which is what this router exists for — but it also lets an
    # imported entry aim an engine at an internal host nothing else would have added.
    "allow_private_engine_urls": False,
    # Off is the hardened value: with it on, `X-Forwarded-For` is believed, and that address is what
    # the client IP allow list and the sign-in/sign-up caps are keyed on (§11, `net.py`).
    "trust_forwarded_for": False,
}

# One sentence for every refusal, so the import's log line, its counters and the docs cannot drift
# apart — the #243 pattern in `admin/server_authority.py`, where a scripted caller must learn its
# change did not land from the response rather than from a diff later.
POSTURE_RULE = (
    "This key is security posture, not tuning (#279): a config document is an artifact admins "
    "export from one box and import onto another, so permission to loosen posture must not travel "
    "inside the document that loosens it. Acknowledge it on the call instead — "
    "?acknowledge_posture=true on POST /admin/api/v1/config — which applies the change, reports the "
    "keys it moved with their old and new values, and logs and notifies the move. Or drop the key "
    "from the document and this router keeps its own value."
)


def posture_loosening(key: str, value: Any) -> tuple[bool, bool] | None:
    """The (current, proposed) pair when writing ``value`` would loosen this router's posture.

    None means "nothing to refuse": a key that is not posture, a value that already equals what this
    router has — which is what keeps re-importing the same document a no-op (§10.2's idempotence)
    rather than a refusal — and a move towards the hardened value, which is never refused because
    hardening a fleet with one document is the use this route exists for, and blocking it would push
    operators towards editing the file by hand instead.

    The value is coerced first, exactly as the write itself coerces it, so a document that says
    ``"false"`` and one that says ``false`` are judged the same way. A value that cannot be coerced
    returns None: the write's own bounds or type error says more about the caller's mistake than
    this rule would, and the importer already reports it as `config_setting_skipped`.
    """
    hardened = POSTURE_SETTINGS.get(key)
    if hardened is None:
        return None
    try:
        proposed = bool(_coerce(key, value))
    except (KeyError, ValueError, TypeError):
        return None
    current = bool(getattr(get_settings(), key, False))
    if proposed in (current, hardened):
        return None
    return (current, proposed)


def posture_refusal(key: str, current: bool, proposed: bool) -> str:
    """The refusal sentence for one laxing move: the key, both values, why, and how to force it."""
    hardened = POSTURE_SETTINGS[key]
    return (
        f"{key} is {current} here and the document proposes {proposed} (#279). "
        f"{POSTURE_RULE} The hardened value for {key} is {hardened}."
    )


def env_var_name(key: str) -> str:
    """The environment variable that seeds a runtime setting (``LLM_ROUTER_QUEUE_GLOBAL_DEPTH``).

    ``Settings`` reads every field through ``ENV_PREFIX``, so this is the exact name an operator
    writes in ``.env``; the Settings page shows it inside each tooltip (#205) to connect the UI
    control to the file and to the ``PUT /admin/api/v1/settings`` payload.
    """
    return f"{ENV_PREFIX}{key.upper()}"


# Display name for every runtime key (#205): what the Settings page renders instead of the raw
# snake_case key. Presentation only — routing and validation read RUNTIME_SETTINGS, this only
# names it. Both must cover exactly the same keys (tests/test_settings_page_labels.py pins that),
# so a new runtime knob can never reach the page as an unlabelled identifier.
SETTING_LABELS: dict[str, str] = {
    "log_level": "Log level",
    "queue_global_depth": "Global queue depth",
    "queue_per_server_factor": "Per-server queue factor",
    "queue_wait_timeout_s": "Queue wait timeout",
    "family_affinity_max_wait_s": "Family affinity wait",
    "cancel_queued_on_disconnect": "Cancel queued on disconnect",
    "client_disconnect_poll_s": "Disconnect poll interval",
    "pin_ttl_s": "Conversation pin TTL",
    "conv_telemetry_enabled": "Conversation telemetry",
    "conv_block_chars": "Fingerprint block size",
    "conv_ttl_s": "Conversation idle window",
    "conv_shadow_enabled": "Residency shadow mode",
    "conv_residency_floor_chars": "Residency floor",
    "conv_residency_window_s": "Residency window",
    "conv_residency_deficit_turns": "Residency deficit turns",
    "conv_residency_hold_cap_s": "Residency hold cap",
    "conv_prefill_ms_per_kchar": "Cold prefill cost",
    "keepalive_interval_s": "Tunnel keepalive interval",
    "rate_limit_per_key_per_min": "Rate limit per key",
    "rate_limit_per_ip_unauth_per_min": "Rate limit per address, unauthenticated",
    "rate_limit_per_ip_per_min": "Rate limit per address",
    "realtime_max_sessions_per_key": "Realtime sessions per key",
    "realtime_max_sessions_per_ip": "Realtime sessions per address",
    "realtime_max_queued_events": "Realtime queued events per session",
    "allow_anonymous_access": "Allow keyless inference requests",
    "anonymous_max_request_body_bytes": "Keyless request body cap",
    "health_check_interval_s": "Health check interval",
    "health_failure_threshold": "Health failure threshold",
    "slow_response_log_ms": "Slow response log threshold",
    "warm_guard_enabled": "Warm-handoff guard",
    "warm_state_cache_s": "Load-state cache age",
    "warm_valid_s": "Warm verdict validity",
    "warm_probe_timeout_s": "Warm-up probe timeout",
    "warm_probe_wait_s": "Probe gate wait",
    "warm_wait_timeout_s": "Loading-model wait timeout",
    "warm_cooldown_s": "Probe failure cooldown",
    "warm_busy_cooldown_s": "Mid-swap cooldown",
    "warm_instant_failure_ms": "Instant-failure window",
    "failover_backoff_s": "Failover backoff",
    "request_log_retention_days": "Request log retention",
    "retention_interval_s": "Retention job interval",
    "notify_enabled": "All notifications",
    "notify_disabled_providers": "Silenced providers",
    "notify_check_interval_s": "Notification check interval",
    "notify_rate_limit_per_min": "Notification rate limit",
    "notify_spike_enabled": "Traffic spikes",
    "notify_spike_window_s": "Spike window",
    "notify_spike_factor": "Spike factor",
    "notify_spike_min_rpm": "Spike minimum requests",
    "notify_spike_cooldown_s": "Spike cooldown",
    "notify_status_enabled": "Server status changes",
    "notify_signup_enabled": "New signups",
    "notify_login_storm_enabled": "Failed sign-in storms",
    "notify_server_edit_enabled": "Admin edits of others' servers",
    "notify_servers": "Notified servers",
    "notify_gotify_priority": "Gotify priority",
    "upstream_connect_timeout": "Upstream connect timeout",
    "upstream_read_timeout": "Upstream read timeout",
    "max_request_body_bytes": "Max request body",
    "score_w_tps": "Score weight — throughput",
    "score_w_lat": "Score weight — latency",
    "score_w_err": "Score weight — error rate",
    "score_w_load": "Score weight — current load",
    "score_w_node": "Score weight — node type",
    "node_fast_tps_threshold": "Fast-node throughput threshold",
    "response_state_ttl_s": "Response state TTL",
    "cookie_secure": "Secure cookies",
    "ip_allowlist": "Client IP allow list",
    "trust_forwarded_for": "Trust X-Forwarded-For",
    "login_fail_threshold": "Failed sign-ins before backoff",
    "login_fail_window_s": "Failed sign-in window",
    "login_backoff_max_s": "Sign-in delay cap",
    "login_ip_limit_per_min": "Sign-in attempts per address",
    "signup_ip_limit_per_min": "Sign-up attempts per address",
    "public_url": "Public URL",
    "agent_image": "Agent image",
    "agent_container_name": "Agent container name",
    "allow_private_engine_urls": "Allow private engine URLs",
    "allow_public_signup": "Allow public signup",
    "signup_auto_approve": "Auto-approve signups",
    "server_name": "Server name",
    "security_contact": "Security contact",
}


class SettingPolicyError(ValueError):
    """A well-formed value refused because of **another** setting's value (#208).

    Distinct from a `_coerce` failure, which is about one key's own type and bounds: this is a pair
    rule, so the message has to name both keys and say what to do, and every save path surfaces it
    as written instead of the generic "invalid value" line. It subclasses `ValueError` so a caller
    that only distinguishes "refused" from "accepted" (the config importer, for instance) still
    refuses it.
    """

    def __init__(self, key: str, message: str) -> None:
        super().__init__(message)
        self.key = key


class UnknownSettingError(KeyError):
    """A key outside `RUNTIME_SETTINGS` (#259).

    It carries the key, because the two admin surfaces word this refusal differently — the REST
    envelope says `Unknown setting: <key>` while the page says `Invalid value for <key>.` — and a
    caller that validated a whole document at once has no `key` variable left in scope. A `KeyError`
    subclass so every existing `except KeyError` on a settings write keeps catching it.
    """

    def __init__(self, key: str) -> None:
        super().__init__(f"Unknown or non-editable setting: {key}")
        self.key = key


class BadSettingValueError(ValueError):
    """One key's own value refused: wrong type, or outside that key's bounds (#259).

    Carries the key because the underlying error does not name it — `int("abc")` says what Python
    could not parse, not which setting the caller got wrong — and both surfaces have to name the
    setting (#195's envelope names the parameter the caller sent, never a value the router holds).
    """

    def __init__(self, key: str, message: str) -> None:
        super().__init__(message)
        self.key = key


# The two keys #208 binds together: keyless access is only allowed while a bucket bounds it.
ANON_KEY = "allow_anonymous_access"
ANON_GUARD_KEY = "rate_limit_per_ip_unauth_per_min"


def anonymous_access_allowed(settings: Any) -> bool:
    """Whether this process may admit a request with no credential (#208).

    One read for both the save-time refusal and the request path, because both must ask the same
    question: is the knob on **and** is keyless traffic bounded by source address. A deployment
    whose rows say "on" while the bucket is off gets False — the pair rule is enforced where the
    traffic is decided, not only where the checkbox is saved, so an override applied by an older
    release, a direct database edit, or a partial `POST /config` cannot leave keyless traffic
    running uncapped.
    """
    return bool(getattr(settings, ANON_KEY, False)) and int(
        getattr(settings, ANON_GUARD_KEY, 0)
    ) > 0


def _pair_rule(key: str, value: Any, *, view: Any = None) -> None:
    """Refuse a value that would leave anonymous access without its address cap (#208).

    The *other* key is read from ``view``, which defaults to the live settings object: that is what a
    single-key writer is about to change, so it is the state the pair has to survive.
    `apply_runtime_settings` (#259) passes its staging copy instead, so a document that moves both
    keys is judged on the result it produces rather than on the half of it already applied — which is
    also what makes a write of `{access on, cap 30}` legal whatever order the two keys arrive in.
    """
    settings = get_settings() if view is None else view
    if key == ANON_KEY and value and int(getattr(settings, ANON_GUARD_KEY, 0)) <= 0:
        raise SettingPolicyError(
            key,
            "Keyless access needs an address cap beside it. "
            f"{ANON_GUARD_KEY} is 0, which would leave keyless traffic unlimited per source "
            f"address. Set that limit above 0 first, then turn {ANON_KEY} on.",
        )
    if key == ANON_GUARD_KEY and int(value) <= 0 and getattr(settings, ANON_KEY, False):
        raise SettingPolicyError(
            key,
            f"{ANON_GUARD_KEY} cannot become 0 while {ANON_KEY} is on: keyless traffic would be "
            "unlimited per source address. Turn keyless access off first, or keep the cap above 0.",
        )


def _coerce(key: str, value: Any) -> Any:
    typ, lo, hi = RUNTIME_SETTINGS[key]
    if typ is bool:
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return bool(value)
    if typ is list:
        if key == "ip_allowlist":  # IP allow list: normalize/validate entries to CIDR strings (§11)
            return parse_allowlist(value)
        # Generic name list (#110 notify_disabled_providers): accepts a JSON list or a
        # comma/space-separated string from the Settings form; blank entries drop out.
        parts = re.split(r"[,\s]+", value) if isinstance(value, str) else list(value)
        return [str(p).strip() for p in parts if str(p).strip()]
    if typ is int:
        val: int | float = int(value)
    elif typ is float:
        val = float(value)
    else:  # str
        if key == "public_url":
            s = str(value).strip()
            return s or None  # blank means "derive the tunnel URL from the request"
        if key in ("agent_image", "agent_container_name"):
            s = str(value).strip()
            if not s:
                raise ValueError(f"{key} must not be empty")
            return s
        if key == "server_name":
            # Branding (#45): strip whitespace but allow blank — blank server_name falls back to
            # the project name.
            return str(value).strip()
        if key == "security_contact":
            # Refused here, at the write (#281), so the Settings page and `PUT /settings` report one
            # refusal row instead of publishing a `/.well-known/security.txt` nobody can act on. Blank
            # is accepted on purpose: it is the operator saying "publish nothing", and it has to be
            # writable over an environment value, or the only way to take the file down is a restart.
            return normalize_security_contact(str(value))
        return str(value)
    if lo is not None and val < lo:
        raise ValueError(f"{key} must be >= {lo}")
    if hi is not None and val > hi:
        raise ValueError(f"{key} must be <= {hi}")
    return val


def defaults() -> dict[str, Any]:
    """The env/default values a fresh Settings() would carry for each runtime key."""
    fresh = Settings()
    return {key: getattr(fresh, key) for key in RUNTIME_SETTINGS}


# Staging sentinel: this key ends up with **no** override, following the environment (#259).
# `None` cannot be the sentinel, because `public_url` is legitimately None when an operator blanks it.
_NO_OVERRIDE = object()


def _stage(values: dict[str, Any], *, clear_when_default: bool) -> dict[str, Any]:
    """Coerce a whole settings document onto a staging copy of the effective settings (#259).

    Returns what each key holds afterwards — a value, or `_NO_OVERRIDE` for a key left without an
    override. Nothing is written and the live object is untouched: an unknown key, a bad value and a
    pair-rule refusal all surface here, before any row or field moves.

    ``clear_when_default`` is the Settings page's rule, kept from its old per-key helper: a value
    equal to the env default *drops* the override so the field follows the environment again. The REST
    API does not do that — there `null` is the explicit signal to drop it (#121) — so a `null` stages
    as `_NO_OVERRIDE` and any other value stages as itself, even when it happens to equal the default.
    """
    staged = copy.copy(get_settings())
    env = Settings()
    out: dict[str, Any] = {}
    for key, value in values.items():
        if key not in RUNTIME_SETTINGS:
            raise UnknownSettingError(key)
        if value is None and not clear_when_default:
            resolved = getattr(env, key)
            out[key] = _NO_OVERRIDE
        else:
            try:
                coerced = _coerce(key, value)
            except (ValueError, TypeError) as exc:
                raise BadSettingValueError(key, str(exc)) from exc
            if clear_when_default and coerced == getattr(env, key):
                out[key] = _NO_OVERRIDE
            else:
                out[key] = coerced
            resolved = coerced
        setattr(staged, key, resolved)

    # Every key is staged, so the pair rule sees the merged result and one refusal refuses the whole
    # document. Passing the staged value names the direction of the rule — turning access on beside an
    # uncapped bucket reads differently from taking the cap away while access is on (#208).
    for key in out:
        _pair_rule(key, getattr(staged, key), view=staged)
    return out


async def _read_rows() -> dict[str, Any]:
    factory = get_session_factory()
    async with factory() as session:
        rows = (await session.exec(select(Setting))).all()
    out: dict[str, Any] = {}
    for row in rows:
        if row.key in RUNTIME_SETTINGS:
            try:
                out[row.key] = json.loads(row.value_json)
            except json.JSONDecodeError:
                continue
    return out


async def _reconcile_engine_guard(
    keys: Any, actor_name: str, reports: list[Any] | None
) -> None:
    """#277: when a write touched the private-engine URL switch, apply it to the stored rows.

    One hook for every write path, because the switch is only a revocation switch if *all* of them
    reach the fleet: the Settings page, ``PUT /settings``, a per-field Reset, a Reset of everything,
    a config import, and the boot that loads persisted overrides. A hook in the page instead would
    leave the REST and import paths able to turn the switch off while loopback engines keep routing,
    which is the exact defect #277 was filed for.

    Imported inside the function rather than at module scope: ``admin/engine_policy`` reads this
    module's settings helpers' *effect*, and a module-level import would make
    ``settings_runtime ⇄ admin.engine_policy`` a cycle the first import order could not resolve.

    ``reports`` is the caller's own accumulator. The page passes a list because it flashes what the
    guard moved; the REST route and the importer pass nothing, and the same facts reach them as
    structured log lines and notification events. Returning it through an argument rather than a
    module-level "last report" keeps the report attached to the write that produced it.
    """
    from .admin.engine_policy import PRIVATE_ENGINE_URLS_KEY, reconcile_engine_urls

    if PRIVATE_ENGINE_URLS_KEY not in keys:
        return
    report = await reconcile_engine_urls(actor_name=actor_name)
    if reports is not None:
        reports.append(report)


async def load_runtime_settings() -> dict[str, Any]:
    """Apply every persisted override to the cached Settings instance; returns them."""
    log = get_logger("settings")
    overrides = await _read_rows()
    settings = get_settings()
    applied: dict[str, Any] = {}
    for key, value in overrides.items():
        try:
            value = _coerce(key, value)
        except (ValueError, TypeError):
            log.warning("runtime_setting_invalid", key=key)
            continue
        setattr(settings, key, value)
        applied[key] = value
    if overrides.get(ANON_KEY) and not anonymous_access_allowed(settings):
        # The pair rule applied to a persisted pair (#208): a database written by an older release,
        # a direct edit, or a partial config import can hold "on" beside an uncapped bucket. The
        # row is left alone — the operator's intent is not silently rewritten — but this process
        # will not serve keyless traffic until the cap is back, and it says so on every boot.
        setattr(settings, ANON_KEY, False)
        applied[ANON_KEY] = False
        log.warning(
            "anonymous_access_left_off",
            reason=f"{ANON_GUARD_KEY} is 0, so keyless traffic would be unlimited per address",
        )
    if applied:
        log.info("runtime_settings_loaded", count=len(applied))
    # #277: the switch can arrive from the environment rather than from a write, and rows stored
    # while it said `true` are still dialable. Startup is the other place it has to be enforced —
    # restarting with the guard off must not leave a fleet of loopback engines routing, or the
    # deployment.md promise is true only until the next restart. All keys are passed so this runs
    # whatever the overrides contain; the hook reads the switch's value, not the document.
    await _reconcile_engine_guard(list(RUNTIME_SETTINGS), "the router at startup", None)
    return applied


async def get_runtime_overrides() -> dict[str, Any]:
    return await _read_rows()


async def set_runtime_setting(
    key: str, value: Any, *, actor_name: str = "the router", guard_reports: list[Any] | None = None
) -> Any:
    """Validate, persist, and apply one override. Raises KeyError/ValueError on bad input.

    A `SettingPolicyError` — the #208 pair rule — is a `ValueError`, so every caller that already
    refuses bad input refuses this too; the web page and the REST API surface its message. Whole
    documents go through `apply_runtime_settings` instead (#259); this stays for the surfaces that
    genuinely act on one key — the config importer, which skips a refused key and keeps going.

    Writing ``allow_private_engine_urls`` through here also reconciles the stored rows (#277): the
    importer is a path that can turn the switch off, so it gets the same cascade as the page.
    """
    if key not in RUNTIME_SETTINGS:
        raise UnknownSettingError(key)
    value = _coerce(key, value)
    _pair_rule(key, value)
    factory = get_session_factory()
    async with factory() as session:
        row = await session.get(Setting, key)
        if row is None:
            row = Setting(key=key, value_json=json.dumps(value))
        else:
            row.value_json = json.dumps(value)
        session.add(row)
        await session.commit()
    setattr(get_settings(), key, value)
    await _reconcile_engine_guard([key], actor_name, guard_reports)
    return value


async def clear_runtime_setting(
    key: str, *, actor_name: str = "the router", guard_reports: list[Any] | None = None
) -> None:
    """Delete one override and restore that field on the cached instance to its env default.

    The default is checked against the pair rule too (#208): an environment that sets the
    keyless-address cap to 0 would otherwise un-pair the two keys by *removing* an override.
    Removing the private-engine URL override restores the environment's value, which may be the
    stricter one, so this path reconciles too (#277) — a Reset that puts the guard back has to
    close the URLs the override was holding open.
    """
    if key not in RUNTIME_SETTINGS:
        raise UnknownSettingError(key)
    restored = getattr(Settings(), key)
    _pair_rule(key, restored)
    factory = get_session_factory()
    async with factory() as session:
        row = await session.get(Setting, key)
        if row is not None:
            await session.delete(row)
            await session.commit()
    setattr(get_settings(), key, getattr(Settings(), key))
    await _reconcile_engine_guard([key], actor_name, guard_reports)


async def apply_runtime_settings(
    values: dict[str, Any],
    *,
    clear_when_default: bool = False,
    actor_name: str = "the router",
    guard_reports: list[Any] | None = None,
) -> dict[str, str]:
    """Validate a whole settings document, then write it and apply it. Returns key → set/cleared.

    Atomicity is the point (#259). The REST route and the Settings page used to walk the document key
    by key and apply each key as they validated it, so a payload refused on a *later* key left the
    earlier ones persisted and live while answering that the write failed: an operator who mistyped one
    key name ended up with keyless inference switched on, and a caller told "keyless access needs an
    address cap beside it" ended up with the cap deleted. Both are security knobs, and every page,
    script and operator already reads a non-2xx settings write as "nothing changed".

    Here every key is coerced and every pair rule is run against one merged view first, all rows are
    written in a single transaction, and the live settings object is updated only after that commit —
    so a refusal, including a database error part-way through, moves nothing.

    ``clear_when_default`` is the Settings page's rule (see `_stage`); the REST API keeps `null` as the
    only way to drop an override (#121).

    ``actor_name`` is who this write is credited to in #277's guard log lines and notifications —
    the person reading those needs a name, not a bare "the router". ``guard_reports`` collects the
    report for the page's flash; see `_reconcile_engine_guard`.
    """
    staged = _stage(values, clear_when_default=clear_when_default)
    if staged:
        factory = get_session_factory()
        async with factory() as session:
            for key, value in staged.items():
                row = await session.get(Setting, key)
                if value is _NO_OVERRIDE:
                    if row is not None:
                        await session.delete(row)
                    continue
                if row is None:
                    row = Setting(key=key, value_json=json.dumps(value))
                else:
                    row.value_json = json.dumps(value)
                session.add(row)
            await session.commit()

        settings = get_settings()
        env = Settings()
        for key, value in staged.items():
            setattr(settings, key, getattr(env, key) if value is _NO_OVERRIDE else value)

    # After the live values, never before: the guard's whole answer is "what does the switch say
    # now", and reconciling against the pre-write value would stop or release the wrong rows while
    # reporting the write as the cause.
    await _reconcile_engine_guard(staged.keys(), actor_name, guard_reports)

    return {key: ("cleared" if value is _NO_OVERRIDE else "set") for key, value in staged.items()}


async def reset_runtime_settings(
    *, actor_name: str = "the router", guard_reports: list[Any] | None = None
) -> None:
    """Delete all overrides and restore the cached instance to env/default values.

    #277's guard runs afterwards: resetting everything resets the private-engine URL switch with
    it, and if the environment says private engines are not allowed the stored rows have to leave
    rotation as surely as if the operator had typed `false` into the form.
    """
    factory = get_session_factory()
    async with factory() as session:
        for row in (await session.exec(select(Setting))).all():
            await session.delete(row)
        await session.commit()
    fresh = Settings()
    settings = get_settings()
    for key in RUNTIME_SETTINGS:
        setattr(settings, key, getattr(fresh, key))
    await _reconcile_engine_guard(RUNTIME_SETTINGS.keys(), actor_name, guard_reports)
