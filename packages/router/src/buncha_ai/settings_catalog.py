"""One catalogue of settings wording (#303): every sentence about a settings key, authored once.

The Settings page and the settings reference (`docs/settings.md`) read the same facts, and before
this module only one of them had a home for the prose: the labels sat in `settings_runtime` and the
tooltip text, card membership and Advanced tier sat in `admin/web.py`, while the 24 boot-only
settings had no wording anywhere because they are not on the page. A reference rendered off either
surface would have had to copy sentences, and once a second language arrives that is two copies of
each sentence to keep in step — `AGENTS.md` makes a translation secondary and additive, which is
only checkable when there is one English string per key.

So the prose lives here and nothing else owns it:

* ``SETTING_LABELS`` — the display name of every runtime key (#205), moved out of
  ``settings_runtime`` because naming a knob is presentation, not part of the registry that types
  and bounds it.
* one help dictionary per card (``ROUTING_HELP``, ``NOTIFICATION_HELP``, ``DEPLOYMENT_HELP``,
  ``POSTURE_HELP``, ``ACCOUNT_HELP``, ``BRANDING_HELP``, ``DISCLOSURE_HELP``) merged into
  ``SETTING_MEANINGS`` — one meaning per settings key, which is what both readers look up.
* ``ROUTING_GROUPS`` and the ``NOTIFY_*`` structures — which card a key renders on, with that card's
  heading and blurb. The blurb is prose too, so it is authored here rather than in a template.
* ``ADVANCED_KEYS`` — the #251 tier, presentation only: a demoted key keeps its label, its meaning,
  its bounds and its runtime write path.

Nothing here decides anything. ``settings_runtime.RUNTIME_SETTINGS`` types and bounds a value,
``POSTURE_SETTINGS`` states the hardened direction of the three posture keys, and this module says
what a key is in words. Everything structural a reference needs — the ``BUNCHA_AI_<FIELD>``
spelling, the default, whether a key is runtime-editable or boot-only — is derived from
``config.Settings`` and ``RUNTIME_SETTINGS`` instead of restated here, so a generated reference
cannot mistype a default or invent a key that does not exist.
"""
from __future__ import annotations

import json
from collections.abc import Collection
from typing import get_origin

from pydantic.fields import PydanticUndefined

from .config import Settings
from .settings_runtime import RUNTIME_SETTINGS, env_var_name

# Display name for every runtime key (#205): what the Settings page renders instead of the raw
# snake_case key. Presentation only — routing and validation read RUNTIME_SETTINGS, this only
# names it. Both must cover exactly the same keys (tests/test_settings_page_labels.py pins that),
# so a new runtime knob can never reach the page as an unlabelled identifier.
SETTING_LABELS: dict[str, str] = {
    "log_level": "Log level",
    "queue_global_depth": "Global queue depth",
    "queue_per_key_depth": "Per-key queue depth",
    "queue_wait_timeout_s": "Queue wait timeout",
    # #616: the sibling of the key above. That one bounds the queue half of a request's life; this bounds
    # the whole of it — the queue wait and every engine attempt together.
    "request_timeout_s": "Total request timeout",
    "queue_displacement_enabled": "Queue rank displacement",
    "family_affinity_max_wait_s": "Family affinity wait",
    "cancel_queued_on_disconnect": "Cancel queued on disconnect",
    "cancel_inflight_on_disconnect": "Cancel dispatched on disconnect",
    "client_disconnect_poll_s": "Disconnect poll interval",
    # #315: the shared-backlog shadow sits on this card because its subject is the queue itself — it
    # measures what one fleet-wide queue would have dispatched, and moves nothing.
    "backlog_shadow_enabled": "Shared-backlog shadow",
    # #475: named beside the queueing shadows above because it measures an admission decision the same
    # way — record what the order gave up, change nothing.
    "warm_wait_shadow_enabled": "Start-vs-wait shadow",
    "pin_ttl_s": "Conversation pin TTL",
    # #1124: renamed from "Conversation telemetry" — what the control does is identify which
    # conversation a request continues, and the conversation-aware rules key on that identity.
    "conv_telemetry_enabled": "Conversation Continuation Identification",
    "conv_block_chars": "Fingerprint block size",
    "conv_ttl_s": "Conversation idle window",
    # #355: the chain-reconstructability shadow, named beside the residency shadow above because it
    # weighs a chained turn's *body* rather than a conversation's engine time, and because its answer
    # is what #355's ruling can or cannot be acted on.
    "chain_shadow_enabled": "Chain reconstructability shadow",
    "chain_rehome_enabled": "Re-home a chain whose machine is gone",
    "conv_shadow_enabled": "Residency shadow mode",
    # #352: the pin-displacement shadow, named apart from the residency card above because it weighs
    # a client's slot rather than a conversation's engine time.
    "pin_flip_shadow_enabled": "Pin displacement shadow",
    "pin_flip_cooldown_s": "Pin-flip window",
    "conv_residency_floor_chars": "Residency floor",
    "conv_residency_window_s": "Residency window",
    "conv_residency_min_replies": "Residency minimum replies",  # #668: renamed from "slice floor"
    "conv_residency_deficit_turns": "Residency deficit turns",
    "conv_residency_hold_cap_s": "Residency hold cap",
    # #632 (#570's ruled owner clause): named apart from the ceiling above because it is a different rule
    # about a different population — the ceiling bounds every hold, this one bounds only what a borrower's
    # warm claim may cost the machine's own owner. A reader comparing the two has to be able to see that.
    "conv_residency_borrower_cap_s": "Residency borrower cap",
    "conv_residency_grace_s": "Residency grace",
    # #714 (#570's second ruled clause): named beside the grace it extends, and with `owner` in the name
    # for the same reason `Residency borrower cap` names the borrower — the two are the same principle
    # pointed at opposite costs, and a reader comparing them has to be able to see whose claim each one
    # is about.
    "conv_residency_owner_grace_s": "Residency owner grace",
    # #439: the acting half. Named apart from the shadow switches above because it is the one that
    # can make a caller wait, and the reader has to be able to tell those two things apart.
    "conv_residency_enabled": "Residency enforcement",
    "conv_residency_enforce_ratio": "Residency enforce ratio",
    "conv_residency_credit_turns": "Residency credit turns",
    "conv_prefill_ms_per_kchar": "Cold prefill cost",
    # #344: #165's Phase 3, priced with the rate above and sharing the residency card because the
    # two shadows weigh the same cache from opposite ends — one protects a conversation's hold,
    # this one asks whether that hold is worth pushing out for the queue that is waiting.
    "model_evict_shadow_enabled": "Resident-model eviction shadow",
    "lease_shadow_enabled": "Rotation-lease shadow",
    # #381: the same trade the shadow above records, promoted to decide one candidate's admission —
    # labelled beside it so an operator sees the measurement and the lever that may use it together.
    "warm_wait_enforce_enabled": "Swap defer price test",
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
    # #1124: renamed from "Warm-handoff guard" — the card's job is keeping the router from making
    # the engine swap so often that the swap costs more than the work it serves.
    "warm_guard_enabled": "Model Thrash Prevention",
    "warm_state_cache_s": "Load-state cache age",
    "warm_valid_s": "Warm verdict validity",
    "warm_probe_timeout_s": "Warm-up probe timeout",
    "warm_probe_wait_s": "Probe gate wait",
    "warm_wait_timeout_s": "Loading-model wait timeout",
    "warm_cooldown_s": "Probe failure cooldown",
    "warm_busy_cooldown_s": "Mid-swap cooldown",
    "warm_instant_failure_ms": "Instant-failure window",
    # #333: the model-thrash axis, kept beside the warm-guard timings it complements.
    "model_swap_cooldown_s": "Model-swap cooldown",
    "model_swap_cooldown_window_s": "Swap-rate window",
    "model_swap_cooldown_max_swaps": "Swap-rate cap",
    "model_lease_s": "Model lease",
    "model_lease_idle_release_s": "Model lease idle release",
    # #478 renamed `model_swap_quiet_period_s` (the quiet period) into the pair above. It is no longer a
    # setting the page offers; a stored row on the old name is read at startup, folded into the release,
    # and logged as `setting_name_retired`. This line exists so a reader who finds the name in an old
    # config, an old ticket or `docs/settings.md` learns what happened to it.
    # #334: the pre-warm's own three knobs plus its switch, on the warm card because the load it asks
    # for is the same probe the guard runs.
    "prewarm_enabled": "Idle-time pre-warm",
    "prewarm_interval_s": "Pre-warm cadence",
    "prewarm_window_s": "Pre-warm demand window",
    "prewarm_max_warm_ms": "Pre-warm load cap",
    # #413: the benchmark's fixed job, and the bound on how often a machine may be asked for one.
    "benchmark_prompt_chars": "Benchmark prompt size",
    "benchmark_output_tokens": "Benchmark output size",
    "benchmark_max_runs_per_day": "Benchmark runs per machine per day",
    "failover_backoff_s": "Failover backoff",
    "request_log_retention_days": "Request log retention",
    "pending_signup_expiry_days": "Pending signup expiry",
    # #293: the vault's window. Named apart from the request-log row because it is a different promise
    # — how long an erased account stays identifiable, not how long traffic history is kept.
    "deleted_account_pii_retention_days": "Deleted-account identity retention",
    "retention_interval_s": "Retention job interval",
    "db_vacuum_interval_s": "Database compact interval",
    "notify_enabled": "Enable Notifications",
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
    "notify_gotify_url": "Gotify server URL",
    "notify_gotify_token": "Gotify app token",
    "notify_gotify_priority": "Gotify priority",
    "upstream_connect_timeout": "Upstream connect timeout",
    "upstream_read_timeout": "Upstream read timeout",
    "tunnel_head_timeout_s": "Tunnel head timeout",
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
    "trusted_proxy_cidrs": "Trusted proxies",
    "login_fail_threshold": "Failed sign-ins before backoff",
    "login_fail_window_s": "Failed sign-in window",
    "login_backoff_max_s": "Sign-in delay cap",
    "login_ip_limit_per_min": "Sign-in attempts per address",
    "signup_ip_limit_per_min": "Sign-up attempts per address",
    "signup_global_limit_per_min": "Sign-up attempts for the router",
    "signup_backoff_max_s": "Sign-up delay cap",
    "key_identify_limit_per_min": "Key lookups per account",
    "password_verify_limit_per_min": "Password confirmations per account",
    "public_url": "Public URL",
    "tunnel_image": "Tunnel image",
    "tunnel_container_name": "Tunnel container name",
    "tunnel_memory_limit": "Tunnel memory limit",
    "tunnel_cpus": "Tunnel CPUs",
    "allow_private_engine_urls": "Allow private engine URLs",
    "allow_public_signup": "Allow public signup",
    "signup_auto_approve": "Auto-approve signups",
    "server_name": "Server name",
    "ui_locale": "Interface language",
    "security_contact": "Security contact",
}

# Settings surfaced as a dedicated "Tunnel command & deployment" card, with help text.
# `allow_private_engine_urls` used to sit here: it is an admission question about what this router
# may dial, so #279 moved it to the Security posture card beside the other two posture keys.
DEPLOYMENT_HELP: dict[str, str] = {
    "tunnel_container_name": "Base container name in the generated tunnel command. The server's name and its unique id are appended to it, so two servers sharing a friendly name still get different names, and characters docker would not accept in a container name are replaced with dashes. A value Docker would not accept at all is refused when you save it: an alphanumeric first character, then letters, digits, `_`, `.` or `-`.",
    "tunnel_image": "Docker image the tunnel agent runs (docker run … <image>). Validated as an image reference when you save it, because that command is handed to you to paste: spaces and shell metacharacters are refused rather than stored.",
    "tunnel_memory_limit": "Docker memory cap stamped into every generated tunnel command as `-m <value>`. A size such as `512m` or `1g`; the container runs read-only with dropped capabilities, so the cap bounds a runaway agent without touching the engine itself.",
    "tunnel_cpus": "Docker CPU cap stamped into every generated tunnel command as `--cpus <value>`. A positive number such as `1` or `1.5`, matching Docker's own spelling.",
    "public_url": "This router's public address, used for two generated things: the wss://…/tunnel URL a tunnel agent dials back to, and the base URL the copy-paste client snippets tell a client to call. It has to name a scheme and a host, like https://router.example with an optional port and path, because both of those things are built from it; a password inside the address is refused, and so is anything a shell would act on — spaces, quotes, backticks, dollar signs, semicolons, pipes, ampersands or parentheses — because the Claude Code card prints this value unquoted as a command argument and the person who pastes it is whoever owns a key. Leave blank to use the address you browsed the page as; a local address is used when there is no request to read it from.",
}

# Security posture (#279): three keys whose value decides what this router accepts from a client or
# agrees to dial out to, rather than how hard it works. They get their own card because the answer to
# "may I move this?" differs here — changing one on this page is your decision about this box, while
# importing someone else's config document is not permission, so that path refuses a loosening
# unless the call acknowledges it. The card's own paragraph carries the rule once, so each tooltip
# below stays about what its knob does.
POSTURE_HELP: dict[str, str] = {
    # The wording is #277's — the revocation half is this key's own story, not a caveat to repeat on
    # the other two posture tooltips, whose card prose already carries the posture rule. #289's half is
    # the third sentence: this switch cannot restore a row whose *address* moved, and an operator who
    # turns it on looking for such a row needs to be told to go to that server instead.
    "allow_private_engine_urls": "Allow a direct-mode server's engine URL to point at a private or loopback address. On by default, because this router exists to dial your own engines. Turning it off is a revocation as well as a rule about what may be saved: URLs already stored that aim at a private or loopback address leave routing at once, each one logged and notified, and none of them can be switched back on by hand while this is off. Turning it back on puts exactly those servers back and nothing else — a server you or its owner had switched off stays off, because putting a machine back is its owner's decision. Addresses that are never a legitimate engine target, such as a cloud instance's metadata address, are refused either way. The address a stored host resolves to is asked again on every health cycle: a server whose host moves to a forbidden address leaves routing under its own marker, and turning this switch back on does not bring it back — re-point its engine URL, then its owner enables it.",
    "cookie_secure": "Mark session/CSRF cookies as Secure. Turn on when the router is served over HTTPS so cookies are never sent over plain HTTP.",
    "trusted_proxy_cidrs": "Addresses this router believes when they hand it an X-Forwarded-For header. One address or CIDR range per line, the same shape as the client IP allow list. A connection from anywhere else has that header ignored and its address is the TCP peer it arrived from, which a client cannot forge; a connection from one of these is read down the forwarded chain from the right — every `X-Forwarded-For` header of that request, in the order they arrived, is one chain — so the entry a client typed is never the answer. Empty is the default and trusts nothing, so behind a proxy you list the address its connections arrive from, which depends on how the router is published, not on where the proxy runs: 127.0.0.1 for a proxy on the host network, the Docker bridge gateway for one reaching a published port (`docker network inspect bridge --format '{{(index .IPAM.Config 0).Gateway}}'` prints it, because Docker's userland proxy rewrites the source of host-local connections to it), and a container address or network range for one inside a Docker network. This single address is what the client IP allow list, the sign-in and sign-up caps, the unauthenticated limiter and the request log are keyed on.",
}

# Account signup gate, surfaced as its own card so it is easy to find.
ACCOUNT_HELP: dict[str, str] = {
    "allow_public_signup": "Allow visitors to submit a signup request with no invite code (it still needs admin approval on the Users page). Turn off to require a valid invite code, which pre-approves the account (created immediately).",
    "signup_auto_approve": "When public signup is open, create the account immediately instead of holding it for admin approval. Off by default, so a new account waits for an admin to approve it on the Users page. Invite codes always pre-approve regardless of this setting.",
}

# Branding (#45), surfaced as its own card: the instance name shown before the project name on
# the header and the public landing page. The project repository link is the fixed REPO_URL
# constant (#73), so it is intentionally not editable here.
BRANDING_HELP: dict[str, str] = {
    "server_name": "Your instance name. Shown before the project name in the header and on the public landing page, so you can brand the server as your own. Leave blank to show just “buncha.ai”.",
    # #353: the app's default language, beside the instance name because both are how this deployment
    # presents itself. The order is stated here rather than only in the code because the default is
    # the last thing consulted, and an operator who changes it and sees no change needs to learn that
    # four things outrank it — a `?lang=` on the URL, an account's own choice on the Profile page, the
    # language a browser was switched to from the top bar (#353's follow-up, comment 10979), and what
    # that browser's `Accept-Language` advertises.
    # copy keep 3ae5e #558
    "ui_locale": "Which language this router's pages speak for anyone who has not chosen one. Anything chosen outranks this default, in one order: `?lang=` on the URL, then the account's own choice on the Profile page, then the language this browser was switched to from the top bar, then what the browser's `Accept-Language` advertises — a language the router has no catalog for is skipped, so detection can only ever name one this build ships. Anything unknown renders English rather than failing the request. Only the languages this build ships a message catalog for are accepted — `en`, `pir` (the pseudo-locale kept to prove the extract → catalog → coverage pipeline end to end), and `zh-Hans` (简体中文, the first real language). A tag naming a script there is no catalog for, such as `zh-Hant`, renders English. A message that language has not translated renders in English instead of blank, so a partly translated language is a working page plus a coverage number. Number and date formats are not localized.",
}

# Vulnerability disclosure (#281), its own card for the same reason branding has one: the field is a
# statement the instance makes in public, and the decision inside it — publish an address, or publish a
# URL to a form anybody can reach — is not a formatting choice. The card's prose carries that tradeoff
# once, so the tooltip below carries only what the save itself enforces. Where the card renders is the
# template's business: #371 moved it below the operational cards, and #1124 removed the page-level
# Advanced card it used to sit above.
DISCLOSURE_HELP: dict[str, str] = {
    "security_contact": "The contact line `/.well-known/security.txt` publishes, in the form RFC 8252 allows: `mailto:you@example.com`, or an `https://` URL for a disclosure form or page. Anything else is refused when you save it, and blank takes the file down to a 404. Runtime-editable because the person who reads a disclosure mailbox changes more often than the deployment does.",
}

# Routing & system settings (#76): a short description for each knob the routing cards own
# (`ROUTING_GROUPS` below). Surfaced in the settings table as a tooltip behind a small "?" badge,
# and printed as the meaning line in `docs/settings.md` (#303) — the same string, not a paraphrase.
ROUTING_HELP: dict[str, str] = {
    "log_level": "How much the router process logs (DEBUG, INFO, WARNING, ERROR or CRITICAL, in any case). Saving it changes the running process straight away; a restart is not needed. DEBUG prints the internal detail on top of the usual lines; WARNING and above drop the router's own events, and ERROR also stops the per-request access line. A word that is not one of the five is refused rather than read as the default.",
    # The slow-response guard (#221) sits beside the verbosity knob: both are about what the router
    # says out loud about itself, and neither is about inference.
    "slow_response_log_ms": "Log a warning when a response's first byte takes at least this many milliseconds. Covers the admin pages, the admin REST API, static files and the health endpoints — deliberately not inference, where the request log already records every duration and a slow first byte is the engine working. 0 turns the guard off.",
    "queue_global_depth": "Maximum requests the router holds in its queue across all servers at once, whichever server each one is waiting on. Past that many, a new request is refused instead of queued. How much of that line one client key may take is the per-key depth below.",
    # copy keep 9a63e #535
    "queue_per_key_depth": "How many requests one client key may have waiting at once, counted across the whole queue rather than per server. Past that many, a further request from that key is refused with the same queue-full error the fleet depth above answers — **without a `Retry-After`**, because that caller is not behind a drain: waiting does not free a share of the line it is not entitled to, and the remedy is this key's exception below rather than a wait. The fleet-bound refusal keeps its hint. Which of the two bounds refused is written on the refusal row as `queue_bound`, so a fleet refusing on one key is not read as a fleet out of slots. The key's requests already waiting are untouched. This bounds how much of the shared line one caller can occupy, not how often it may ask — a key inside the bound is never refused for being fast, and it is not a rate limit (general rate limiting stays a separate question). It exists because the wait ceiling is long by design: a client can make the router hold open connections on its behalf for minutes, and one hammering key can fill the line for everybody else. 0 turns the bound off for every key. A single key that legitimately needs more gets its own exception (`waiting_bound` on the key: null inherits this number, 0 means that key is never bounded), which is what keeps the bound from being worked around by switching the feature off.",
    # copy keep 3ffc8 #535
    "queue_wait_timeout_s": "How long a request may wait in a queue before the router gives up and answers a queue-timeout error. A long ceiling is deliberate: self-hosted models can take minutes to answer, so the router expects the caller to set its own patience and hang up first, and this is only the backstop that ends a wait which will never end — 600 s, raised from 60 s under the maintainer's ruling that the client decides its own timeout. The queue's depth is what limits how many connections the router holds, not this. One queue serves the whole fleet, so this is one clock per request rather than one per machine: the wait ends the moment any machine allowed to serve the request frees a slot it may take, and its expiry is a fleet verdict — the request is not tried again on another machine, because in one line it already waited behind every machine it could have run on.",
    # #616: what the key above cannot say on its own. That ceiling bounds the queue half of a request's
    # life, and the attempt half was never bounded against it, which is how one request could be held for
    # the sum of the two without anything in the build calling that excessive.
    "request_timeout_s": "How long one request may spend in the router **in total** — the time it waits in a queue plus every engine attempt it is given — before the router ends the wait and answers `504 request_timeout`. It exists because the two halves used to be unbounded relative to each other: this queue limit is 600 s and the wait for a tunneled engine to begin its answer is 300 s **per attempt**, so a request that waits, times out once, pauses, and times out again is held for about twenty minutes with nothing bounding the sum. This is that bound, and it is the same ruling the queue limit already follows — **the client owns its own timeout**, and the router's number is the deliberately long backstop for a wait that will never end, not a patience a caller is expected to reach. A realtime turn is bounded the same way, once per turn rather than once per connection, so a conversation may go on for days while every turn inside it is held to this. Failing over is not shortened by it: while any of this ceiling remains the request still tries every machine it may use, because the next one may hold the model warm and answer in seconds. What the ceiling ends is **waiting**, never an answer that has begun: a request whose engine starts generating just inside the ceiling finishes. The refusal carries no `Retry-After`, because a retry joins the line again at the back and pays it fresh. Set this above what your clients actually wait for and leave their own timeouts below it; set it below a client's patience and that client sees this refusal instead of holding a connection open.",
    "queue_displacement_enabled": "Queue rank displacement: what happens when the queue is full and a more urgent request arrives. On, that request takes the place of the least urgent request standing in that server's line — ranked by the same priority ladder that decides who is served next, so owning a server lifts a request one rung and no further, and nobody can take a place from a request they do not genuinely outrank — and the one displaced goes back to the **end** of the queue and keeps waiting. It is never refused for somebody else's priority, and its wait limit is not restarted, so a request that keeps being pushed still ends in the same queue-timeout it would have ended in anyway. Nothing already running is ever interrupted: this happens in the queue alone. The global depth then bounds how many requests may join a full queue without outranking one, so the number waiting can sit above it while the pushed ones wait it out — the per-key depth and the wait limit are what keep that population finite, and both apply to a pushed request exactly as to any other. Off, a full queue refuses whoever arrives next whatever their priority, which is how it behaved before this rule; the counts that record every displacement stop being written too, which reads as no displacement having happened rather than as displacement not being allowed.",
    "family_affinity_max_wait_s": "On a single-model server, how long a waiting request of another model family (chat versus embedding) may be passed over while the router keeps serving the family it last served. An engine that reloads on every family switch pays one reload per alternation, so draining one family at a time avoids reloads; the bound is what stops one family monopolising the engine. 0 disables the preference.",
    "cancel_queued_on_disconnect": "Drop a request from a server's queue as soon as its client disconnects, so the queue slot and any warm-up effort go to clients still waiting. Such a request is logged as 499 client_cancelled and no engine is ever asked to answer it. The dispatched phase has its own switch, `cancel_inflight_on_disconnect`; turning this off restores the behaviour from before this rule existed: a queued request keeps its slot after its client leaves.",
    "cancel_inflight_on_disconnect": "Stop a request whose **engine call is already running** as soon as its client disconnects: the router closes the connection to the engine, gives the slot back at once and logs the request as 499 client_cancelled without counting it against the server or trying another machine. The watch covers that dispatched call, not every second a request holds a slot: on a single-model server the warm-handoff gate can wait out `warm_probe_timeout_s` before the engine is ever asked, and that wait is not cancelled here — whether it should be is still an open question. What this switch does fix is what such a wait leaves recorded: a caller that hangs up inside the gate is logged as 499 client_cancelled carrying that attempt's `warm_gate_ms`, rather than a 502 charged to an engine that was only warming. Closing is the whole obligation — a tunnel server's agent receives the cancel with that close and the engine decides what to do about its own generation. This is what stops a caller who timed out from holding a slot until the engine's own read timeout runs out; measurement on this fleet found a machine spending most of its engine time on requests nobody was waiting for. A streaming response needs no switch here, because the web server already ends that task when its client goes. Turn off to let a dispatched request run to the end exactly as it did before this switch existed — it changes what the watch acts on, not how a departed caller's row is classified.",
    "client_disconnect_poll_s": "How often, in seconds, a request checks whether its client is still connected — while it is queued and while its engine is still answering. It polls because ASGI delivers the disconnect message only to the code reading that connection, and nobody is reading it while the request waits. A change here applies to requests already waiting.",
    "backlog_shadow_enabled": "Shared-backlog shadow: on, at every freed slot the router also works out what one fleet-wide queue would have handed this machine — the best-ranked waiting request that is allowed on this machine and whose model this machine may take now — and records in the request log how that differs from the request this machine's own queue chose. The verdict names the rule whose removal made the difference: the owner's priority on its own server, a busy engine's same-model batch, the same-family preference at a drain, the fact that each machine only ever looks at its own queue, or a slot that went unused while a request waiting elsewhere was entitled to it. Nothing is dispatched differently either way: no request moves, waits longer, or changes machine. This is how the proposed fleet-wide queue is measured before it is adopted, because it changes two written rules — a request whose wait ran out is not retried elsewhere, and an owner's requests take their own server's drain first — and the evidence that no request's wait gets worse can only come from a fleet that is really running. Off asks nothing and those five request-log columns stay empty, which reads \"not evaluated\" rather than \"no difference found\".",
    # #475: written to sit right after the shared-backlog shadow above, because a reader who understood
    # that one has the right frame for this: a decision the router already makes, measured without being
    # changed. The wording has to keep both estimates sounding like estimates — the wait is a drain
    # projection, the rebuild is one global rate — and say which way each is wrong, because a reader who
    # trusts either number as a price will move traffic on it. No ticket references (#488): the reader of
    # this line is an operator looking at a Settings page, not the person who opened the ticket.
    "warm_wait_shadow_enabled": "Start-vs-wait shadow: on, whenever the router sends a request to a machine that can start it immediately rather than to one that already has the model loaded but is finishing someone else's turn, it records both sides of that choice in the request log — how long the loaded machine was projected to free up, and what rebuilding this client's prompt on the machine actually chosen was expected to cost. The verdict names which side was cheaper, or says that one side could not be priced at all. Nothing is reordered, delayed or dispatched differently either way: the router still prefers the machine that can start now. The question this measures is whether waiting one turn on a machine that already holds your conversation is sometimes cheaper than rebuilding your prompt somewhere else, and it has never been answered, which is why both figures are kept as estimates rather than as a price — the wait projection counts what is queued ahead and not the turn already running, and the rebuild uses one rate for the whole fleet where engines differ. Every recorded wait also says whether anything was measured to produce it or whether it is the one-second floor the router answers with when a machine has nobody queued ahead of it. Off asks nothing and those five request-log columns stay empty, which reads \"not evaluated\" rather than \"the order was right\".",
    "pin_ttl_s": "How long one conversation's requests for one model id keep going back to the server that served them, so that server's cache stays warm. Each request restarts the countdown; a pin survives a restart and is dropped at once if the server goes offline. It is a preference, not a guarantee: a pinned server whose model is no longer ready, that is out of free slots, or that already has others queued, is not jumped ahead of an idle one.",
    # #1124: aligned with the renamed control — the old claim that "nothing in routing reads it"
    # went stale with #868's per-conversation pins and #439's residency, both of which key on this
    # identification (pins.py's `(conversation_id, model)` table; residency.py's "no conversation
    # identity: zero work").
    "conv_telemetry_enabled": "Conversation continuation identification: the router fingerprints each chat request's message chain and records in the request log which conversation it continues, its turn number and its size. This is the identity conversation-aware routing keys on: conversation pins keep a conversation's requests on one server, and the residency rule defends a conversation's cached prefix — both look the conversation up through this fingerprint, and a request it cannot identify is treated as a new conversation with nothing to defend. Off means nothing is hashed, those request-log columns stay empty rather than showing a zero, and the conversation-aware rules have nothing to act on.",
    "conv_block_chars": "Conversation telemetry: roughly how many message characters make one fingerprint block. Blocks are cut at message boundaries and stand in for the cached prefix a later request could reuse, so a smaller value spots shared prefixes more finely and a larger one keeps the recorded tree smaller.",
    "conv_ttl_s": "Conversation telemetry: how long an unseen conversation stays resumable. After this idle window a returning conversation is identified as new — matching physical reality, since its engine cache has almost certainly been evicted by then. One exception: while the router holds a residency claim for a conversation it keeps that identity, because a hold protecting a conversation the router has forgotten protects nothing. That is a stay rather than extra time — the identity ages out on this window as soon as the claim ends.",
    "conv_shadow_enabled": "Residency scheduling shadow mode. On, the router asks at each dispatch whether letting this request take a slot would interrupt a conversation whose cached prefix is expensive to rebuild, and records the answer in the request log: how long a protection window would have held the engine, and how much re-prefilling it would have saved. Nothing is delayed and nothing is reordered — the point is to compare that answer with the queue waits that really happened and decide, server by server, whether enforcement would pay. Off means no residency reasoning happens at all and those request-log columns stay empty.",
    "chain_shadow_enabled": "Chain reconstructability shadow: whether a conversation turn carries enough of its own conversation to be continued on another machine. The rule is that such a turn may move machines, but only when the conversation can be reconstructed, and that the test must be made against the request in hand — never against a history the router kept. On, **two triggers** write the four request-log columns: a turn whose caller names a `previous_response_id`, and any turn this router identifies a conversation on, which is how the Chat-Completions traffic that carries its history in `messages` is covered too. Each records what the body carried (`turn-only`, `messages`, `messages+items` or `referenced`), what rebuilding that history elsewhere would cost at the prefill rate above, and — only when the machine holding the conversation cannot take the turn immediately — how able the other servers this key may use are to start the model. Where the two differ matters when reading the log. A row with no parent verdict is the second population: its holder is **inferred** — the server this turn would have been offered first — rather than named by the caller, so the figure reads *would a conversation this router guessed have been replayable*; and its queue wait is this caller's own, not a holder's, because such a turn has a whole candidate list. Nothing is moved, delayed or reordered by this switch — moving a declared chain off a machine that cannot serve it is the separate `Re-home a chain whose machine is gone` control — and **no conversation content is stored anywhere**: the columns describe a body the router reads and immediately forgets, which is the privacy half of the rule. This is an evidence instrument meant to be read and then removed once the rule it informs has been chosen. Off asks nothing and leaves the four request-log columns empty rather than showing a verdict.",
    "chain_rehome_enabled": "Chain re-home: what happens to a turn that continues a `previous_response_id` chain when the server that produced the earlier turn **cannot serve this one** — it is offline or switched off, its owner's account is parked, or that server's availability mode now blocks the chain's model. On, such a turn continues on another server this key may use that hosts the model, **provided the request body carries the conversation**: a body that resends its own history can be replayed by a stranger machine, and the request log records which server the turn left, why that server could not serve it, and what rebuilding the history costs. A body that carries only a new turn plus the id has nothing to replay, so it still waits for the machine holding its state and the answer stays `503 sticky_target_unavailable` — a chain is never moved onto a machine that would have to invent the conversation. Off keeps the hard route: the turn is refused with that same 503 even when another healthy server hosts the model. What is **not** here is the other half of the rule — moving a chain off a server that is up but busy because moving looks cheaper than queueing; that needs a hand-over price measured on a live fleet, and is not built.",
    "conv_residency_floor_chars": "Residency scheduling: the conversation size, in fingerprint characters, at which holding its engine cache starts to pay. A conversation below the floor costs little to re-prefill, so requests keep interleaving fairly; only conversations at or above it would be given a protection window. The thrash report's calibration sweep is the measurement that tells you where this floor belongs for a given server.",
    # copy keep 0fcf2 #664
    "conv_residency_window_s": "Conversation residency, enforced against an active owner: how long one conversation may keep its hold on a machine in an unbroken run, measured from when it took the machine. Past it the pair is no longer defended *for* that conversation, even while its turn is still running: an arrival from another conversation is told to go and queue, so it takes the slot ahead of the owner's next turn, which is what makes this a yield rather than a ceiling a busy agent walks straight past. A turn already in flight is never cut off. This replaced the residency planner's earlier base horizon on the acting path, where a window plus turn costs made every hold run to the ceiling below. **Read this number together with `Residency minimum replies`, because a run ends when both are spent and not when either one is**: the clock alone never takes the machine from a conversation that has not yet been given that many replies, and nothing else shortens the window — not how many replies fit inside it, and not how many other conversations are queued behind it. What a queue pays is therefore bounded by this number plus the one turn already in flight, which is what makes the wait a known cost rather than a race to knock.",
    # copy keep 13d85 #664
    "conv_residency_min_replies": "Conversation residency: the fewest replies a conversation is given before its run may end, so `Residency window` cannot take the machine away from a run that has barely begun (renamed from `conv_residency_slice_floor_replies`, the name it had when a reply cap still shared the slice with it). It is a minimum and **not** a ceiling: a run yields once its window has run out **and** it has been served this many replies, so a conversation that gets 3 replies in 5 seconds keeps the pair for its whole window — if you can get 20 replies in 60 seconds, good for you, you still got the 60 seconds — and no reply count and no queue ends a run early. 3 is the ruled default: the 24-hour read (24 h to 2026-11-26 07:31 UTC) found **291** runs that passed the residency window without reaching 3 replies, every one of which a clock-only rule would have ended after a single exchange — on one machine a reply there takes 144 s at p95, so one exchange is a fair run. Where the window has fired but this minimum has not been reached, the run keeps the pair and the waiting conversation is bounded by what is actually in front of it: one turn of the owner's, measured from its own completed turns, its remaining grace if it has finished, or this caller's own ceiling when nothing was measured. A minimum holds a claim open, it does not hand out more time. Set it to 0 to let the window end a run whenever it fires, which is the behaviour before the minimum existed.",
    "conv_residency_deficit_turns": "Residency scheduling: how many turns of the protected conversation's missing prefix are added to its hold horizon, in turn costs. This shapes only the shadow's counterfactual and the eviction window check, not the wait a request actually pays — enforcement no longer inflates a hold by the resident's turn cost.",
    # copy keep 8a56a #664
    "conv_residency_hold_cap_s": "Residency scheduling: the ceiling on any single protection hold, which is also the starvation floor — no waiting request can be held behind a residency window longer than this, however big the protected conversation is. Read it as a floor and nothing more: it is never a service length, and the request log now says which bound a wait reached — `hold-cap` in `residency_wait_bound` means nothing measured was shorter. That one value separates two situations the wait figure alone could not: a machine the residency rule could not price, and a grace configured past the ceiling. Read it beside `residency_pair_waiters`: a cap-length wait with nobody else standing for that machine and model is the mechanism defending a warm prefix from one patient caller, which is what it exists to do; the same wait with several is the same ceiling standing in for a window the router could not price either, because a queue does not end a run early.",
    # copy note: The wording has to keep two separations visible in one sentence — this bound vs. the hold cap above (a different population, not a smaller ceiling), and ending the caller's wait vs. cutting the resident's turn (the reply in flight still runs to its end).
    "conv_residency_borrower_cap_s": "Conversation residency: the most total time a conversation belonging to **another account** may keep the owner of a machine out of that machine. This is the one residency rule that asks who is waiting, and it asks only to cap, never to reorder — residency itself stays owner-blind, so the owner is still told to wait behind a stranger's warm claim exactly like anybody else, and no request's rank or route changes because of who owns the box. What expires is the caller's **claim to wait**, not the reply in flight: the owner then goes to the scheduler's queue behind that turn and ahead of the borrower's next one, and the row reads `borrower-cap-spent` in `residency_declined_by` with `borrower-cap` in `residency_wait_bound`. The clock is the caller's cumulative held-out time across every residency ask it has answered to, not one slice — `residency_wait_ms` already sums slices, so a per-slice bound would change nothing. 20 s is the ruled default, chosen against 24 h of this fleet (to 2026-12-07 11:03 UTC): 463 paid holds, 460 of them behind the holder's own account, and the **3** behind a different account accounting for 167.7 s — 1.3 % of the day's hold seconds. Set it to 0 to turn the bound off, which restores every population's behaviour before this rule existed rather than ending every hold against a stranger at once. It stays inside `Residency hold cap`, which remains the outer ceiling for everything.",
    # copy keep f289d #664
    "conv_residency_grace_s": "Conversation residency: how long a conversation whose reply has finished keeps its hold, while it thinks between calls — the gap from one answer arriving to its next request going out. Within that gap another conversation waits its turn; past it the claim is spent and that conversation goes through. Set it to cover your agents' tool round-trips. The first live enforcement run is what this knob exists for: a request waited 299.75 s behind a conversation that had gone quiet minutes earlier, because holding across silence was never a rule before it was measured. A person typing at a prompt is protected by priority keys, not by this window. This gap is also the one residency boundary that cuts under `Residency minimum replies`: a conversation that has answered and stays away past the gap has abandoned the pair itself, so the run ends there whether or not it had its minimum replies — and, since the yield rule became an AND, it is the earliest a run that keeps coming back can end.",
    # copy note: Names the population this rule asks about, because every other residency knob here is
    # deliberately blind to it: the sentence has to say which side of the account boundary lengthens and
    # which does not, or an operator reads it as a general grace increase and wonders why their own two
    # conversations still evict each other. It also has to keep the pair with `Residency borrower cap`
    # visible — one number is waiting, the other is recomputation — and say what the arrival pays, since
    # this is the residency rule that makes a stranger wait *longer* for a reason it can read off the
    # caller's account.
    "conv_residency_owner_grace_s": "Conversation residency: how much longer the **machine's own account** keeps a finished conversation's claim on their box than `Residency grace` gives everybody else — the owner's think-gap, defended against arrivals from other accounts. It exists because sharing a box is a donation and not a downgrade: the owner's warm prefix should not be the first thing a stranger's arrival re-prefills. It reaches across that boundary in one direction only. The claim it lengthens is one belonging to the box's owner, and only when the arrival is a different account, so two conversations of the same owner still contend at `Residency grace` exactly as before, and nobody else's claim is lengthened by it. 30 s is the built default: three times the guest's 10 s, so an owner's own tool round-trip that includes a build or a test still finds its prefix, and deliberately the same order as `Residency borrower cap`, which is the same principle pointed the other way — that one bounds what a stranger's warm claim may cost the owner in **waiting**, this one bounds what a stranger's arrival may cost the owner in **recomputation**. What the waiting stranger pays is still bounded by `Residency hold cap`, and a value below `Residency grace` grants the owner nothing. Set it to 0 for the behaviour before this rule, where an owner's finished claim and a guest's kept the pair for exactly as long.",
    # copy note: The operator's decision switch, and the only place the page says which machine shape residency pays on: a one-slot single-model box earns output tokens and pays less recomputation, a multi-slot box that already holds its models pays waiting and defends nothing. It also names the endpoints the rule is never asked of, so nobody tunes a hold expecting it to cover image or transcription traffic.
    # copy keep 841d9 #690
    "conv_residency_enabled": "Conversation residency enforcement: the switch that lets the residency rule act rather than only record. A hold is made only where this is on **and** the server's own Residency checkbox is on, because the economics differ machine by machine. What the trade is measured in is ruled: the work a machine does — output tokens per box-minute, and tokens processed per token produced — with a caller's waiting as the bound on the mechanism and never its denominator. On the shape the rule exists for, a single-slot box warm on one model, holding pays in work: 33 matched minutes on one such box (2026-12-08) measured **2,531 output tokens per minute at 18.6 tokens processed per token produced** with residency on, against **1,702 per minute at 30.3** with it off, because same-conversation continuity fell from 71 % of turns to none and every turn then recomputed its own prefix. On a box with several slots the ruling decides what a hold can cost: it reserves **one execution slot** — the one the resident's prefix is parked on — rather than the machine, so an arrival the box can serve from another slot is served, and only a box full to its ceiling ever makes a caller wait. The switch is then a decision about that box's busiest moments, not a tax on its idle ones; keep it off where the engine retains no prefix at all, because there the waiting buys nothing even when the box is full. Off by default: a deployment that touches neither switch interleaves requests exactly as it did before enforcement existed. Speech and image requests are never held: each answers one request and carries no next turn, so there is nothing for a hold to keep warm.",
    # copy note: Names the knob's currency so a positive value is not read as the residency decision: both sides of the gate are milliseconds, so it bounds how long a caller may be held, not whether the hold paid.
    "conv_residency_enforce_ratio": "Conversation residency: the ceiling on how long a hold may make one caller wait, expressed as a multiple of the re-prefill the planner estimates that hold avoids. 0 — the default — means eligibility alone decides: you switched residency on for this machine, and that is the decision. A positive value reinstates the residency planner's original price gate, refusing a hold whose wait exceeds this multiple of the resident's chain priced at `Cold prefill cost`. That test is asked of every class of hold, including one whose resident is still generating — the class that costs a caller most, and the one the gate used to wave through; a refusal there is written as `price-in-flight` and sends the arrival to the queue behind that same turn, it does not cut the turn off. Both sides of that comparison are milliseconds, and that is what the ruling on this gate is about: milliseconds-of-wait measure a caller's patience, not the machine's work, and on a one-slot box a hold costs the box no work at all because it was going to run the resident's turn regardless. Re-based onto the work reading, this value will bound waiting and nothing more; until that lands, a positive value here is a patience bound that can refuse holds the work figures say are worth taking. It moved off a fixed 2.0 because measurement found that value unreachable on any fleet whose turns take tens of seconds, so the constant was returning a verdict before the traffic had been looked at.",
    # copy note: Scales a milliseconds-on-both-sides weighing, so a reader must not take a better ratio here as evidence the mechanism pays in work.
    "conv_residency_credit_turns": "Conversation residency: how many re-prefills a single hold is credited with, while that hold's horizon is charged `Residency window` plus `Residency deficit turns` turn costs. Default 1 keeps the planner's original arithmetic. Setting it to the deficit turns compares like with like — a horizon claiming three turns of the resident's time is then weighed against three turns of warm prefix — which is what makes the enforce ratio above meaningful instead of pricing a three-turn cost against a one-turn benefit. Both halves of that weighing are still milliseconds, so this knob scales the patience bound, not the decision; the work reading that decides whether residency pays is measured from the request log instead.",
    # copy note: Prices time, not work, and is shared by four shadows; the note exists because the shipped 250 ms per 1,000 characters is an order of magnitude above what the reference fleet's engines measure, so a calibrated figure has to come from the benchmark route.
    "conv_prefill_ms_per_kchar": "Residency scheduling: how many milliseconds the router assumes a cold prefill takes per 1,000 fingerprint characters — the price it puts on a lost prefix, and the rate shared by the residency, eviction, pin-flip and chain shadows. It is a time price, so it feeds only the patience half of the trade: what residency is decided in is engine work, which is read from each row's `prompt_tokens` and `cached_tokens` and not from this constant. Calibrate it from a measurement rather than keeping the shipped default — 250 ms per 1,000 characters is far above what the reference fleet's engines measure, at 8 ms per 1,000 on one single-slot box and 40 ms on another, and a controlled benchmark on a third box measured about 10 ms; a rate that high credits a hold with more recomputation saved than the engine actually recovers. `POST /admin/api/v1/servers/{id}/benchmark` reports the figure for one engine and model, and the thrash card's measured cold-prefill rate is the fleet-side version of the same number.",
    "model_evict_shadow_enabled": "Resident-model eviction shadow: on a single-model machine that is warm on some other model, the router weighs whether pushing that model out to load the one this request wants is worth the swap. The queue decides — the waiting this swap would end — and the price is what the pushed-out conversation pays re-prefilling when it comes back, at the cold-prefill rate above. A resident that is not free is recorded with the reason instead: still in flight, pinned to a client, wanted by a waiter, inside its residency window, or inside the swap cooldown. Nothing is swapped and nothing is delayed: the verdict, the model it would push out, both figures and how many requests are waiting go into the request log, so the trade can be read against real traffic before anyone acts on it. Off means the question is never asked and those five request-log columns stay empty.",
    # #352: written to be read beside the residency rows above — it borrows their prefill price and
    # shares their shadow discipline. The wording has to carry both promises at once: that the
    # verdict is recorded, and that nothing acts on it, because a reader who believes the second part
    # is wrong will move traffic on a number that never moved anything.
    "pin_flip_shadow_enabled": "Whether the router weighs, at each dispatch, whether keeping a request on the server its conversation is pinned to is worth that server's cache. On, the request log records the verdict for each such attempt: whether higher-priority requests are queued ahead of this one on that server while another server this key may use could start it immediately, which server the pin pointed at, and what rebuilding this client's prompt there would cost. Nothing is moved, delayed or reordered, so routing is identical either way — the point is to see how often a client waits behind traffic that outranks it, and what moving it would have cost, before spending anyone's cache deliberately. Off means no weighing happens and those three request-log columns stay empty rather than showing a verdict.",
    # #381 Phase 1: written to be read immediately after the eviction shadow above, because the two are
    # the same instrument pointed at different questions. #344 asks whether one swap is worth its price;
    # this asks what a machine's *rotation* costs, which is the question a swap-by-swap price cannot
    # answer and the one #381's ceiling has to be chosen from. The wording has to make the absence of a
    # ceiling explicit — a reader who sees "rotation lease" on a Settings page will otherwise assume the
    # router is holding machines, and it is not.
    "lease_shadow_enabled": "Rotation-lease shadow: at the same instant the swap cooldown above decides whether a single-model machine may change hands, the router also records what the lease rule would have said — which model this machine holds now and would be kept on or released from, how long the request wanting another would wait for that answer, how much waiting on this machine that answer spends, and how long the machine has been rotating, including whether it is now being asked straight back to the model its last swap let go. Nothing is held, delayed, reordered or dispatched differently: routing is identical either way, and the six request-log columns and the routing digest carry the verdicts so the intervals can be read from live traffic. This switch ships no ceiling and no grace of its own — the Model lease idle release on the warm-handoff card is the grace it measures — because a hand-over costs swap time plus the prefill cache it discards, and the acting default has to come from the measured benchmark figures rather than from arithmetic. On by default: the deployment producing these intervals is a container nobody can shell into, and a measurement that waits for someone to switch it on is a measurement that does not happen. Off asks nothing and leaves those six columns empty.",
    # #381 (ruling comment 27428): the acting half of the Start-vs-wait measurement, and the reason this
    # entry is long is that the switch changes which machine a request is admitted to.
    # copy keep b22ff #381
    "warm_wait_enforce_enabled": "Swap defer price test: the machine-swap cooldown passes a single-model machine over to another candidate whenever it is inside its rotation window, and until now that was decided by clocks alone — the caller was made to wait, or sent elsewhere, without anyone asking what the two options cost. On, the router asks that question first, for this machine and this request: wait out the rest of this cooldown on the machine that already holds the model, or rebuild this client's prompt on the machine the request would otherwise go to. The wait it compares is the same number a refusal would have handed back as `Retry-After`, so the two answers cannot quote different clocks; the rebuild is priced from the conversation this request actually carries, so a caller with no measured conversation is never kept waiting on an imaginary saving. If waiting comes out cheaper the machine is **kept and the request joins its queue**, the same way a request joins the queue during the quiet period — the caller pays queue time and is never answered model_swap_cooldown for this reason. If starting comes out cheaper, or if either side cannot be priced, the machine is passed over exactly as before, and the refusal with a retry hint is still the answer once every candidate has been tried. The grace window and both rotation axes are unaffected, and the switch can only defer a swap less often than the cooldown already did — it never holds a machine longer or shortens a window. Off, which is the shipped default, nothing on this path changes: the ruling that a measurement may become a decision is a ruling, and it has to be taken per deployment rather than inherited from a number that looks obvious.",
    # copy note: The knob bounds how often one (key, model) pair is moved between servers. Two halves read the window: the displacement shadow's verdict, and the pin write that refuses to follow a response during the window. The tooltip must say both, and that the pin can be stale inside the window.
    # copy keep b220d #864
    "pin_flip_cooldown_s": "How long one client's requests for one model are left where they are, once the router has just weighed moving them. Rebuilding a prompt costs the client real time, so this is the limit on flip-flopping: the same client is not displaced again inside this window. It counts per key and per model, not per conversation, and it is armed only by a verdict that would move the client — a verdict that decides to stay leaves the window to run out on its own, so a client stuck behind higher-priority traffic is never held there forever. The window holds the pin itself too: while it runs, a response served by another machine does not move the pin, so this number bounds how often the client is actually moved rather than how often a move is reported. The pin can therefore name a machine the client is not being served on until `pin_ttl_s` ages it out, because holding the pin does not extend it, and `GET /admin/api/v1/pins` counts the writes it refused as `writes_held`. The default sits between the model-swap cooldown and the pin TTL and is meant to be re-chosen from the verdicts this shadow collects, which `GET /admin/api/v1/analytics/cooldowns` prints two ways: the split of `no_alt` — `no_alt_starved_nowhere_to_move` (waiters were ahead of this client and there was nowhere to move it) against `no_alt_late` (nothing outranked it), which every fleet produces — and `suppressed_rate`, the share of attempts that wanted to move that the window held back, which is the figure to choose against once a fleet produces `displaced` verdicts at all. On a fleet where each model lives on exactly one server that rate is `None` for as long as the fleet lasts, and `None` means the window was never *asked*, not that it never limited anything; `suppressed_rate_quotable` says the same when the population exists but is too thin for one verdict to be worth quoting. 0 turns the limit off on both halves, so Analytics shows the churn rate with nothing holding it back and every pin follows its response.",
    "keepalive_interval_s": "How often the router pings each tunnel WebSocket to detect dead connections quickly.",
    "rate_limit_per_key_per_min": "Optional cap on each client key's request rate, counted as a token bucket that refills to this many requests per minute. 0 turns the limit off. A key past the cap is answered 429 + Retry-After. The check runs where the key is authenticated, so it covers every inference endpoint, and it counts per router process.",
    "rate_limit_per_ip_unauth_per_min": "Per-source-address cap on requests that carry no API key, or a key that does not resolve. The address is charged before the database lookup a bad credential triggers, and gets the request back when a key turns out to be valid — so a working key is never throttled for the address it arrives from, while guessing and keyless flooding cost something. 0 turns it off; the default is deliberately generous so only a flood is capped. A capped address is answered 429 + Retry-After. Counted per router process, and the address is the TCP peer the connection arrived from unless that peer is one of the proxies in `trusted_proxy_cidrs`.",
    "rate_limit_per_ip_per_min": "Optional cap on requests from one source address once the key has authenticated. Off by default, because one address is frequently a whole office behind a NAT or a single proxy exit and everyone there shares the bucket. While it is off, an address using many keys is limited only by each key's own bucket. Checked after the per-key cap, so a legitimate client's rejection still names its key's limit. 0 turns it off; counted per router process.",
    # #270: a realtime socket is not a request. The rate limit above charges one token per handshake,
    # so a key can keep opening sessions that stay open; these two cap how many sessions exist at once
    # instead, and the third bounds what a session may bank while its turn is running.
    "realtime_max_sessions_per_key": "How many realtime sockets one client key may hold open at once. A realtime session is not a request: an idle one asks for nothing, but the router carries its task and buffers until the client closes it, and every turn it later asks for takes a slot on a real server for its whole duration. The request rate limit does not cover this — it charges one token per handshake, so a key limited to 4 requests/minute could still open 4 new sessions every minute forever. A socket past this cap is refused before the upgrade is accepted, with 429 `realtime_session_limit_exceeded`, which is a different code from the rate-limit refusal so a client can tell the two apart. 0 turns it off; counted per router process.",
    "realtime_max_sessions_per_ip": "The same cap applied per source address. Off by default, for the reason the authenticated request cap is off: one address is often a whole office behind one exit. Turning it on is what bounds idle sockets accumulated by many keys that share a NAT — the per-key cap alone does not. Refused with the same 429 and code; counted per router process.",
    "realtime_max_queued_events": "How many events one realtime session may bank while its current turn is still running. Turns run one at a time, so frames sent during a turn wait — and each one waiting is a later engine request that will take a queue slot and be billed to that key. The WebSocket's own flow control bounds the bytes of what waits, never the count, so this is the count. A session that floods itself is answered with an `error` event and its excess frame dropped; the accepted events still run, and the session keeps serving. Generous by design: the point is a stated bound the client can read, not a throttle.",
    # #208: keyless access is an admission decision, so it sits beside the admission limits — and the
    # refusal below is why: the cap two rows up is what makes this knob safe to turn on at all.
    "allow_anonymous_access": "Serve inference requests that carry no API key. Off by default, and turning it on is refused while the unauthenticated address limit below is 0 — keyless traffic that no bucket bounds is exactly what this must never create. When on, a keyless request reaches only servers whose sharing is set to everyone: another account runs invisible to it, its own specifically shared servers stay private, and a virtual model cannot be requested without an account. Such a request queues behind every request that carries a key, whatever the client tries to claim in its priority header, so it is the first traffic to time out when a server is saturated. Both doors accept it, and the realtime session does not: one keyless session would hold a server slot for minutes. Its request rows carry no key and no account, so the Requests page reads them as anonymous rather than as an unnamed account.",
    "health_check_interval_s": "How often the router probes each server's GET /v1/models to check it is alive.",
    "health_failure_threshold": "Consecutive failed health probes before a server is marked degraded and excluded from routing until it recovers.",
    "warm_guard_enabled": "On a single-model server, hold the first request for a model until the engine has it loaded: read the engine's own load state where it publishes one, otherwise send a tiny warm-up request first. Client traffic never lands in the window where the engine rejects everything, so a model still warming is refused with 503 model_warming + Retry-After instead of reaching those instant errors. Turn off to route exactly as before this guard existed.",
    "warm_state_cache_s": "How fresh a native engine load-state read (LM Studio, Ollama) may be when the warm guard consults it — and how often a waiting request re-polls a model reported as loading.",
    "warm_valid_s": "How long a model proven warm (native state, warm-up probe, or a served request) is trusted before the warm guard re-checks. On a single-model server, serving a different model ends this immediately.",
    "warm_probe_timeout_s": "Maximum seconds an internal 1-token warm-up probe waits for an engine to load the model and answer.",
    "warm_probe_wait_s": "A single-model engine has one model-swap window shared by all its models, so only one warm-up probe may run per engine at a time. A request whose model wants a probe while another model is mid-warmup waits behind it up to this long and then reconsiders; a request that waits the window out gets 503 model_warming + Retry-After with no engine attempt.",
    "warm_wait_timeout_s": "How long the router waits out a model the engine itself reports as loading before giving up on that server and answering 503 model_warming with Retry-After. The default is 120 s because a real load takes longer than the queue wait; a wait that runs out is remembered as a failed load for warm_cooldown_s, so a queue of waiters does not each pay the full wait.",
    "warm_cooldown_s": "After a warm-up probe fails, how long requests skip that server instead of probing it again — this is what bounds how often a struggling engine is touched. The same window also covers a failed load: a probe that spent real time and failed, and a loading wait that ran out, are remembered here, so the requests queued behind them are refused 503 model_load_failed with Retry-After instead of paying for another doomed load. Its length is read, not guessed: `GET /admin/api/v1/analytics/cooldowns` reports the outcome of the first attempt after each such refusal (`retry_success_rate`) — follow-ups that come back served mean the window saved a doomed load, follow-ups that fail again mean it only added waiting.",
    "warm_busy_cooldown_s": "A warm-up probe refused within warm_instant_failure_ms carries the model-swap signature: the engine is mid-swap, not broken. Skip that server only this long before probing again; probe failures that took real time still use warm_cooldown_s. Nothing distinguishes the two in a ledger row, so `GET /admin/api/v1/analytics/cooldowns` reads this window from counters in the process: verdicts seen, attempts passed over, and how long a wedged machine took to serve the model again. Those figures reset at a restart.",
    "warm_instant_failure_ms": "A 5xx that comes back from a single-model engine faster than this is read as the model-swap signature, not a broken engine. On a warm-up probe it takes the shorter busy cooldown; on a served request it drops that model's warm verdict, so the next arrival is re-checked before real traffic goes out.",
    # #333: the fourth cooldown, and the only one of the four that bounds a swap the router *causes*
    # rather than an engine that is failing. Written to be read beside the three above.
    "model_swap_cooldown_s": "How long a model this router evicted from a single-model machine stays off that machine. Going back to a just-evicted model is the thrash shape: two callers alternating between two models pay a load every turn and neither ever gets a warm answer. A request whose only home is that machine is refused 503 model_swap_cooldown with Retry-After before its slot is taken — no queue time, no warm-up probe, no engine round trip, no attempt row. A waiter that has already waited at least as long as the hold still gets its load, so the guard cannot starve a caller; 0 turns the ping-pong guard off, and turning the warm guard off turns this off with it. What its length is worth is measured: `GET /admin/api/v1/analytics/cooldowns` reports, per refusal, the gap until that same machine served that same model again (`ask_back_p50_s` / `ask_back_p90_s` / `ask_back_max_s`) — a gap ending just past the window means the window was the whole wait, a gap far past it means something else was the binding limit and the window only added a floor.",
    "model_swap_cooldown_window_s": "How long a machine's swap-rate cap counts router-caused model swaps. A load that evicts nothing is not a swap — an idle single-model engine bringing up its first model, and any host that really holds several models resident, pay no cap here. `GET /admin/api/v1/analytics/cooldowns` prints `peak_exclusions_in_window` — the most one machine was held back inside a single window anywhere in the period, which is the figure comparable with the cap beside it — and `within_rate_window_share`, the proportion of one machine's holds that came back within one window of the last: a cap the period total never reaches is inert however busy the fleet looks.",
    "model_swap_cooldown_max_swaps": "How many router-caused model swaps one machine may make inside model_swap_cooldown_window_s. Past the cap its candidates are refused 503 model_swap_cooldown carrying the seconds until the oldest swap leaves the window, which is the number a caller can act on. The default is a measured rate rather than a round number: the 2026-11-04 run this fleet calls healthy averaged one swap per ~225 s, so 4 per 300 s leaves that traffic alone and bounds the churn shape measured the same week — 99 swaps in 1 200 s on one 2-slot machine. It was raised from 4 to 12 and changed what it is for: the model-swap quiet period below is now the mechanism that protects a resident model's cache, so this cap is the backstop for pathological churn only, and its default sits an order of magnitude above healthy traffic (about 1.3 swaps per window) and below the shape it exists to stop (about 25). 0 turns this cap off — the machine may then swap as often as the model-swap cooldown and the model lease allow, which is what this guard was ruled to be: a backstop an operator can switch off rather than the primary protection, and the cooldown beside it has had the same off value since it was written.",
    "model_lease_s": "How long a model a single-model machine loads is loaded *for*. The maintainer's ruling of 2026-11-26: *\"When a model is loaded, it is loaded for X minutes. IF no requests come in for that model in Y seconds, it can be yielded early. A starting value could be 3 minutes, and 60 seconds grace period.\"* "
        "A model's claim on a machine now ends at the earlier of its lease running out and the idle release below, so a model that is still being asked for stops being able to hold a machine indefinitely — the shape earlier rulings named but only half built, because the quiet period restarts on every served turn and nothing ever said this run is long enough. At the end of a lease the machine goes to the next model with traffic waiting for it, and the caller whose model was resident queues for it rather than being refused, which is the ruled shape unchanged. 0 turns the lease off and leaves the idle release as the only bound.",
    "model_lease_idle_release_s": "How long a machine must have served nothing of a model before that model's claim on it is yielded early (renamed from `model_swap_quiet_period_s`, the earlier quiet period). This is the release half of the lease, and it is still a wait rather than a refusal: a request wanting another model queues on that machine, bounded by queue_wait_timeout_s like every other wait, and is dispatched when the window ends, so the resident model gets this window to attract the next request it could have served warm instead of losing its cache to whoever arrived first. The hold ends early when a request already queued on that machine has waited as long as the hold has left to run, and the window restarts every time the resident model serves — the lease above is what bounds it. Three days of the eviction shadow found 629 of about a thousand candidate swaps that should not have happened, 338 of them because the resident model was serving at that very moment, against 335 worth paying. 0 turns the rule off; it also switches off with warm_guard_enabled.",
    "model_swap_quiet_period_s": "Retired name of `model_lease_idle_release_s`. Not editable: a row stored under it is read at startup, folded into the release, and logged as `setting_name_retired`, so a window an operator tuned before the rename keeps its meaning. Rename the stored key at the next deploy.",
    # #668: the second rename with the same carry-over. The value still means something, so it moves
    # with the name instead of being dropped the way #390 drops a withdrawn one.
    "conv_residency_slice_floor_replies": "Retired name of `conv_residency_min_replies`. Not editable: a row stored under it, and a boot variable under it, are read at startup, folded into the minimum, and logged as `setting_name_retired`, so a number an operator tuned before the rename keeps its meaning. Rename the stored key at the next deploy.",
    # #334: the four sentences that say what a pre-warm spends, because a knob that loads a model for
    # nobody is the one place this router asks an engine for work no client requested.
    "prewarm_enabled": "Load the model the fleet uses most on a machine that is doing nothing else, off by default. A pre-warm spends engine time for a request that has not arrived, so it happens only when the model has no waiters anywhere on the fleet and that machine has no request in flight, nothing queued, no warm-up running and no load cooling off. The target is counted from the request log over the window below, restricted to models this machine can actually serve, and the residency planner's conversation data is deliberately not consulted: a pre-warm that favoured one conversation would be a policy change on a different axis. A resident model is never pushed out — a machine holding a model that is in flight, pinned, wanted by a waiter or inside its residency window is declined, and a swap-shaped pre-warm is also declined by the model-swap cooldown above. Off, which is the shipped default, the router asks nothing of an engine on its own initiative.",
    "prewarm_interval_s": "How often the router looks for an idle machine to pre-warm. It changes only how often the same decision is re-asked, never the decision, and one pass warms at most a few machines so a fleet with many idle engines fills over several passes instead of putting every machine into a cold load at once — that shape is what leaves no machine able to answer if traffic arrives mid-pass.",
    "prewarm_window_s": "How far back the request log is counted to decide which model is the most used one to pre-warm. Counted on served attempts only, so a refusal or a route gap never ranks a model and the router's own pre-warm rows never rank their own model. Below a minute this stops being a window and becomes a snapshot of the last few requests, which pre-warms whatever happened to happen last; the lower bound is there for that reason.",
    "prewarm_max_warm_ms": "The most a machine may be asked to spend loading a model for nobody. The price is that exact server-and-model pair's own history: the median load window of real served loads for it inside the window above. A pair with no load history is unpriced and skipped rather than tried, because an unknown cost is not a cheap one — that is what keeps a first run from loading a 26 B model on a card that took 120 s last time someone asked. A machine whose measured loads exceed the cap is left alone.",
    # #413. These three describe a *job*, because a benchmark's value is entirely that two machines
    # were asked the same question; the caveat that a benchmark runs with nobody waiting belongs here
    # rather than only in the docs, since this is the text a reader is looking at when they decide
    # whether to trust the number.
    "benchmark_prompt_chars": "How long a prompt the *Benchmark* button asks an engine with. Fixed rather than taken from traffic on purpose: a prefill figure measured against one caller's prompt cannot be compared with another machine's, and the router's 1-token warm-up probe — the thing that measures a load — cannot measure prefill at all, because the load dwarfs it. The prompt is a fixed passage of known size, never a caller's text, and no prompt or completion is stored. Too short and the figure is the round trip's own overhead, which is what the floor is for.",
    "benchmark_output_tokens": "How many tokens a benchmark run asks for. Decode rate is the one benchmark figure that means nothing without a fixed output size: a decode rate mined from the request log is the rate of whatever reply each caller happened to want, while this asks every machine for the same number of tokens and compares the answers. Kept modest so a benchmark on a CPU-only engine still finishes in seconds rather than minutes.",
    "benchmark_max_runs_per_day": "How many benchmark runs one machine may be asked for in a rolling 24 hours. A press is a load, and it is a load taken on a machine whose owner may not be the person pressing: a warm benchmark of a model that is not resident pays the price the resident-model eviction shadow puts on it. The bound exists because one runaway loop with no bound produced 140,742 ledger rows in an hour on this fleet. 0 turns it off. Every run also refuses outright while the machine has anything in flight or anything queued, so a press cannot displace a caller.",
    "failover_backoff_s": "Pause before transparently retrying the next server after an upstream 5xx or connection failure, so failover never hammers an engine that is mid-swap or wedged. 0 disables the pause.",
    "request_log_retention_days": "How many days of request logs and server metrics to keep before the "
                                  "retention job prunes older rows. Each pruned day is folded into "
                                  "per-machine, per-model totals first, so volumes, tokens and waits "
                                  "stay readable after the individual rows are gone; the totals name "
                                  "no account and are read from GET /admin/api/v1/analytics/history.",
    # #293. The wording has to carry both halves of the promise in one line: that erasure is immediate
    # on the live rows, and that this window is the only thing that survives it. A reader answering an
    # erasure request reads this row first, so it names the ceiling and the per-subject alternative.
    "deleted_account_pii_retention_days": "How many days a deleted account's encrypted identity stays readable before the retention job purges it. Erasure anonymizes the account's own rows at once; this window is what an abuse investigation can still read. 0 turns the vault off and keeps nothing. The ceiling is 90 days wherever this is set, and one account can be held past its window instead of raising this for every account.",
    "pending_signup_expiry_days": "How many days a pending signup request waits for an admin decision before the retention job deletes it. Expired requests leave the Users page and free their squatted username; 0 keeps requests forever.",
    "retention_interval_s": "How often the retention job runs to prune old request logs, metrics, and expired routing state.",
    "db_vacuum_interval_s": "How often the same job rewrites the database file so deleted rows return their space to the filesystem. It runs only while nothing is waiting, because the rewrite holds the file, and only when the space the database has freed is worth copying it for. Set 0 to compact by hand instead.",
    "upstream_connect_timeout": "Maximum seconds to open a connection to an upstream engine before giving up.",
    "upstream_read_timeout": "Maximum seconds to wait for data from an upstream engine once connected. Raise for slow or very large generations. A wait that runs out before the engine has begun its answer is the same fact the tunnel's head timeout is: it is recorded as `upstream_timeout`, answered to the caller as a 504 with that code, and charged to neither the server's error rate nor its fault columns. A stall after the answer has begun stays a fault of the machine.",
    "tunnel_head_timeout_s": "Maximum seconds a request over a tunnel waits for its engine's status line and headers — the first bytes of the answer. A streaming engine sends those with its first token, so this never binds there; an engine that answers a non-streaming request in one piece sends nothing at all until the whole completion exists, so on such an engine this window is the ceiling on how long an answer may take. It defaults to the same value as `upstream_read_timeout` so a tunneled server is never held to a stricter limit than a direct one dialling the same engine. A machine that is unreachable does not wait this out: a dead tunnel link is reported by the keepalive, and a caller who gives up is noticed within `client_disconnect_poll_s`. A wait that runs out is recorded as `upstream_timeout`, answered to the caller as a 504 with that code, and charged to neither the server's error rate nor its fault columns: an engine still composing an answer it cannot send in pieces is not a machine that is unwell, and the row is kept for what it says rather than as blame.",
    "max_request_body_bytes": "Largest request body accepted. Checked against Content-Length before buffering, so an oversized request is rejected with 413 instead of read into memory. A request that arrives with no client key is held to the tighter `anonymous_max_request_body_bytes` instead; raising that one past this limit loosens nothing, because this limit still binds.",
    "anonymous_max_request_body_bytes": "Largest request body accepted from a caller with no client key. Applies only while keyless access is on, and only where it is smaller than `max_request_body_bytes`, which still binds. Checked against Content-Length before the body is buffered and refused with 413 before routing, queue admission or any engine call, so an oversized keyless upload costs the fleet nothing. The smallest value is 1 MB, roughly a quarter of a million characters of prompt, because the per-address bucket for keyless traffic limits how often a client may ask and never how large one ask is; a request carrying a key is held to `max_request_body_bytes`.",
    "score_w_tps": "How much a server's throughput (tokens/sec) moves its routing score; higher favours faster servers. Factors are compared only between the servers competing for this request, so the weights are relative and need not sum to 1, and a factor nothing has measured scores neutral. A warm model still beats a cold one whatever the weights say.",
    "score_w_lat": "How much a server's recent latency moves its routing score; lower latency scores better. Same relative scale as the other weights, and neutral when latency has not been measured yet or only one server is competing.",
    "score_w_err": "How much a server's recent error rate is held against its routing score; higher penalises flaky servers more. The rate covers the last hour, a server's own refusal of a bad request does not count against it, and a server with nothing recorded yet counts as error-free.",
    "score_w_load": "How much a server's free capacity moves its routing score; higher sends more requests to servers with slots open. On a single-model server that is busy with a different model, its free slots cannot take this request, so it is scored as fully loaded.",
    "score_w_node": "How much a server's node type moves its routing score, and what it favours depends on who is asking: a high-priority key prefers fast hardware and avoids slow nodes, a low-priority key prefers slow nodes that still have slots free, and a medium key gives node type no weight. Raising this weight makes whichever preference applies stronger.",
    "node_fast_tps_threshold": "Used only for a server whose node type is auto: its EWMA throughput (tokens/sec) at or above this reads as a fast node, below it as a slow one. Pick the type explicitly on the server and this threshold is ignored.",
    "response_state_ttl_s": "How long Responses-API sticky-routing state is kept, so follow-up calls in a conversation return to the same server.",
    # `cookie_secure` and the two proxy/SSRF posture keys moved out of this table into the Security
    # posture card's `POSTURE_HELP` (#279, #443), so their prose lives there now.
    # Failed-sign-in guard (#244): the panel is the control plane, so these four knobs are the
    # only thing between an attacker and a guessed password.
    "login_fail_threshold": "How many failed sign-ins against one username, inside the window below, start slowing further attempts down. Guessing names that are not accounts is counted the same way. A correct sign-in clears the count, so mistyping a password twice costs nothing.",
    "login_fail_window_s": "How far back failed sign-ins are counted. Older failures drop out of the window, so a penalty that has aged out simply disappears — this guard slows a guessing run and never becomes a permanent lockout.",
    "login_backoff_max_s": "The longest one sign-in attempt can be held. Past the threshold the delay grows by a second per extra failure up to this cap. 0 turns the delay off; the per-address cap below still applies. Never a lockout: the wait is what an attacker pays, and the account behind it stays usable.",
    "login_ip_limit_per_min": "Sign-in attempts accepted per minute from one source address, across all usernames. Charged before the password is checked, because that check — a database read plus a password-hash verification — is the work being bounded. A correct sign-in gets its token back, so an office behind one NAT or one proxy exit is never punished. Excess is answered 429 with Retry-After. 0 turns it off. The address is the TCP peer unless that peer is one of the proxies in `trusted_proxy_cidrs`.",
    "signup_global_limit_per_min": "Sign-up submissions accepted per minute across the whole router, whichever address they arrive from. The per-address figure above is the first line; this is the one a run cannot move by changing source address, because nothing about it is keyed on the address. It bounds how often the form can be asked which username or email already exists: past this many submissions in a minute, every further one is refused with 429 and Retry-After, and that wait doubles per refused attempt up to the cap below, so a sustained run pays the ceiling every time. The wait is announced rather than served, so a flood cannot become a flood of open connections. 0 turns this half off, leaving the per-address cap in place.",
    "signup_backoff_max_s": "The longest wait a refused sign-up submission is told to wait for. Past the router's per-minute budget the wait starts at a second and doubles per refused attempt up to this cap, and it ages out as the budget refills. 0 keeps the refusals and leaves the wait at the one a full budget already implies, so nothing grows.",
    "signup_ip_limit_per_min": "Sign-up submissions accepted per minute from one source address. Sign-up needs no credential and can create account rows or approval requests, so it is bounded per address rather than per username — no identity exists yet. Charged before the form is validated, because what a submission costs is a mail-server lookup, a uniqueness query and a password hash. A successful sign-up gets its token back, so several applicants behind one office exit are not punished; only refusals cost. Excess is answered 429 with Retry-After — a wait, not a lockout. 0 turns it off, and the address is the TCP peer unless that peer is one of the proxies in `trusted_proxy_cidrs`, like the sign-in cap.",
    "key_identify_limit_per_min": "Key lookups accepted per minute from one signed-in account, on either door of the identify form. The lookup answers a key's name from a value the caller already holds, and it is a hash plus an indexed read of that account's own keys, so the charge lands before it — that is the work being bounded. A match gets its token back, so working through one's own keys costs nothing; only misses do, which is also what a fishing run produces, and the cap is for that. Every miss answers the same sentence whether the value was never a key or belongs to another account, so the bound cannot be turned into a way to tell the two apart. Excess is answered 429 with Retry-After. 0 turns it off.",
    "password_verify_limit_per_min": "Password confirmations accepted per minute from one signed-in account, across the three doors that ask for the current password again: change it on the Profile page, erase the account there, and the same erase over REST. Those three verify the password themselves and the sign-in guard sits only on `/login`, so before this key existed a stolen session cookie or admin token could guess the current password at Argon2 speed, and a match is not just a sign-in — it installs a password the attacker chose, or deletes the account beyond any undo. Charged before the comparison, because the comparison is the work being bounded, and refunded on a match, so mistyping once costs nothing and only failures spend. A refused attempt never compares the password: it answers 429 with Retry-After over REST and the same sentence as a flash on the page. 0 turns it off.",
}

# Notification framework (#110): bus semantics and the traffic-spike heuristic.
NOTIFICATION_HELP: dict[str, str] = {
    "notify_enabled": "The notification bus's own on/off. With it off an event is dropped where it is raised: no provider is called at all, whatever the per-event checkboxes say and whatever providers are configured. With it on, an event still needs its own checkbox, a provider that is not silenced, and — for server-scoped events — a server the allowlist does not exclude. It switches delivery only: the router keeps logging and storing what happened either way.",
    "notify_disabled_providers": "Providers to silence, comma-separated by name (built-in: 'log'). Any provider not listed is enabled; disabling one never affects the others.",
    "notify_check_interval_s": "How often the traffic-spike check looks for a surge. It does not hold notifications up: the delivery bus wakes on its own short cadence, so an event raised between checks is sent without waiting for this interval. Lowering it finds surges sooner and reads the request log more often.",
    "notify_rate_limit_per_min": "Storm guard: the most notification events the router delivers per minute across all providers together. 0 removes the cap. Events the cap drops are counted, so throttling is visible rather than silent.",
    "notify_spike_enabled": "Whether the router watches proxied request volume for surges and raises a traffic_spike notification event.",
    "notify_spike_window_s": "How long a window is, in seconds. The detector counts request-log rows in the trailing window and puts that count on a per-minute scale before comparing it with the mean of the earlier windows it has seen, so widening the window makes the reading steadier without quietly making the absolute floor below softer.",
    "notify_spike_factor": "How many times higher than the baseline the current window's per-minute rate must be to count as a spike. The baseline is the mean of the last fifteen window rates this process has seen, so the first window after a restart can never spike.",
    "notify_spike_min_rpm": "Absolute floor: traffic must also reach at least this many requests per minute, measured over the configured window, so quiet instances never alert on '3× nothing'. The window's row count is divided by the window's length, so a 300-second window still has to hit this rate rather than merely this many requests in five minutes.",
    "notify_spike_cooldown_s": "After a spike fires, how long the detector waits before it can raise the same alert again — a sustained surge notifies once, not every check. A suppressed alert is a notification that was not sent, so there is no ledger row to query: `GET /admin/api/v1/analytics/cooldowns` reports what this process counted instead, the alerts the window let through and the surges it suppressed, and says when that process started counting because a restart erases both. A detector that is not running is reported as not running rather than as suppressing nothing.",
    "notify_status_enabled": "Whether server status changes (online/degraded/offline transitions) fan out to notification providers. Turn off to notify only about spikes and signups. Two transitions are never sent whatever this switch says, because neither is a fleet event: a tunnel link the router itself ended while restarting, and the first return of a tunnel machine that had connected before this process started. The status is still written and each muted transition still gets its own log line.",
    "notify_signup_enabled": "Whether user registrations awaiting admin approval fan out to notification providers.",
    "notify_login_storm_enabled": "Whether a run of failed sign-ins past the guard's threshold fans out to notification providers: one event per username per ten minutes, carrying the username and the count — never the password or the source address.",
    "notify_server_edit_enabled": "Whether an administrator changing a server owned by someone else notifies that owner: what was changed and who changed it. The durable record on the server's card is written either way, so switching this off hides the notice but never the history.",
    "notify_servers": "Server-name allowlist for server-scoped notifications, comma-separated; empty means every server. Events not tied to one server (traffic spikes, signups) always pass.",
    "notify_gotify_url": "Where the Gotify provider posts to (`{url}/message`), set here or from the environment; it takes effect on the next event, so pointing alerts at a new server needs no restart. A query string is refused, because Gotify accepts the app token as `?token=` and the request-line logger prints every query string — put the token in its own field. Plain `http` is allowed and warned about: a LAN or same-host Gotify is the common deployment, and over plain HTTP the app token crosses the network unencrypted, in the same shape the Servers page warns about. A trailing fragment is not refused but is named, on this card and on the save that wrote it: Gotify's own application screen displays the address of the application's *web page* (`https://host/#/applications`), a fragment is not a path, so appending `/message` asks the web root and nothing is delivered — save the server's base address instead. *Send a test* on this card probes every provider and answers per provider. Two refusals belong to the address itself: one in the always-blocked set (link-local, the cloud metadata endpoints, reserved bands) is refused at the save, because no notification target may dial it and `allow_private_engine_urls` governs private addresses, not that set; and moving the URL to a different host is refused unless the app token is written in the same save, because the stored token is never read back and a URL edit alone would post it to a host that was never handed it.",
    "notify_gotify_token": "The Gotify app token, sent as the `X-Gotify-Key` header rather than in the URL so it cannot reach stdout through the request-line logger. Stored encrypted under the `ENGINE_SECRET` envelope, shown on this page only as a marker saying a token is set, never returned by the settings API or a config export, and decrypted only inside the send that posts it. Blank means no token is configured, and an event then goes to the other providers with one named log line. Reset falls back to `BUNCHA_AI_NOTIFY_GOTIFY_TOKEN`. It belongs to the host its URL names, so moving Gotify to another host refuses the save unless this field is written in the same one: an empty box means keep what is stored, and keeping it would mean dialling it somewhere new.",
    "notify_gotify_priority": "Priority (0 quiet .. 10 loud) attached to messages the Gotify provider sends, re-read per event. Delivery needs a URL and a token, which may come from this page or from `BUNCHA_AI_NOTIFY_GOTIFY_URL` and `_TOKEN`; each message carries event metadata so Gotify clients can filter per recipient, starting with the `extras` key `buncha_ai_event`, which holds the event name ahead of that event's own fields. A filter matching the older `llm_router_event` name has to be retyped.",
}

# Notifications card (#144): the notify_* knobs get their own section — plain-words checkboxes
# (the bus's own on/off plus one per event type) for the basics, a collapsed Advanced block for the
# tuning knobs. The four toggles post as checkbox inputs, sentinel-paired in settings.html: a
# hidden "false" precedes the box and starlette's form[key] yields the later value, so partial
# SSR posts keep skipping absent keys exactly as before and settings_update needs no change.
# #343 renamed the first box: "All notifications" read as a select-all of the event rows below it,
# when it is in fact the bus's on/off — and "(master switch)" was implementation talk, not page copy.
NOTIFY_TOGGLES: dict[str, str] = {
    "notify_enabled": "Enable Notifications",
    "notify_status_enabled": "Server status changes (offline / back online)",
    "notify_spike_enabled": "Traffic spikes",
    "notify_signup_enabled": "New signups awaiting approval",
    "notify_login_storm_enabled": "Failed sign-in storms",
    "notify_server_edit_enabled": "Admin edits of servers you do not own",
}
# #251 split this card the way the tier split every other group: the switches stay where the reader
# is already standing, the tuning constants go into the Advanced tier. The two text fields stay on
# the card because they answer "who gets told", which is setup rather than tuning. #1124 gives the
# tuning numbers back to the card's own collapsed Advanced section (#144's shape), so the card no
# longer points at a page-level card for them.
#
# #325 adds Gotify's two configuration fields to this card, which is where they belong: the URL is a
# plain text field, and the token is `NOTIFY_SECRET` below — a credential needs its own control, not
# the table's text input, because a value that is displayed masked cannot be posted back unchanged.
NOTIFY_SETUP: tuple[str, ...] = ("notify_disabled_providers", "notify_servers", "notify_gotify_url")
# Runtime keys that hold a credential rather than a preference (#325). Membership here is what puts
# them on the Notifications card in the reference; the control itself is rendered by
# `admin/web.py`'s secret field, not by the card's generic table.
NOTIFY_SECRET: tuple[str, ...] = ("notify_gotify_token",)
NOTIFY_TUNING: tuple[str, ...] = (
    "notify_check_interval_s",
    "notify_rate_limit_per_min",
    "notify_spike_window_s",
    "notify_spike_factor",
    "notify_spike_min_rpm",
    "notify_spike_cooldown_s",
    "notify_gotify_priority",
)
# The Notifications card's contribution to the Advanced tier: same shape as a routing group, so the
# numbers keep their explanation beside them. #1124 renders it inside the Notifications card's own
# collapsed Advanced section — the blurb below is that section's prose, and the tuple's title no
# longer doubles as a sub-heading because the card it sits on is already titled Notifications.
NOTIFY_ADVANCED_GROUP: tuple[str, str, str, tuple[str, ...]] = (
    "notifications",
    "Notifications",
    "How often the notification bus runs, how many events it may send a minute, what the spike "
    "detector calls a spike, and how loud Gotify makes each event. The switches and the provider "
    "fields stay on the card itself — this is the tuning only.",
    NOTIFY_TUNING,
)
NOTIFY_KEYS = (
    frozenset(NOTIFY_TOGGLES) | frozenset(NOTIFY_SETUP) | frozenset(NOTIFY_TUNING)
    | frozenset(NOTIFY_SECRET)
)

# --------------------------------------------------------------------------- boot-only settings (#303)
# 21 fields no control can change (23 entries counting the two startup-state flags at the end of
# this dict), because what they configure is built once at startup: the
# listener, the two secrets, the CORS middleware, the notification bus's queue, the offline backoff.
# They have no tooltip because they are not on the Settings page — which is exactly why #108's answer
# needs these lines. That answer is that every settings field must be documented *somewhere*, and
# only operator-facing documentation may leave a hidden one out; `docs/deployment.md`'s environment
# table is the operator-facing half (the variables you are expected to set), and these lines are the
# exhaustive half, so a boot-only key is never simply absent from the record.
BOOT_ONLY_HELP: dict[str, str] = {
    "app_name": "Boot-only product name of this build, which is what `/openapi.json` and the Swagger and ReDoc pages title themselves with. The instance's own display name is the separate runtime setting `server_name`, which is what the header and the landing page show ahead of it.",
    "data_dir": "Directory the SQLite database, the optional `config.yaml` seed and the migration state live in. Fixed at boot because the database engine and the seed file are opened once, at startup.",
    "host": "Address the process binds at boot, and the address decides which families answer. The default is **empty**, which binds both families on two sockets — IPv4 and IPv6 out of the box. The two named wildcards are single-family: `0.0.0.0` answers IPv4 only, and `::` answers IPv6 only because asyncio marks the IPv6 sockets it creates `IPV6_V6ONLY`, so an empty value is the dual-stack answer and `::` is not. Uvicorn prints `http://:8000` for the default: that is the wildcard, not a typo (see `docs/deployment.md` §2). The app always serves plain HTTP — TLS is terminated in front of it — and the listener is not rebuilt at runtime.",
    "port": "Port the process binds at boot, fixed for the same reason as `host`.",
    "max_response_body_bytes": "Largest upstream answer the router holds in memory at once: a non-streaming reply, an upstream error or cold-model body relayed back to the caller, realtime's one buffered read, and the tunnel frames not yet handed to a client. One over it is refused with 502 response_too_large rather than buffered or truncated; streamed generations are outside it by design, since they are relayed chunk by chunk and accumulate nothing. Not runtime-editable because widening it means holding more of an engine's answer in RAM, and narrowing it can refuse an answer an in-flight request is already waiting for.",
    "engine_key_migrate_interval_s": "Cadence of the background pass that re-encrypts stored upstream keys onto the current engine secret. One pass also runs at startup, which is what decouples keys written before the secret split from the session secret; the Settings page's re-encrypt action does not wait for this one.",
    "session_secret": "Signs the session, CSRF and flash cookies. Set it once and keep it: unset, the router mints a secret for this process, says so at startup, and every cookie it has issued dies with that process. It encrypts nothing — protecting upstream keys is `engine_secret`'s job.",
    "engine_secret": "Encrypts each server's upstream API key at rest. Unset, keys are encrypted under a key derived from the session secret — the behaviour from before the two secrets were split — and those rows become unreadable at the next restart if that secret is itself ephemeral.",
    "engine_secret_previous": "Retired engine secrets still accepted for decryption, as a JSON list. This is what turns a rotation into a procedure: keep the old value here until the Settings page's re-encrypt counts show zero rows on its key id, then drop it.",
    # #293. Boot-only like the other two secrets, and for the same reason as it has its *own* value: the
    # drain that re-encrypts engine keys (#247) does not touch personal data, so sharing a secret would
    # leave vault rows on a key nobody is re-encrypting.
    "pii_secret": "Encrypts the deletion vault: the username, email and source addresses an erased account would otherwise leave unreadable. Its own secret on purpose — sharing `engine_secret` would couple personal data to a credential-rotation drain that does not re-encrypt it, and a rotation would quietly move PII onto a key nothing reads. Unset, there is no vault: an erasure anonymizes immediately and keeps nothing, which is the safe default. A database restored from a backup written under another value reports its rows as unreadable rather than guessing.",
    "secret_key": "Retired name of `session_secret`, still read so an upgrade that has not renamed its variable does not silently boot with a fresh random secret. Startup logs that it folded the value in; rename the variable at the next deploy.",
    "session_secret_is_ephemeral": "Not a setting: startup records whether `session_secret` was unset and the router minted one for this process, which is the state that means no session survives a restart. Read-only, and the change to make is setting `session_secret`, not this.",
    "session_secret_from_legacy_name": "Not a setting: startup records whether the session secret came from the retired `secret_key` name. Read-only; the fix is renaming the variable, not editing a value.",
    "session_epoch": "Any value different from the one last applied signs out every browser session at startup, including cookies still signed by a secret the router accepts. An unchanged value is a no-op, so the line can stay in the file. Browsers only — client keys, admin API tokens and tunnel agents keep working.",
    "cors_allow_origins": "Origins the CORS middleware accepts, as a JSON list. The middleware is mounted at startup, so a runtime change is impossible; an empty list mounts no CORS middleware at all, which is the right default for a router no browser calls directly.",
    "email_check_deliverability": "Whether a signup email's domain must resolve — an MX record, or an A/AAAA per RFC 5321 — before the request is accepted. Fails open on a transient DNS error so a resolver outage never blocks a genuine signup; `false` validates syntax only, which is the value for an offline deploy with no DNS.",
    "bootstrap_admin_username": "First-boot administrator name, an alternative to seeding `data/config.yaml`. Validated like every other account-creating path: a value outside the slug rule or under the minimum length refuses the boot and names the key instead of creating a broken account.",
    "bootstrap_admin_password": "First-boot administrator password, validated the same way. Deliberately not runtime-editable: a password the settings API could change would be a second way into an account, past the sign-in guard and the audit trail.",
    "bootstrap_print_password": "Whether a generated first-boot password is printed once, to the console only and never into the structured JSON logs. Set `false` for a headless deploy that seeds its administrator instead.",
    "last_used_model_ttl_s": "How long a client key's last-used-model preference survives, so a repeat request for a bare model id can return to the server that served it. Boot-only because that cache is sized and timed once at construction.",
    "backoff_base_s": "First wait a caller is given when its model is cached only on a server the router cannot reach: a 503 with a Retry-After starting here and doubling per consecutive failed health probe.",
    "backoff_max_s": "Ceiling on the offline backoff: the Retry-After a caller is told when its model is cached only on an unreachable server doubles per consecutive failed health probe up to this figure, so the wait stays bounded instead of growing without limit. It belongs to `backoff_base_s` — the two are one decision, not two knobs.",
    "notify_queue_max": "How many pending notification events the bus holds. Boot-only by design: the queue is sized once at construction, so changing it at runtime would mean rebuilding a bus that is already carrying events.",
}

# The two `Settings` fields that are startup *state* rather than configuration (#303). They are
# fields, so the reference names them — leaving them out would make an exhaustive table lie about
# its own completeness — but their line has to say they are derived, because nothing sets them and
# an operator who reads a row as tunable will look for a control that does not exist.
DERIVED_FLAGS: frozenset[str] = frozenset({
    "session_secret_is_ephemeral",
    "session_secret_from_legacy_name",
})

# The 20 runtime keys that no operator-facing guide names (#303's census): the warm guard's nine
# timings, the five score weights, the two conversation-identity internals, the two upstream
# timeouts, the tunnel keepalive and the retention cadence. They are settable from the environment
# and editable on the page, so they are not hidden — but their defaults are researched constants,
# several of which degrade routing if moved, and a guide that listed them as things to tune would
# invite exactly that. The reference names them and marks them; that is the whole of it.
TUNING_DEFAULTS: frozenset[str] = frozenset({
    "warm_guard_enabled", "warm_state_cache_s", "warm_valid_s", "warm_probe_timeout_s",
    "warm_probe_wait_s", "warm_wait_timeout_s", "warm_cooldown_s", "warm_busy_cooldown_s",
    "warm_instant_failure_ms",
    "score_w_tps", "score_w_lat", "score_w_err", "score_w_load", "score_w_node",
    "conv_block_chars", "conv_ttl_s",
    "upstream_connect_timeout", "upstream_read_timeout", "tunnel_head_timeout_s",
    "keepalive_interval_s", "retention_interval_s",
})

# The lookup table both readers use: every settings key that has wording, keyed by settings key.
# The Settings page reads it for a tooltip; `docs/settings.md` reads it for its meaning column
# (#303), which is the whole reason the dictionaries above live in this module rather than in
# `admin/web.py`.
SETTING_MEANINGS: dict[str, str] = {
    **ROUTING_HELP, **BRANDING_HELP, **DISCLOSURE_HELP, **DEPLOYMENT_HELP,
    **ACCOUNT_HELP, **POSTURE_HELP, **NOTIFICATION_HELP, **BOOT_ONLY_HELP,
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
# #251 splits each group at `ADVANCED_KEYS` below: the keys left over render at the top of the
# group's card, the demoted ones inside that card's own collapsed Advanced section (#1124 — the
# tier used to be one page-level card at the bottom). A group whose every key is demoted still
# renders its heading and blurb, with all of its keys inside the collapse — the blurb is what
# explains the constants.
ROUTING_GROUPS: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    (
        "logging", "Logging",
        "What the router writes about itself: how much detail its log lines carry, and when it says "
        "out loud that a response took too long to start.",
        ("log_level", "slow_response_log_ms"),
    ),
    (
        "queueing", "Queueing & admission",
        "Who may be admitted without a credential and what such a request may send, how many "
        "requests the router holds, where they wait, and when it refuses instead of queueing — "
        "including *which* request a full queue refuses: an arrival that outranks the weakest waiter "
        "on that server's line takes their place, and the waiter goes to the back rather than being "
        "turned away — plus the realtime sockets and the turn backlog that hold a server slot "
        "without ever being a request, and the two shadows that measure an admission decision "
        "without making one: what one queue for the whole fleet would have dispatched, and what "
        "choosing a machine that can start now gave up on one that is already warm.",
        (
            "queue_global_depth", "queue_per_key_depth",
            "queue_wait_timeout_s", "request_timeout_s", "queue_displacement_enabled",
            "allow_anonymous_access",
            "rate_limit_per_key_per_min", "rate_limit_per_ip_unauth_per_min",
            "anonymous_max_request_body_bytes",
            "rate_limit_per_ip_per_min", "family_affinity_max_wait_s",
            "cancel_queued_on_disconnect", "cancel_inflight_on_disconnect",
            "client_disconnect_poll_s", "backlog_shadow_enabled", "warm_wait_shadow_enabled",
            "realtime_max_sessions_per_key", "realtime_max_sessions_per_ip",
            "realtime_max_queued_events",
        ),
    ),
    (
        "conversation", "Conversation pinning & telemetry",
        "Keeps a multi-turn chat on one server, and measures conversations without routing on them.",
        ("pin_ttl_s", "conv_telemetry_enabled", "conv_block_chars", "conv_ttl_s"),
    ),
    (
        "residency", "Prefill Thrash Prevention",
        # #1124: benefit-led — the card is named for what it prevents (a conversation's cached
        # prefix rebuilt from scratch on every bounce) with conversation residency as the mechanism,
        # and the three acting controls sit at the top of the card with the instruments below them.
        "Prefill thrash prevention: a conversation that keeps returning to the machine already "
        "holding its cached prefix skips the expensive part of each reply — rebuilding the "
        "conversation from scratch — instead of bouncing between machines that each pay it. The "
        "mechanism is conversation residency: one conversation owns a machine for the residency "
        "window, keeps it across a short grace while it thinks between calls, and yields after "
        "that, so a conversation that has gone quiet cannot hold a machine nobody is asking for. "
        "The run has a minimum as well as a limit, and both have to be met before it ends: it "
        "yields at `Residency window` **and** `Residency minimum replies` together, never at "
        "whichever comes first, so a fast conversation cannot lose its place after one exchange "
        "and a long one cannot be cut off before its window is spent. Enforcement needs two "
        "switches — the global one here and a server's own Residency checkbox — because the "
        "economics differ per machine: one box in this fleet retains no prefix at all, so a hold "
        "there defends nothing. It needs conversation telemetry on, since a conversation the "
        "router cannot identify is one with nothing to defend. What a hold is *worth* is ruled in "
        "the machine's work — output tokens per box-minute, and tokens processed per token "
        "produced — with a caller's waiting as the bound on the mechanism and never the "
        "denominator; the Advanced tier's millisecond knobs are the patience bounds the verdicts "
        "are priced in, so a verdict says what a caller waited, not whether the hold paid.",
        (
            "conv_shadow_enabled", "conv_residency_enabled", "conv_residency_floor_chars",
            "conv_residency_window_s",
            "conv_residency_min_replies", "conv_residency_grace_s",
            # #714's owner grace sits immediately after the grace it extends: the page has to be readable
            # as "the guest's gap, then the owner's longer one", and splitting the pair across the card is
            # how an operator ends up tuning one and not noticing the other.
            "conv_residency_owner_grace_s",
            "conv_residency_deficit_turns",
            "conv_residency_hold_cap_s", "conv_residency_borrower_cap_s",
            "conv_residency_enforce_ratio",
            "conv_residency_credit_turns", "conv_prefill_ms_per_kchar",
            "model_evict_shadow_enabled",
        ),
    ),
    (
        "pinflip", "Pin displacement shadow",
        "What this card's two shadows measure and never act on: whether a client is waiting behind higher-priority traffic on the server it is pinned to while another server it may use could start it now, what rebuilding its prompt there would cost, how often the flip window would refuse to move it twice, and for a turn that continues a `previous_response_id` chain whether its own body carries enough of the conversation to be continued somewhere else at all. The one control here acts, and stays out of the Advanced tier for that reason: chain re-home is the switch an operator reaches for when moved chains turn out to be wrong, like the warm guard's kill switch above, not a constant with a researched value.",
        ("pin_flip_shadow_enabled", "pin_flip_cooldown_s", "chain_shadow_enabled",
         "chain_rehome_enabled"),
    ),
    (
        "warm", "Model Thrash Prevention",
        "Single-model engines: keep client traffic out of the model-swap window, "
        "and keep the router from making the engine swap so often that the swap costs more than the "
        "work it serves. The idle-time pre-warm sits here too, because its load is the "
        "same probe — it just runs while nothing is waiting, and it is off until an operator asks.",
        (
            "warm_guard_enabled", "prewarm_enabled", "model_swap_cooldown_s",
            "model_lease_s", "model_lease_idle_release_s",
            "model_swap_cooldown_window_s",
            "model_swap_cooldown_max_swaps", "warm_state_cache_s", "warm_valid_s",
            "warm_probe_timeout_s", "warm_probe_wait_s", "warm_wait_timeout_s", "warm_cooldown_s",
            "warm_busy_cooldown_s", "warm_instant_failure_ms",
            "prewarm_interval_s", "prewarm_window_s", "prewarm_max_warm_ms",
            # #413: the benchmark asks the same question the pre-warm asks — what does a load cost here
            # — except deliberately, for one named pair, with the answer kept as a measurement.
            "benchmark_prompt_chars", "benchmark_output_tokens", "benchmark_max_runs_per_day",
            # #381 Phase 1 sits here rather than on the residency card beside #344's eviction shadow,
            # because the grace it measures is this card's `model_swap_quiet_period_s`: a reader working
            # out why a machine is being held has to be able to see the knob that holds it and the
            # measurement of that hold on the same screen. #344 asks whether one swap pays; #381 asks
            # how long a machine should be allowed to hold at all, and ships no answer to that.
            "lease_shadow_enabled",
            # #381's acting half: the same measurement's verdict deciding this card's own defer, so the
            # knob that can let a held machine keep the request sits beside the knobs that hold it.
            "warm_wait_enforce_enabled",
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
            "upstream_connect_timeout", "upstream_read_timeout", "tunnel_head_timeout_s",
            "max_request_body_bytes", "response_state_ttl_s",
        ),
    ),
    (
        "scoring", "Routing score weights",
        "How the router chooses between the servers that can serve one plain model id: warm model first, then a score weighted over the factors below, and what counts as a fast node. A virtual model ranks its own pool by its strategy and ignores these weights.",
        (
            "score_w_tps", "score_w_lat", "score_w_err", "score_w_load", "score_w_node",
            "node_fast_tps_threshold",
        ),
    ),
    (
        "retention", "Data retention",
        # #1124: the no-contents sentence is the ticket's requirement, and it is a fact the code
        # keeps true — `RequestLog`'s docstring (models.py) says a row is metadata about a request,
        # never its text (#704), and `tests/test_no_message_content_logging.py` guards it.
        "How long request rows, metrics, pending signup requests and routing state are kept before "
        "the retention job prunes them, and how long an erased account's encrypted identity survives it. "
        "A request row is metadata about a request — when it ran, how long it took, which machine "
        "answered and what the router decided — never its contents: what a caller sent and what came "
        "back is stored in no table or log line, so no retention window can expose it. The vault's "
        "window is separate on purpose: traffic history is a debugging choice, and keeping a deleted "
        "account identifiable is a privacy promise with a ceiling.",
        ("request_log_retention_days", "pending_signup_expiry_days",
         "deleted_account_pii_retention_days", "retention_interval_s",
         "db_vacuum_interval_s"),
    ),
    (
        "security", "Sign-in & sign-up guards",
        "What guessing a password or flooding the sign-up form costs: how many failures "
        "start slowing an account down, how long the delay runs, what one source address may do "
        "a minute, what the whole router will accept for the sign-up form before it starts "
        "refusing, what one account may ask the key-identify door per minute, and what it may "
        "confirm that password per minute on the doors that ask again. The cookie "
        "flag and the client-address rule are on the Security posture card above — those three "
        "are posture, not throttling.",
        ("login_fail_threshold", "login_fail_window_s", "login_backoff_max_s",
         "login_ip_limit_per_min", "signup_ip_limit_per_min",
         "signup_global_limit_per_min", "signup_backoff_max_s",
         "key_identify_limit_per_min", "password_verify_limit_per_min"),
    ),
)

# #251: the advanced tier — tuning constants with researched defaults rather than settings an
# operator tunes in their first week, several of which silently degrade routing if moved. #1124
# renders them inside their own group's collapsed Advanced section, under that group's heading and
# blurb, instead of one page-level card at the bottom.
#
# Presentation only: every key below stays in `RUNTIME_SETTINGS`, stays runtime-editable with
# identical semantics, stays in the settings shape `openapi.json` publishes, and keeps its tooltip
# naming key and env (#205). Nothing here is env-only, and nothing is removed — a knob is hidden
# behind a control the reader can open, not deleted from the surface.
#
# Each key must also be claimed by a routing group above, or by the Notifications card's
# `NOTIFY_ADVANCED_GROUP`, so a demoted key cannot fall through to the "Other" fail-safe
# (`tests/test_settings_advanced_tier.py` asserts both).
ADVANCED_KEYS: frozenset[str] = frozenset({
    # The warm guard's timing model, all derived from soak runs (#103, #180, #181). Only the kill
    # switch `warm_guard_enabled` stays on the default page: turning the guard off must not need
    # the reader to expand anything. Same for #334's switch below — a pre-warm is off by default, and
    # an operator who wants to stop one should not have to open a card to find the switch, while its
    # cadence, window and price cap are tuning, not first-week knobs.
    "warm_state_cache_s", "warm_valid_s", "warm_probe_timeout_s", "warm_probe_wait_s",
    "warm_wait_timeout_s", "warm_cooldown_s", "warm_busy_cooldown_s", "warm_instant_failure_ms",
    "prewarm_interval_s", "prewarm_window_s", "prewarm_max_warm_ms",
    # #1124's key-by-key review demotes the model-lease pair and the tunnel keepalive: how long a
    # loaded model is held, how long an idle hold survives, and how often a tunnel says it is
    # alive are cadence constants, not knobs an operator reaches for when clients start getting
    # refused. The lease pair does not join `TUNING_DEFAULTS`: that is #303's census of keys whose
    # defaults are *researched* constants, a separate claim from where a control renders.
    "model_lease_s", "model_lease_idle_release_s", "keepalive_interval_s",
    # #413's benchmark job is the same kind of tuning: an operator presses *Benchmark* on a card, and
    # the size of the job it runs and the number of presses a machine may take are not first-week
    # knobs. The button needs no switch here — owner-or-admin and the idle-only rule are its switch.
    "benchmark_prompt_chars", "benchmark_output_tokens", "benchmark_max_runs_per_day",
    # Scoring internals: researched weights, and a wrong value quietly changes server selection.
    # Virtual models ignore them entirely, which is the other reason they are not first-week
    # knobs.
    "score_w_tps", "score_w_lat", "score_w_err", "score_w_load", "score_w_node",
    "node_fast_tps_threshold",
    # The residency planner is a shadow (#165 Phase 2b): it records what it would have protected
    # and never acts, so its pricing constants are internals. #1124 moved the card's three acting
    # controls — the global switch, the window and the minimum replies — to the top of the card,
    # because a rule that can make a caller wait is one an operator has to be able to see; what
    # demotes here is the measurement and the bounds it is priced in.
    "conv_shadow_enabled", "conv_residency_floor_chars",
    # #480's floor sets the size at which a hold starts to pay, read beside the window it gates
    # above; it is a calibration constant (the thrash report's sweep is the measurement that places
    # it), not a first-week knob.
    # #714's owner grace is the same kind of number as the grace above it — a tuned think-gap on
    # one population, not a first-week knob — and it is read beside the guest's, so it moves with it.
    "conv_residency_grace_s",
    "conv_residency_owner_grace_s",
    "conv_residency_deficit_turns", "conv_residency_hold_cap_s", "conv_prefill_ms_per_kchar",
    # #632's borrower cap sits beside the ceiling it lives inside: the two are read together to judge a
    # long hold (one says the wait could not be priced, the other says it was priced and bounded), and it
    # is a tuned bound on one population rather than a first-week knob. Leaving it out would also split
    # the residency card, whose blurb is the only thing explaining either number.
    "conv_residency_borrower_cap_s",
    # #439's enforcement arithmetic demotes with the rest of the pricing internals: the global
    # switch, the window and the minimum replies stay visible on the card (#1124), while the ratio
    # and the credit that shape an active hold's arithmetic sit below — and the per-server decision
    # lives on the server page, not on this card.
    "conv_residency_enforce_ratio", "conv_residency_credit_turns",
    # #344's eviction shadow is the same instrument on the same card, so it moves with it: a
    # kill switch for a planner that acts on nothing is not a first-week knob.
    "model_evict_shadow_enabled",
    # The #352 displacement shadow is the same kind of instrument: it records a counterfactual at the
    # dispatch boundary and acts on none of it, so its switch and its window are internals rather
    # than first-week knobs. Its card moves wholesale, blurb included, for the same reason as above.
    # #355's chain shadow joins them on the same card: it asks the chained-turn version of the same
    # counterfactual, records it, and moves nothing — and its answer is a precondition of any future
    # change to §6.8's hard route, not a knob anyone should reach for.
    "pin_flip_shadow_enabled", "pin_flip_cooldown_s", "chain_shadow_enabled",
    # #355's re-home is deliberately **not** here, the one control on this card that is not. The other
    # three record a counterfactual and change nothing; this one changes routing, and an operator who
    # decides their chains must not move needs to find the switch without opening anything — the same
    # reasoning that keeps #103's `warm_guard_enabled` on the default page. The card it sits on now
    # shows that one control on the page and keeps its three instruments inside Advanced.
    # #315's shared-backlog shadow is the same instrument on the queueing card: it computes what one
    # fleet-wide queue would have dispatched and dispatches nothing, so its kill switch is an internal
    # for a measurement, not a knob an operator needs in their first week. The queueing card keeps
    # its place on the default page — what demotes on it are the two measurement shadows below, not
    # an admission control.
    "backlog_shadow_enabled",
    # #475's start-vs-wait shadow joins it on the same card for the same reason: a kill switch on a
    # measurement is not a first-week knob. It defaults **on** so the count #475 asked for is being
    # collected by every deployment by default, and demoting the switch is what keeps an operator who
    # never asked about the trade from having to read about it.
    "warm_wait_shadow_enabled",
    # #381's rotation lease is the same instrument, and it is demoted for the same reason — a kill
    # switch on a shadow is not a first-week knob — with the one difference worth saying out loud: it
    # defaults **on**, where the residency and eviction shadows default off. The card it demotes from
    # is the Model Thrash Prevention one, so the measurement and the quiet period it measures stay on
    # one screen for anyone who opens advanced settings, and everyone else gets the measurement
    # without being asked.
    "lease_shadow_enabled",
    # #381's acting edge is demoted beside them, for the opposite reason from the two shadows above: it
    # ships **off**, so what an operator finds here is a decision rather than a kill switch — one that
    # moves a request into the queue of a machine the rotation cooldown would have passed over, on the
    # strength of two estimates. It belongs where somebody has to go looking for it.
    "warm_wait_enforce_enabled",
    # Conversation identity internals: the canonical-block size and the idle expiry of an
    # instrumented chain. `pin_ttl_s` and `conv_telemetry_enabled` stay visible.
    "conv_block_chars", "conv_ttl_s",
    # Admission details below the ones that answer "my users are getting 503s": family-affinity
    # wait and the disconnect poll rate. Queue depth, factor, timeout, rate limits and both
    # cancel-on-disconnect switches (#169's queued half, #322's dispatched half) stay on the
    # default page: they are what an operator reaches for when clients start getting refused.
    "family_affinity_max_wait_s", "client_disconnect_poll_s",
    # Failover's pause. Probe interval and failure threshold stay: those are the "why is my server
    # marked degraded" knobs. The tunnel keepalive demotes with #1124 — a cadence constant rather
    # than one of those knobs.
    "failover_backoff_s",
    # Engine wait times. Body-size limit and resumable-state TTL stay.
    # #432 adds the third: a non-streaming engine's answer is bounded by this window, so an
    # operator whose model is slow to finish a long answer finds it here beside its two siblings.
    "upstream_connect_timeout", "upstream_read_timeout", "tunnel_head_timeout_s",
    # The retention job's cadence. How long rows are kept is policy and stays visible.
    "retention_interval_s",
    # The same job's compaction cadence: a storage housekeeping interval, not something an operator
    # reaches for when clients start getting refused.
    "db_vacuum_interval_s",
    # The slow-response log threshold (#221): the key this tier started with (#236).
    "slow_response_log_ms",
    # The notification bus's cadence, storm guard and spike thresholds (#251's answer). The master
    # switch and the event switches stay on the Notifications card, and so do `notify_disabled_providers`
    # and `notify_servers`: those two say who gets told, which is setup rather than tuning.
    "notify_check_interval_s", "notify_rate_limit_per_min", "notify_spike_window_s",
    "notify_spike_factor", "notify_spike_min_rpm", "notify_spike_cooldown_s",
    "notify_gotify_priority",
})


# --------------------------------------------------------------------------- the settings reference
# `docs/settings.md` is the exhaustive record #108's answer requires: one row per `Settings` field,
# with the structure read from the registry and the meaning read from this catalogue. Only the
# meaning is prose, so the rest of a row is generated — a translated reference cannot mistype a
# default, invent a key, or claim a tier the code does not implement, and completeness is something
# a test can assert without reading the file (#303 comment 8096's shape).
#
# `tests/test_settings_reference.py` regenerates these tables and compares them with the file, so a
# settings field added without a catalogue entry, or a doc edited by hand, fails instead of drifting.
REFERENCE_MARKER = (
    "<!-- generated by settings_catalog.render_reference(): edit the catalogue, not these "
    "tables -->"
)
REFERENCE_END = "<!-- end of the generated reference -->"

_REFERENCE_HEADER = [
    "| Setting | Environment variable | Default | Where you change it | Notes | What it does |",
    "| --- | --- | --- | --- | --- | --- |",
]

# The dedicated cards' headings, as `settings.html` renders them. Duplicated wording is normally a
# drift risk, so `tests/test_settings_catalog.py` asserts each of these appears as an `<h2>` on the
# page: a card renamed in the template without renaming its title here fails that test rather than
# printing a card name no reader can find.
CARD_TITLES: dict[str, str] = {
    "branding": "Branding",
    "disclosure": "Vulnerability disclosure",
    "deployment": "Tunnel command & deployment",
    "account": "Account signup",
    "posture": "Security posture",
    "allowlist": "Client IP allow list",
    "notifications": "Notifications",
}


def default_text(key: str) -> str:
    """The default a fresh `Settings` carries for a field, as the reference prints it.

    Read from the declared field, never from the running instance: a generated document must say what
    the code defaults to, not what the machine that generated it happens to have in its environment.
    Secrets print `unset` for the same reason their values never do — the default of an empty string
    is "nothing configured", and printing it would only be noise.
    """
    field = Settings.model_fields[key]
    value = field.default
    if value is PydanticUndefined:
        # A field whose default comes from a factory. Every such field here is a list, so what the
        # reference prints is the empty list; the annotation is read rather than the factory called
        # because a generator that runs a pydantic callable would depend on that callable's
        # signature, and printing a default should depend on nothing.
        value = [] if get_origin(field.annotation) in (list, tuple) else None
    if value is None or value == "":
        return "unset"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, tuple)):
        return json.dumps(list(value))
    return str(value)


def card_of(key: str) -> str:
    """The Settings card a runtime key renders on, named as the page names it.

    A key claimed by no card lands in the page's "Other" fail-safe (#205), and saying so here is the
    point: the reference is where an ungrouped key shows up as the gap #236 says to close.
    """
    if key == "ip_allowlist":
        return CARD_TITLES["allowlist"]
    cards: tuple[tuple[str, Collection[str]], ...] = (
        ("branding", BRANDING_HELP), ("disclosure", DISCLOSURE_HELP),
        ("deployment", DEPLOYMENT_HELP), ("account", ACCOUNT_HELP),
        ("posture", POSTURE_HELP), ("notifications", NOTIFY_KEYS),
    )
    for name, card_keys in cards:
        if key in card_keys:
            return CARD_TITLES[name]
    for _name, title, _blurb, group_keys in ROUTING_GROUPS:
        if key in group_keys:
            return title
    return "Other"


def placement(key: str) -> str:
    """Where a key is actually changed — the answer the reference exists to give.

    #251's tier is named inside the cell because a demoted key is still runtime-editable and still
    env-settable; what it lost is a place at the top of its card. #1124 renders the tier per
    section — inside the named card's own collapsed Advanced — so the cell names the card and the
    section within it, and a reader looking for a control needs to know to open that card's
    Advanced rather than conclude the key is env-only.
    """
    if key in DERIVED_FLAGS:
        return "Derived at startup — nothing to set"
    if key not in RUNTIME_SETTINGS:
        return "Boot environment only"
    card = card_of(key)
    return (f"Settings page — {card} › Advanced" if key in ADVANCED_KEYS
            else f"Settings page — {card}")


def note_of(key: str) -> str:
    """The one qualifier a row needs beyond its tier, or an empty cell.

    `deliberate default` is the wording #303 chose for the 20 tuning keys: it says the number was
    chosen on purpose and stops there. Calling them "tuning" would invite moving them, which is the
    thing the guide deliberately does not do — several of these constants degrade routing when
    changed by someone following a guide that suggested changing them.
    """
    if key in DERIVED_FLAGS:
        return "startup state"
    if key in TUNING_DEFAULTS:
        return "deliberate default"
    return ""


def reference_rows() -> list[dict[str, str]]:
    """One row per `Settings` field, in registry order, with nothing hand-copied."""
    return [
        {
            "key": key,
            "env": env_var_name(key),
            "default": default_text(key),
            "where": placement(key),
            "note": note_of(key),
            "meaning": SETTING_MEANINGS[key],
        }
        for key in Settings.model_fields
    ]


def render_reference() -> str:
    """The two tables of `docs/settings.md`: runtime-editable first, then boot-only."""
    rows = reference_rows()
    runtime = [row for row in rows if row["key"] in RUNTIME_SETTINGS]
    boot = [row for row in rows if row["key"] not in RUNTIME_SETTINGS]

    def _table(entries: list[dict[str, str]]) -> list[str]:
        lines = list(_REFERENCE_HEADER)
        for row in entries:
            lines.append(
                f"| `{row['key']}` | `{row['env']}` | `{row['default']}` | {row['where']} | "
                f"{row['note'] or '—'} | {row['meaning']} |"
            )
        return lines

    lines = [REFERENCE_MARKER]
    lines.append(f"## Runtime-editable settings ({len(runtime)})")
    lines.append("")
    lines.extend(_table(runtime))
    lines.append("")
    lines.append(f"## Boot-only settings ({len(boot)})")
    lines.append("")
    lines.append(
        "Two of these rows are startup state rather than configuration, and say so in their Notes "
        "cell; the rest are read once, at boot."
    )
    lines.append("")
    lines.extend(_table(boot))
    lines.append("")
    lines.append(REFERENCE_END)
    return "\n".join(lines)
