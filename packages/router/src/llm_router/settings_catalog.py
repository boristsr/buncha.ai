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
what a key is in words. Everything structural a reference needs — the ``LLM_ROUTER_<FIELD>``
spelling, the default, whether a key is runtime-editable or boot-only — is derived from
``config.Settings`` and ``RUNTIME_SETTINGS`` instead of restated here, so a generated reference
cannot mistype a default or invent a key that does not exist.
"""
from __future__ import annotations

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

# Settings surfaced as a dedicated "Tunnel command & deployment" card, with help text.
# `allow_private_engine_urls` used to sit here: it is an admission question about what this router
# may dial, so #279 moved it to the Security posture card beside the other two posture keys.
DEPLOYMENT_HELP: dict[str, str] = {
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
POSTURE_HELP: dict[str, str] = {
    # The wording is #277's — the revocation half is this key's own story, not a caveat to repeat on
    # the other two posture tooltips, whose card prose already carries the posture rule.
    "allow_private_engine_urls": "Allow a direct-mode server's engine URL to point at a private or loopback address. On by default, because this router exists to dial your own engines. Turning it off is a revocation as well as a rule about what may be saved (#277): URLs already stored that aim at a private or loopback address leave routing at once, each one logged and notified, and none of them can be switched back on by hand while this is off. Turning it back on puts exactly those servers back and nothing else — a server you or its owner had switched off stays off, because putting a machine back is its owner's decision (#194). Addresses that are never a legitimate engine target, such as a cloud instance's metadata address, are refused either way.",
    "cookie_secure": "Mark session/CSRF cookies as Secure. Turn on when the router is served over HTTPS so cookies are never sent over plain HTTP.",
    "trust_forwarded_for": "Read the client address from the leftmost X-Forwarded-For header instead of the direct TCP peer. Enable only behind a trusted reverse proxy, or clients can forge it. The address this decides is what the client IP allow list and the sign-in and sign-up caps are keyed on.",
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
    "server_name": "Your instance name. Shown before the project name in the header and on the public landing page, so you can brand the server as your own. Leave blank to show just “LLM Router”.",
}

# Vulnerability disclosure (#281), its own card for the same reason branding has one: the field is a
# statement the instance makes in public, and the decision inside it — publish an address, or publish a
# URL to a form anybody can reach — is not a formatting choice. The card's prose carries that tradeoff
# once, so the tooltip below carries only what the save itself enforces.
DISCLOSURE_HELP: dict[str, str] = {
    "security_contact": "The contact line `/.well-known/security.txt` publishes, in the form RFC 8252 allows: `mailto:you@example.com`, or an `https://` URL for a disclosure form or page. Anything else is refused when you save it, and blank takes the file down to a 404. Runtime-editable because the person who reads a disclosure mailbox changes more often than the deployment does.",
}

# Routing & system settings (#76): a short description for each knob the routing cards own
# (`ROUTING_GROUPS` below). Surfaced in the settings table as a tooltip behind a small "?" badge,
# and printed as the meaning line in `docs/settings.md` (#303) — the same string, not a paraphrase.
ROUTING_HELP: dict[str, str] = {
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
    # card's `POSTURE_HELP` (#279), so their prose lives there now.
    # Failed-sign-in guard (#244): the panel is the control plane, so these four knobs are the
    # only thing between an attacker and a guessed password.
    "login_fail_threshold": "How many failed sign-ins against one username, inside the window below, start slowing further attempts down. Guessing names that are not accounts is counted the same way. A correct sign-in clears the count, so mistyping a password twice costs nothing.",
    "login_fail_window_s": "How far back failed sign-ins are counted. Older failures drop out of the window, so a penalty that has aged out simply disappears — this guard slows a guessing run and never becomes a permanent lockout.",
    "login_backoff_max_s": "The longest one sign-in attempt can be held. Past the threshold the delay grows by a second per extra failure up to this cap. 0 turns the delay off; the per-address cap below still applies. Never a lockout: the wait is what an attacker pays, and the account behind it stays usable.",
    "login_ip_limit_per_min": "Sign-in attempts accepted per minute from one source address, across all usernames. Charged before the password is checked, because that check — a database read plus a password-hash verification — is the work being bounded. A correct sign-in gets its token back, so an office behind one NAT or one proxy exit is never punished. Excess is answered 429 with Retry-After. 0 turns it off. The address follows `trust_forwarded_for`.",
    "signup_ip_limit_per_min": "Sign-up submissions accepted per minute from one source address (#290). Sign-up needs no credential and can create account rows or approval requests, so it is bounded per address rather than per username — no identity exists yet. Charged before the form is validated, because what a submission costs is a mail-server lookup, a uniqueness query and a password hash. A successful sign-up gets its token back, so several applicants behind one office exit are not punished; only refusals cost. Excess is answered 429 with Retry-After — a wait, not a lockout. 0 turns it off, and the address follows `trust_forwarded_for` like the sign-in cap.",
}

# Notification framework (#110): bus semantics and the traffic-spike heuristic.
NOTIFICATION_HELP: dict[str, str] = {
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
NOTIFY_TOGGLES: dict[str, str] = {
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
NOTIFY_SETUP: tuple[str, ...] = ("notify_disabled_providers", "notify_servers")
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
# numbers get a sub-heading and an explanation inside that card rather than floating among unrelated
# constants. Rendered first, because the Notifications card sits above the routing groups on the page.
NOTIFY_ADVANCED_GROUP: tuple[str, str, str, tuple[str, ...]] = (
    "notifications",
    "Notifications",
    "How often the notification bus runs, how many events it may send a minute, what the spike "
    "detector calls a spike, and how loud Gotify makes each event. The switches and the two "
    "provider fields stay on the Notifications card — this is the tuning only (#251).",
    NOTIFY_TUNING,
)
NOTIFY_KEYS = frozenset(NOTIFY_TOGGLES) | frozenset(NOTIFY_SETUP) | frozenset(NOTIFY_TUNING)

# The lookup table both readers use: every settings key that has wording, keyed by settings key.
# The Settings page reads it for a tooltip; `docs/settings.md` reads it for its meaning column
# (#303), which is the whole reason the dictionaries above live in this module rather than in
# `admin/web.py`.
SETTING_MEANINGS: dict[str, str] = {
    **ROUTING_HELP, **BRANDING_HELP, **DISCLOSURE_HELP, **DEPLOYMENT_HELP,
    **ACCOUNT_HELP, **POSTURE_HELP, **NOTIFICATION_HELP,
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
# #251 splits each group at `ADVANCED_KEYS` below: the keys left over keep the group's card on the
# default page, the demoted ones render inside one collapsed "Advanced" card, and a group whose
# every key is demoted moves there wholesale — heading and blurb included.
ROUTING_GROUPS: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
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
# `NOTIFY_ADVANCED_GROUP`, so a demoted key cannot fall through to the "Other" fail-safe
# (`tests/test_settings_advanced_tier.py` asserts both).
ADVANCED_KEYS: frozenset[str] = frozenset({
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
