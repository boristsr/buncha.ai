"""Application settings (pydantic-settings): environment variables + optional data/config.yaml seed."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .i18n import validate_locale

# The project repository linked from the public landing page. This is a fixed, source-level
# constant — deliberately NOT a Settings field, so a running instance cannot change it via env
# (BUNCHA_AI_REPO_URL), the Settings UI, or the config API. It describes the codebase, not a
# deployment. A fork repoints it by editing this constant (or the landing template) in source;
# blanking it hides the landing-page link.
REPO_URL = "https://github.com/boristsr/buncha.ai"

# Env prefix every ``Settings`` field reads from (``BUNCHA_AI_PORT``, …). Kept as a constant so
# the Settings page can show an operator the variable name behind a control (#205) without
# hard-coding the prefix a second time.
ENV_PREFIX = "BUNCHA_AI_"

# The SQLite filename. `DB_NAME` is the single place the filename is written: `Settings.database_url`
# and `restore_preflight.DB_NAME` both read it, so the file the app opens and the file the restore check
# names cannot disagree. #580 renamed it from `llm_router.db` and shipped a one-boot move for existing
# deployments; #584 deleted the move and the name it read once #581's swap had proven the live
# deployments renamed — `tests/test_database_file_move.py` keeps a leftover move a red test.
DB_NAME = "buncha_ai.db"


# --------------------------------------------------------------------------- deletion vault (#293)
# The hard ceiling on how long a deleted account's identity may stay readable, enforced in code rather
# than left to the setting. GDPR prescribes no period — Article 5(1)(e) asks for one that is
# documented, purpose-driven and actually enforced — and the security-processing basis (Recital 49)
# supports a short window, not an open one. 90 days is the CCTV-class upper bound regulators treat as
# reasonable without an incident-specific justification, so it is the most an operator may choose, and
# the runtime write refuses beyond it in words rather than as an arithmetic bound.
#
# It lives here rather than in `settings_runtime` because three readers need the same number and one of
# them is a boot value: the runtime write's bound, the purge's cutoff (an environment value above the
# ceiling must not make the purge wait longer), and the vault's own refusal.
PII_RETENTION_CEILING_DAYS = 90


def pii_retention_days(settings: Any | None = None) -> int:
    """The retention window in force, clamped to the ceiling, with `0` meaning "vault disabled".

    Read live rather than cached: the window is runtime-editable, and the purge, the vault's write and
    the status route all have to agree on the same number in the same request — so the argument is
    optional and defaults to the live settings object, which is what every caller wants. The clamp is
    the point — `BUNCHA_AI_DELETED_ACCOUNT_PII_RETENTION_DAYS=365` is a value the runtime write
    refuses but the environment can still carry, and an unclamped purge would obey it.
    """
    settings = settings or get_settings()
    return min(max(int(getattr(settings, "deleted_account_pii_retention_days", 0)), 0),
               PII_RETENTION_CEILING_DAYS)


# --------------------------------------------------------------------------- disclosure contact (#281)
def normalize_security_contact(value: str) -> str:
    """Validate and trim a vulnerability-disclosure contact, or return ``""`` for "publish nothing".

    Blank is legal and is the default: `/.well-known/security.txt` then answers 404. A stated contact
    has to be something a reporter can actually use, which is what RFC 8252 says a `Contact:` line
    carries — a `mailto:` address or an HTTPS URI — so `"security at example"` is refused rather than
    published as a line nobody can act on. `http://` is refused too, and not for tidiness: a
    disclosure form over plain HTTP carries the report — often a working proof of an unpatched flaw —
    across the network unencrypted, and this router's own #284 warning calls that transport out.

    Both write paths raise `ValueError` here rather than each inventing a rule: pydantic's validator
    below, so a bad `BUNCHA_AI_SECURITY_CONTACT` refuses the boot and names the key, and
    `settings_runtime._coerce` for the Settings page and `PUT /admin/api/v1/settings`, where the same
    refusal is one row in the response instead of a broken startup.
    """
    contact = (value or "").strip()
    if not contact:
        return ""
    lowered = contact.lower()
    if lowered.startswith("mailto:"):
        address = contact[len("mailto:"):].strip()
        if not address or "@" not in address or any(ch.isspace() for ch in address):
            raise ValueError("security_contact: a mailto: contact must be one address, "
                             f"got {contact!r}")
        return f"mailto:{address}"
    if lowered.startswith("http://"):
        raise ValueError("security_contact: a contact URL must be https:// — a disclosure form on "
                         "plain HTTP sends the report unencrypted")
    if lowered.startswith("https://"):
        target = contact[len("https://"):].strip()
        host = target.split("/", 1)[0].split("?", 1)[0].split(":", 1)[0]
        # A loopback host is refused rather than published: the file is read by somebody on another
        # machine, so `https://localhost:8080/report` is a contact nobody can follow. An internal name
        # is allowed, because an operator on a LAN or an intranet may genuinely mean it.
        if not host or host.lower() in ("localhost", "127.0.0.1", "0.0.0.0", "::1"):
            raise ValueError(f"security_contact: {contact!r} names a host only this machine can reach, "
                             "which is not a contact a reporter can use")
        return f"https://{target}"
    raise ValueError(f'security_contact: expected "mailto:…" or "https://…", got {contact!r}')


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix=ENV_PREFIX,
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "buncha.ai"
    log_level: str = "INFO"

    # Storage
    data_dir: Path = Path("./data")

    # Server
    # Empty binds both address families — IPv4 and IPv6 — on two sockets (#365). The two non-empty
    # wildcards are single-family: `0.0.0.0` answers IPv4 only, and `::` answers IPv6 only, because
    # asyncio sets `IPV6_V6ONLY` on every IPv6 server socket it creates whatever the kernel default is.
    # uvicorn therefore prints `Uvicorn running on http://:8000` for the default, which is the
    # wildcard rather than a typo. Measured table: `docs/deployment.md` §2.
    host: str = ""
    port: int = 8000
    # Public base URL used to build the generated tunnel command (wss://…/tunnel).
    # e.g. https://router.example.com  →  wss://router.example.com/tunnel
    public_url: str | None = None
    # Image reference baked into the generated tunnel `docker run` command.
    #
    # It has to name a registry this project publishes to. The previous default,
    # `example-owner/llm-router-agent:latest`, was a **Docker Hub** reference — a reference with no host is
    # Docker Hub — and Docker Hub rejects that namespace as written, because namespaces are lowercase;
    # the lowercase form was never published either. So every generated command failed its `docker pull`,
    # and it read as the inference host's networking problem rather than as a reference that could not
    # have existed (#418).
    #
    # `latest`, not a pinned version, by the maintainer's decision: a server owner is not going to
    # maintain version hygiene against somebody else's router, and a stale pin fails silently while a
    # moving tag fails in front of whoever upgrades. Both costs are named here so nobody rediscovers
    # them: the agent can then be newer than the router that minted the command, so the tunnel protocol
    # has to stay backward-compatible across that gap, and "which build is that GPU box running" is no
    # longer answerable from the command alone. Both are recoverable by setting this setting — it is
    # runtime-editable, so pinning one deployment needs no redeploy.
    tunnel_image: str = "ghcr.io/boristsr/buncha-ai-tunnel:latest"
    # Container name used in the generated tunnel command (docker run --name …).
    #
    # Both of these defaults carry the product name (#582). What that does *not* touch is worth saying,
    # because it is the question an operator asks first: the name is only ever written into the command
    # somebody pastes, so a container started from the previous spelling keeps running with its tunnel
    # and its token intact — nothing on the router's side looks a container name up. Re-creating that
    # server from the panel is what moves it onto the new one, and the command it shows you is the new
    # spelling from the moment this default changes.
    #
    # #941 renamed the two keys (`agent_image`, `agent_container_name`) as well as their values, and
    # ruled the rename a hard cutover rather than a fold: the software is not launched and one instance
    # exists. So the startup fold #478 and #668 established for a renamed key is deliberately absent —
    # and the consequence is bounded by `_read_rows()`, which reads a stored row only when its key is a
    # live runtime setting or a named retirement. A row left under the old name is therefore inert rather
    # than fatal: the box boots on the default below, `PUT /settings` refuses the old name as an unknown
    # setting, and the stale row is deleted with the one line in `docs/deployment.md` §2.
    tunnel_container_name: str = "buncha-ai-tunnel"
    # #1039: hardening resource limits stamped into every generated tunnel command (`-m` / `--cpus`).
    tunnel_memory_limit: str = "1g"
    tunnel_cpus: str = "1.0"

    # Branding (#45): shown on the public landing page and in the header. ``server_name`` is
    # displayed before the project name so an operator can brand the instance as their own;
    # blank shows just "buncha.ai". It is runtime-editable on the Settings page. The project
    # repository link is the fixed ``REPO_URL`` constant above (not a setting), so an instance
    # cannot repoint it — a fork edits the constant in source.
    server_name: str = ""

    # Default UI language (#353): the locale an account with no stored preference gets, and the one an
    # anonymous visitor gets, since the Profile page's preference only exists once there is an account.
    # `i18n.SUPPORTED_LOCALES` is the vocabulary — a value outside it has no message catalog, so both
    # write paths refuse it (`i18n.validate_locale`) rather than store a locale that renders English
    # anyway. English stays the default: it is the source language of every catalog in the repo.
    ui_locale: str = "en"

    # Vulnerability-disclosure contact (#281): published verbatim at `/.well-known/security.txt`, the
    # path security scanners and RFC 8252 look for. Blank is the default and means the router publishes
    # nothing — the path answers 404, which is the honest answer for a deployment with no stated
    # contact. Anything else must be `mailto:…` or `https://…`: `normalize_security_contact` says why,
    # and both write paths (env/config.yaml here, the Settings page and the config API through
    # `settings_runtime._coerce`) refuse the same way.
    security_contact: str = ""

    # Upstream proxy timeouts (§7).
    upstream_connect_timeout: float = 5.0
    upstream_read_timeout: float = 300.0
    # How long a tunneled request waits for its engine's status line and headers (#432). This is
    # a separate number because an engine that answers a non-streaming request in one piece sends
    # nothing at all — not even headers — until the whole completion exists, so this window and
    # not `upstream_read_timeout` is what bounds how long such an answer may take. It was 30 s and
    # could not be moved: at ~66 tok/s that capped a non-streamed answer near 2,000 tokens, and
    # every request past the line was recorded as a `transport_error` against a healthy, warm,
    # resident model. It follows `upstream_read_timeout` so a tunneled server is never held to a
    # stricter ceiling than a direct one dialling the same engine. Neither failure mode waits the
    # whole window out: a link that is gone surfaces as `ConnectionError` from the registry's own
    # heartbeat, and a caller who walks away is noticed at `client_disconnect_poll_s` (#322).
    tunnel_head_timeout_s: float = 300.0
    # Request body cap (§7). Checked against Content-Length before the body is buffered,
    # so an oversized request is rejected with 413 instead of being read into memory.
    # Tunneled servers need headroom: the body crosses the WebSocket in 4 MB frames, so
    # this limit, not the 16 MB frame cap, is what bounds a request.
    max_request_body_bytes: int = 64 * 1024 * 1024
    # A tighter bound for traffic that arrives with no credential (#208). The public door is the
    # only surface with no account behind it, and its abuse control is a per-address rate bucket
    # (#212), which limits how *often* a client asks and never how much each ask costs. This is the
    # size half of that. It applies only to a request admitted as anonymous under
    # `allow_anonymous_access`, and only as the smaller of the two: raising it above
    # `max_request_body_bytes` loosens nothing, because the cap above still binds. The default
    # bounds something on purpose — 1 MB is roughly a quarter of a million characters of prompt,
    # far past any context window — so a keyless caller cannot make the router buffer an image or
    # an audio upload it has no credential to authorize.
    anonymous_max_request_body_bytes: int = 1 * 1024 * 1024
    # Response body cap (§7, #266): the ceiling on an answer the router **buffers**. Every engine
    # answer is relayed byte-for-byte, and the streaming doors hand the client chunks as they arrive,
    # so nothing on those paths accumulates. What does accumulate is a read the router takes to hold
    # an answer — a non-streaming request, an upstream 5xx whose body may be relayed after failover,
    # an upstream rejection, a cold-model answer — and #106's pass measured 48 MB of an engine's
    # choosing costing the router +50 MB RSS, with no setting to say no. Same size as the request cap,
    # deliberately: an operator who configures nothing gets a ceiling that mirrors the one they
    # already have on the other direction, and one number to reason about. Boot-only — unlike the
    # request cap, which is runtime-editable because tightening it under load is safe. Raising this
    # one means holding more of an engine's answer in RAM, which is a deployment decision, and
    # lowering it can refuse an answer an in-flight request is already waiting for. Refused
    # with `502 response_too_large` rather than truncated: half an answer the caller cannot verify is
    # worse than a refusal that says what happened.
    max_response_body_bytes: int = 64 * 1024 * 1024
    # Upstream-key drain cadence (#247): how often the background pass rewrites stored engine
    # credentials onto the active engine key. Boot-only — the loop reads it once at startup, and
    # the Settings page's "re-encrypt now" action does not wait for it.
    engine_key_migrate_interval_s: int = 30

    # Security — two secrets, each doing exactly one job (#247). Before this ticket one secret
    # signed browser sessions *and* encrypted every server's upstream API key, so rotating it was
    # two incidents at once and neither failure said which one had happened.
    # `session_secret` signs the session, CSRF and flash cookies: rotating it logs every browser
    # out and invalidates CSRF tokens, nothing else.
    # `engine_secret` encrypts each server's upstream API key at rest: rotating it means running
    # the re-encrypt action (see engine_keys.py), not signing anyone out.
    # Generate either with: python -c "import secrets; print(secrets.token_urlsafe(48))"
    session_secret: str = Field(default="", repr=False)
    engine_secret: str = Field(default="", repr=False)
    # Previous engine secrets, still accepted for decryption so a rotation can be finished safely
    # (env: a JSON list, same shape as ip_allowlist). Keep an entry until the re-encrypt counts on
    # the Settings page show zero rows on that key id — dropping a key that still has rows on it
    # makes those servers' engine calls fail.
    engine_secret_previous: list[str] = Field(default_factory=list, repr=False)
    # Encrypts the deletion vault (#293): the identity a deleted account's erasure destroys, kept for
    # the retention window. Deliberately its own secret rather than `engine_secret`: vault rows are
    # personal data, and coupling them to a credential-rotation drain would mean a secret rotation
    # silently moves PII onto a key that drain does not re-encrypt. Boot-only, like the other two.
    # Unset means no vault: an erasure then anonymizes immediately, with no investigation trail — the
    # safe failure is losing the trail, not storing PII in plaintext.
    # Generate with: python -c "import secrets; print(secrets.token_urlsafe(48))"
    pii_secret: str = Field(default="", repr=False)
    # Retired name (#247): `BUNCHA_AI_SECRET_KEY` used to be the single secret. It is still read
    # so an upgrade does not silently drop a deployment's secret — get_settings() folds it into
    # `session_secret` and says so in the log. Nothing else reads it, and it is not a runtime setting.
    secret_key: str = Field(default="", repr=False)
    # Set True when served behind TLS (Coolify/Traefik or the nginx TLS profile)
    # so session/CSRF cookies are marked Secure.
    cookie_secure: bool = False
    # Set at runtime when no session_secret was configured (dev only).
    session_secret_is_ephemeral: bool = False
    # Set at runtime when the retired `secret_key` / BUNCHA_AI_SECRET_KEY supplied the session
    # secret (#247): startup logs the rename, so a deployment that has not moved to the new
    # variable name is told rather than silently migrated.
    session_secret_from_legacy_name: bool = False
    # Sign every browser out at startup (#247): set this to any new value after a `session_secret`
    # rotation and the epoch stored in the database is bumped, which invalidates every cookie a
    # browser is holding even though it is still signed by a key this process accepts. Changing the
    # value on a later boot bumps the epoch again; leaving it alone changes nothing. Client keys,
    # admin API tokens and tunnel agents are unaffected — they are not sessions.
    session_epoch: str = Field(default="", repr=False)

    # Direct-mode SSRF guard (§11). This is a self-hosted router that dials your own
    # engines, so private / loopback / link-local engine URLs are permitted by default.
    # Set False to harden a hostile-admin / multi-tenant deployment: then direct-mode
    # engine URLs may not resolve to any private or loopback address. The cloud-metadata
    # address (169.254.169.254) and other link-local / unspecified / multicast ranges are
    # blocked regardless of this flag.
    allow_private_engine_urls: bool = True

    # Client IP allow list (§11): empty (the default) accepts connections from any client
    # address. Each entry is a single address (IPv4/IPv6) or a CIDR range, e.g.
    # "203.0.113.7" or "192.168.0.0/16". Enforced on every /v1 request; a disallowed
    # address gets 403. The admin panel is deliberately NOT gated so a bad list cannot
    # lock an operator out of the page that fixes it.
    ip_allowlist: list[str] = []
    # Which front proxies this router believes (#443). `X-Forwarded-For` is read only when the
    # TCP peer that accepted the connection is one of these addresses, and then the chain is
    # read from the right: the entry a client typed is never the answer. Empty (the default)
    # trusts no header at all, so the client address is the direct peer — which a client cannot
    # forge. Every address-based control reads the one resolved value: the `/v1` IP allow list,
    # the sign-in and sign-up caps, the unauthenticated limiter, and the request log's address.
    # Entries are the same shape as `ip_allowlist`: an address or a CIDR range.
    trusted_proxy_cidrs: list[str] = []

    # CORS allowed origins (#118): the knob the #117 review left open. Empty (the default)
    # mounts no CORS middleware at all — the deny-all posture docs/api.md §9 documents: no
    # Access-Control-* header on any surface, cross-origin browser reads impossible. A JSON
    # list (env or .env file, same shape as ip_allowlist) mounts CORSMiddleware at app build
    # and grants exactly those origins: the proxy method set (GET/POST/PUT/PATCH/DELETE) with
    # the API's real request headers (Authorization / Content-Type / X-Priority). Grants never
    # include credentials: admin cookie auth is same-origin by design and a cross-origin
    # cookie grant would let an allowlisted page read the operator's session; /v1 auth is the
    # bearer key. Boot-only by nature (middleware is assembled with the app), so it is
    # deliberately absent from the runtime-settings whitelist.
    cors_allow_origins: list[str] = []

    # Account signup (§10.4). When True, visitors may submit a signup request with no
    # invite code; it lands as a pending request an admin approves on the Users page.
    # When False, signup requires a valid invite code, which pre-approves the account
    # (created immediately, valid for one sign-up). Either way an admin controls access.
    allow_public_signup: bool = True

    # Signup auto-approval (#39). When True, a public signup (no invite code) creates an ACTIVE
    # account immediately instead of a PendingSignup an admin must approve. Default False so
    # admin approval stays required unless an operator deliberately opts in. Only affects the
    # no-code public-signup path; invite codes always pre-approve, and closing public signup
    # (allow_public_signup=False) still gates everything behind an invite.
    signup_auto_approve: bool = False

    # Email deliverability check (§10.4 signup). When True (default), a signup email's
    # domain must resolve to a mail server — an MX record, or (per RFC 5321 §5) a
    # globally-routable A/AAAA fallback. Null-MX domains, NXDOMAIN, and domains with no
    # MX/A/AAAA are rejected. The check fails *open* on transient DNS errors (timeout /
    # all nameservers failed) so a resolver outage never blocks a genuine signup. Set
    # False to validate syntax only — e.g. an offline deploy with no DNS.
    email_check_deliverability: bool = True

    # First-boot bootstrap admin (optional; also seedable via data/config.yaml)
    bootstrap_admin_username: str | None = None
    bootstrap_admin_password: str | None = Field(default=None, repr=False)
    # When neither env nor config.yaml supplies a bootstrap password, one is generated.
    # Print it once to the console (never into the structured JSON logs) so the operator
    # can log in. Set False to suppress it entirely (headless deploys should seed instead).
    bootstrap_print_password: bool = True

    # Failed-sign-in guard on the admin panel (#244). The panel is the control plane: one guessed
    # password buys server registration, engine credentials and every shared model, and nothing
    # used to limit attempts on it — the router's only limiter was the per-client-key bucket on
    # /v1, unreachable before a key is valid. `login_fail_threshold` failures against one username
    # inside `login_fail_window_s` make every further attempt wait first: one second at the
    # threshold, then **doubling** per extra failure, capped at `login_backoff_max_s` (3, 1 s; 4,
    # 2 s; 5, 4 s; … 9 and beyond, 60 s). The threshold ships at 3 rather than 10 so a dictionary
    # run pays before it gets far, and exponential growth is safe precisely because the penalty is
    # a wait and not a ban: it ages out with the window, a correct sign-in clears the username, and
    # an attacker must not be able to lock the real operator out of the panel. An admin can clear a
    # username from the Users page. `login_ip_limit_per_min` is a coarse per-address cap on top,
    # generous by default so a shared office exit behind one NAT is never punished. Both read the
    # client address through `net.client_ip`, so both follow `trusted_proxy_cidrs` (#443). Their state is
    # process-local, so a multi-worker deployment multiplies the attempt budget — see
    # `docs/deployment.md`, which keeps the service at one replica.
    login_fail_threshold: int = 3
    login_fail_window_s: int = 900
    login_backoff_max_s: int = 60
    login_ip_limit_per_min: int = 60

    # Sign-up throttle (#290), the router's other unauthenticated write path. Sign-up needs no
    # credential and can create account rows or approval requests, so the bound is on the source
    # address rather than a username — no identity exists yet. It reuses the login guard's token
    # bucket in `admin/login_guard.py` with its own figure, because the two surfaces want different
    # rates: 60/min is right for a person signing in repeatedly and far too loose for one human
    # applying. A successful sign-up refunds the token, so several genuine applicants behind one
    # office exit are not punished; only refusals cost. Past the cap the form is answered 429 with
    # `Retry-After` — a wait, not a lockout, like #244. 0 turns it off. Process-local like the
    # login guard, so `docs/deployment.md` keeps the service at one replica.
    signup_ip_limit_per_min: int = 6
    # The same throttle's second half (#452): a budget for the whole deployment, because a per-address
    # figure is worth one request per second to anyone who can change source address. The form answers
    # which username or email already exists (#452's ruling keeps that answer deliberately — on a
    # deployment that approves accounts by hand a stranger cannot reach an active account with it), so
    # the reach of that oracle is what this bounds: `signup_global_limit_per_min` accepted submissions
    # per minute across every address together, then each further submission answered 429 only after a
    # delay that **doubles** per over-budget attempt, capped at `signup_backoff_max_s`. Source rotation
    # buys nothing here precisely because nothing is keyed on the address. 0 on either figure turns that
    # half off. Read per request; process-local, like the rest of the guard.
    signup_global_limit_per_min: int = 30
    signup_backoff_max_s: int = 60

    # The identify door's bound (#793's ruling, 2026-12-14): the lookup answers a key's name from a
    # value the caller already holds, so it is bounded per **account** rather than per address, and
    # it follows the failed-sign-in guard's pattern — charged before the lookup (the hash and the
    # indexed read are the work being bounded), refunded when the value matches one of the caller's
    # own keys, so only misses cost. A miss is also what a fishing run produces, and the cap is for
    # that; every miss answers the same "No such key.", so the bound cannot be turned into a way to
    # tell a known key from an unknown one. Excess is answered 429 with `Retry-After` — a wait, not
    # a lockout. 0 turns it off. Process-local like the rest of the guard.
    key_identify_limit_per_min: int = 10

    # The password re-verification doors' bound (#954). Three routes ask a signed-in account for its
    # current password again — change it, erase the account, and the same erase over REST — and until
    # this ticket none of them was bounded: `login_ip_limit_per_min` and the username backoff live on
    # `/login` only, so a stolen session cookie or admin token could loop password guesses at Argon2
    # speed — one verify is about 44 ms and at most three run at once (#398), roughly sixty a second.
    # A success buys access to nothing new (the caller is already authenticated), but a match on
    # `/profile/password` sets a *new* password the attacker chose, and a match on either delete door
    # erases the account for good, so the work in front of them is bounded like the others. Same shape
    # as #793's identify cap: keyed per account rather than per address because the door is
    # authenticated, charged before the hash comparison because that comparison is the cost, refunded
    # on a match so only failures spend — which is what a guessing run produces. Excess is refused,
    # not delayed: 429 + `Retry-After` over REST, the same sentence as a flash on the page. 0 turns it
    # off. Process-local like the rest of the guard.
    password_verify_limit_per_min: int = 5

    # Routing defaults (configurable at runtime via Settings table — §6.2)
    queue_global_depth: int = 256
    # SPEC-R1 (ruled 2026-11-27, #393 comment 14939) retired `queue_per_server_factor`: the
    # per-machine waiting cap (`factor x max_concurrent` -> `503 queue_full`) stopped making sense
    # once one queue feeds the machines (#497), where a waiter is no longer *this machine's* waiter.
    # A deployment that saved a value under the old name gets it read at boot, told out loud as
    # `setting_retired`, and dropped — `settings_runtime.py`, the way #494 treats
    # `fleet_wide_queue_enabled`. The bound that replaces it for exposure is `queue_per_key_depth`
    # below; what remains open is the per-model bound, which is **#641**. #641 is not built, and its
    # first half is not a gate: `scripts/queue_guard.py`'s SPEC-R1 check now reports how much of a
    # window's depth refusals one asked-for model took, and the deepest crowd #446 ever priced for one
    # (machine, model) pair, so the number exists before anyone argues about bounding it. What #641
    # still waits on is the ruling — whether an admission bound belongs there at all, and whether it
    # counts a model fleet-wide or a model on one machine, which is the unit #473 measures and the unit
    # this retirement explicitly rejected as a cap. Nothing below the sentence changes routing.
    #
    # #342, approved 2026-11-18: a bound on **how many requests one key may have waiting at once**. It is
    # not a rate limit — it bounds how much *line* one caller occupies, never how often they may ask, so a
    # key inside the bound is never refused for being fast, and general rate limiting stays out of scope
    # (#324's rejection is untouched). With #409's 600 s wait ceiling a client can make the router hold a
    # large number of open connections for it; #338 measured what one unbounded key does with that
    # (140,275 refusals in an hour against a machine that could not serve any of them), which is why
    # #393's increment 1 lists this beside the fleet depth as the thing that now limits exposure.
    # 8, the maintainer's number (2026-11-27), chosen to match `realtime_max_sessions_per_key`: one
    # credential may hold eight of a 256-slot line, which is far above what an ordinary client queues and
    # far below what #338's hammering key did. `0` turns the bound off for every key, and a single key
    # that legitimately needs more gets its own exception rather than the feature being switched off.
    queue_per_key_depth: int = 8
    # 600, not 60 (#409): the maintainer's ruling on #382 is that **the client owns its own timeout** —
    # a request may legitimately last minutes because self-hosted models are slow, so deep queuing is
    # the product and this key is only the backstop that catches a wait which will never end. Under the
    # old 60 s the router enforced a patience it has been told is wrong. `queue_global_depth` is what
    # actually limits held connections, so the depth cap, not this timeout, protects the router.
    queue_wait_timeout_s: float = 600.0
    # #616 option A (maintainer's ruling of 2026-12-13, comment 23139): **one ceiling on the whole life of
    # a request** — its queue wait and every engine attempt together — rather than the two halves each
    # being unbounded relative to the other. The shape this closes is the ticket's own arithmetic, not a
    # hypothesis: `queue_wait_timeout_s` (600 s since #409) plus `tunnel_head_timeout_s` (300 s since
    # #432) plus #104's failover pause plus a second head wait is ≈ 20 minutes for one request, with
    # nothing in the build bounding the sum. This is that bound, and it is #382's ruling (comment 13367)
    # made honest: the client owns its own timeout, and the router's cap is the deliberately absurd
    # backstop for a wait that will never end — the order of an hour, not 2-3 minutes.
    #
    # It cuts the **sum**, never the failover: while any of this ceiling remains, a request still walks
    # every candidate it may use, because the next machine may hold the model warm and answer in seconds.
    # A candidate is passed over only once the ceiling is spent, and then the answer is
    # `504 request_timeout` — named apart from `upstream_timeout`, because the router ended this wait and
    # no machine failed (#613's classification question is untouched).
    #
    # What it bounds is *waiting*, so an answer an engine has already begun is never truncated: a
    # generation that starts at second 3,599 finishes. Cutting a stream mid-answer is #432's structural
    # half — out of this ruling, and its usage accounting is why.
    request_timeout_s: float = 3600.0
    # #513 (SPEC-F4's ruled half, maintainer 2026-11-29): when the fleet's queue is at
    # `queue_global_depth`, does an arrival that **strictly outranks** the lowest-ranked waiter in its
    # line take that waiter's place? On, the weakest waiter goes back to the tail and keeps waiting — it
    # is never refused for somebody else's priority, and its patience clock is not restarted, so a
    # permanently-low-rank caller still ends in the same visible `504 queue_timeout`. Off restores the
    # flat refusal: the bound ignores rank entirely, as it did until #513. On by default because the
    # ruling is that the refusal path *becomes* rank-ordered — SPEC-F4's complaint was that under load
    # the wrong request got the refusal, and a default of off would leave that contradiction shipped.
    # The bound's hardness moves with it: on, `queue_global_depth` bounds how many waiters an arrival may
    # join without outranking one, so the live depth can sit above the cap by the number of waiters
    # currently displaced (#342's per-key depth and patience are what keep that population finite). This
    # is an acting control, not a knob with a researched value, so it stays on the Settings card rather
    # than in the Advanced tier, beside `queue_global_depth` itself.
    queue_displacement_enabled: bool = True
    # SPEC-P1's queue ladder replaced both orders #393's `fleet_wide_queue_enabled` switch chose
    # between, so the switch is retired: `routing/scheduler.py::_ladder_order` states the one order, and
    # `settings_runtime.py` reads and drops a stored row on the old name the way #478's does.
    # Family affinity on single-model servers (#154): how long a drained single-model
    # server may keep preferring the model family (chat vs embedding, …) it just served
    # before plain global queue order wins again. 0 disables the preference. Must stay
    # below queue_wait_timeout_s so preferred-over waiters never starve past their 504.
    family_affinity_max_wait_s: float = 30.0
    # Cancel-on-disconnect while queued (#169): a queued request races its ASGI disconnect —
    # when the client vanishes before a slot is granted, the queue entry is dropped at once
    # (499 `client_cancelled`, no engine attempt) so queue capacity and warm-up effort go to
    # connected clients. The poll runs only while queued.
    cancel_queued_on_disconnect: bool = True
    # Cancel-on-disconnect while dispatched (#322): the same poll continues over a non-streaming
    # attempt, so a caller that hangs up stops holding its slot and its engine's time. The attempt
    # is closed (`resp.aclose()` then `client.aclose()` — which is what carries the cancel to a
    # tunnel agent) and its slot goes back before anything is recorded, the walk stops, and nothing
    # penalizes the server: a caller leaving is not an engine fault. Streaming is untouched — the
    # response task is already cancelled by the ASGI server and its `finally` closes the upstream.
    cancel_inflight_on_disconnect: bool = True
    client_disconnect_poll_s: float = 0.25
    pin_ttl_s: int = 600
    # Virtual-model stickiness (#82): how long a server's "last used model" signal stays fresh. A
    # virtual profile prefers that model (known to be resident there) over a pool model that may have
    # since unloaded, falling back to normal selection once the signal ages out.
    last_used_model_ttl_s: int = 300
    # Conversation identity telemetry (#165 Phase 1): fingerprints each chat request's message
    # chain and logs which conversation it continues. Pure instrument — dispatch never reads it,
    # so switching it off leaves routing byte-identical to before #165.
    conv_telemetry_enabled: bool = True
    conv_block_chars: int = 4096  # prefix-block granularity, in canonicalized message characters
    conv_ttl_s: int = 1800  # idle window before a returning conversation re-identifies
    # Residency scheduling shadow (#165 Phase 2b): the planner evaluates a residency window at
    # dispatch and records the counterfactual on the log row, but never holds, reorders, or delays
    # anything. Off by default, so routing stays exactly today's fair interleaving; on, the shadow
    # columns fill and `thrash_report` gains the counterfactual-vs-observed verdict that decides
    # whether Phase 3's enforcement is worth turning on, server by server.
    conv_shadow_enabled: bool = False
    conv_residency_floor_chars: int = 32_768  # residency floor: below it, re-prefilling is cheap
    # #441 changed what this number governs on the acting path. It was #165's *base* horizon, inflated
    # by the resident's turn cost; on a live fleet that made every hold a ceiling hold. It is now the
    # absolute run of ownership: how long one conversation may keep a pair in an unbroken run before it
    # yields, measured from when it took the pair. #165's base-plus-turns horizon still shapes the
    # shadow and #344's eviction window, which keep the original arithmetic for comparability.
    # Since #664 the yield rule is an AND: a run ends when this clock has run **and** the floor below has
    # been reached, never before, and nothing else shortens it — not a turn count, and not a queue.
    conv_residency_window_s: int = 60
    # The reply half of the yield rule (#480): the fewest replies a run is given before the clock may
    # take the pair away. #480 ruled it as the lesser of two bounds — *"8 replies or 60 seconds,
    # whichever first, and never before 3 replies"* — and #664 removed the upper reply bound
    # (`conv_residency_slice_replies`, now a retired name) and made the two remaining conditions AND.
    #
    # Renamed from `conv_residency_slice_floor_replies` by #668, and the old name is still read (its
    # field is below this one). The maintainer's ruling is that a name has to say what the knob
    # enforces, and "slice floor" lost its referent when #664 retired the slice's other half;
    # `conv_residency_floor_replies` was rejected because `conv_residency_floor_chars` already owns
    # "floor" for a different job, and two floors meet a Settings reader.
    #
    # The maintainer's ruling of #664: *"no, regardless of waiters, a residency should end when 60
    # seconds AND 3 replies have been met... if you can get 20 replies in 60 seconds, good for you. You
    # still got the 60 seconds. The point is to limit prefilling, while not starving other agents."* So
    # this is only a minimum, never a ceiling on how many replies a run may have. #480's evidence for it
    # stands on its own — 24 h of `scripts/queue_guard.py` (24 h to 2026-11-26 07:31 UTC) found **291**
    # runs that passed 60 s without reaching 3 replies, and on the slowest pair a reply is 144 s at p95,
    # so one exchange there *is* a fair run. Turns are counted when they reach the engine, served or
    # not: a failed attempt still used the engine and the warm prefix, and a run that answered nobody is
    # defending nothing.
    conv_residency_min_replies: int = 3
    # Retired name of `conv_residency_min_replies` (#668). Still read, so a value an operator saved
    # before the rename keeps its meaning instead of silently becoming 3: `get_settings` folds it into
    # the new field unless that field was set by name, `settings_runtime` does the same for a stored
    # row, and both log `setting_name_retired`. No card on the Settings page and not writable, so the
    # move is announced rather than becoming a second knob to save.
    conv_residency_slice_floor_replies: int | None = None
    conv_residency_deficit_turns: int = 3  # missing turns in the SHADOW horizon only (unused since #441)
    conv_residency_hold_cap_s: int = 300  # starvation floor: no request waits out a longer hold
    # #632 (#570's ruled owner clause, maintainer answer 2026-12-05 comment 16107): the total a
    # **borrower's** warm claim may keep the machine's own owner out of it. The ruling is narrower than
    # the ceiling beside it and it is deliberately so — residency stays **owner-blind** (nobody is
    # reordered because of who they are), and what was ruled instead is this one bound on one population:
    # the caller owns the machine asked about, the conversation holding it belongs to a different account,
    # and the clock is the caller's **cumulative** held-out time, not one slice of it (`held_ms` is the two
    # residency wait columns added together since #532 split them one per ask, so a bound applied to each
    # ask separately would change nothing). 20 s was chosen against #570's
    # measurement: 463 paid holds in 24 h, 460 of them against the holder's own account, and the 3
    # stranger-held holds accounting for 167.7 s — 1.3 % of the day's hold seconds. It never cuts a turn in
    # flight: the bound ends the *claim to wait*, and the caller goes to the scheduler's queue behind that
    # turn, which is #446's release mechanic. 0 turns the bound off and restores every population's
    # pre-#632 behaviour, rather than ending every hold against a stranger at once.
    conv_residency_borrower_cap_s: int = 20
    # #441: how long a conversation whose turn has FINISHED keeps its claim on the pair. This is the
    # gap an agent naturally leaves between calls — the time between receiving an answer and sending
    # the next request — and holding across it is what makes a warm prefix survive an agent session.
    # Past it the claim is spent: the prefix is still warm, but defending it against an arrival that is
    # here now is the trade the conversation already refused by not arriving. Human-paced chat does not
    # need this long, which is why #211's priority keys, not this window, are what protect a person
    # typing at a prompt.
    conv_residency_grace_s: int = 10
    # #714 (#570's second ruled clause, maintainer answer 2026-12-14 comment 24587): the **machine's own
    # owner** keeps a finished conversation's claim on their box longer than a guest's, so the owner does
    # not lose a warm prefix to a stranger who happens to knock during a think-gap. The maintainer's
    # words: *"owner gets a longer period for the grace period so they don't yield so quickly and lose
    # their prefill."* #570's ruling scopes it to the account boundary (comment 22842 ¶3): the extension
    # fires when the resident is the box owner's conversation **and** the arrival is a different account,
    # so two conversations of one owner still contend under `conv_residency_grace_s` like before — this
    # is *"the owner is not made to pay for sharing"*, not *"the owner never yields"*. Read it with
    # `conv_residency_borrower_cap_s`, which is the same principle pointed the other way: that one caps
    # what a stranger's claim may cost the owner in **waiting**, this one caps what a stranger's arrival
    # may cost the owner in **recomputation**. 30 s is the built default (the ruling left the number to
    # the build): three times the guest's 10 s, so an owner's own tool round-trip that includes a build
    # or a test run still finds its prefix, and the same order as the 20 s borrower cap beside it, which
    # is what makes the pair readable as one policy — a stranger is allowed roughly as long to displace
    # the owner's work as the owner is given to defend their own. It is a grace and not a licence: the
    # wait it causes is still bounded by `conv_residency_hold_cap_s`. The owner's gap is the **longer** of
    # this and `conv_residency_grace_s` — #714 rules one direction only — so a value below the guest's
    # grants nothing, and 0 leaves owner and guest on one gap, which is the behaviour before this rule
    # existed. Set it from the Settings page (Advanced → Conversation residency) or by env.
    conv_residency_owner_grace_s: int = 30
    conv_prefill_ms_per_kchar: float = 250.0  # prefill cost used to price a lost prefix
    # Conversation residency enforcement (#439 Phase 3): the acting half of the rule above. A hold
    # happens only when BOTH this switch and the per-server `Server.residency_enabled` are on,
    # because the measurement says the economics are per-machine and no global value is right: a
    # controlled interleaving run measured the avoidable cost of interleaving at ~10 ms per 1,000
    # canonical characters on one box (that engine retains no prefix, so a hold defends nothing)
    # against a 1.97x interruption penalty on another that retains and loses one (#438's run). The
    # global switch is the operator's handbrake under load; the per-server flag is the decision.
    conv_residency_enabled: bool = False
    # How much a hold must save to be allowed (#439). Zero — the default — means eligibility alone
    # decides: the operator enabled residency for this machine, and that is the decision. A positive
    # value reinstates #165 §12's price gate, requiring `saved_ms` to reach this multiple of the
    # hold. It is a setting and not the old module constant because #438 measured that a fixed 2.0
    # is unreachable on any fleet whose turns are decode-dominated, so the constant decided the
    # verdict before the traffic was looked at.
    conv_residency_enforce_ratio: float = 0.0
    # How many re-prefills one hold is credited with (#439). Default 1 leaves #165's arithmetic
    # unchanged. The horizon a hold charges itself is `window_s + deficit_turns` turn costs, so
    # crediting exactly one prefix while claiming three turns of the resident's time compares a
    # three-turn cost against a one-turn benefit; setting this to the deficit turns compares like
    # with like, which is what makes the ratio above meaningful. Raising it is a real policy choice
    # and stays the operator's.
    conv_residency_credit_turns: float = 1.0
    # Pin displacement shadow (#352): at each dispatch the router asks whether holding this request
    # on its pinned server is worth its cache — is a strictly better-ranked waiter ahead of it there
    # (§6.1) while another server this key may use could start it this instant (#314) — and records
    # the verdict on the log row. Nothing is moved, delayed or reordered, so routing is unchanged
    # either way; the verdicts are what decides the flip's cost against the wait it removes, and how
    # often the limit below would have refused to move a client twice. On by default because the
    # ticket's remaining half needs evidence from a live fleet rather than a guess, and it costs a
    # synchronous read of counters the admission gate already trusts. Off leaves the three columns
    # empty, which reads "not evaluated" (#66), and costs nothing.
    pin_flip_shadow_enabled: bool = True
    # SPEC-C1's shadow half (#355 comment 13434): the maintainer ruled that a `previous_response_id`
    # chain may re-home, but **only when the conversation can be reconstructed**, and that
    # reconstructability is read from the request in hand — never from anything the router kept. This
    # switch turns that reading on: every chained turn records what its body carried
    # (`turn-only` / `messages` / `messages+items` / `referenced`), what rebuilding that history
    # elsewhere would cost at #165's prefill rate, and — only when the machine holding the chain
    # cannot take the turn this instant — how able the other machines this key may use are to start
    # the chain's model. Nothing here moves, delays or reorders a turn: this switch only records, and
    # the acting decision is `chain_rehome_enabled` below. On by default because the
    # ruling's evidence has to come from a live fleet, and the reading is a pass over a body already
    # parsed plus, in the rare held case, one candidate read the eligibility walk already makes.
    # Off leaves the four `chain_*` columns NULL, which reads "not evaluated" (#66), and costs
    # nothing. No conversation content is ever stored: the columns describe a body, they do not hold
    # one, and that boundary is part of the ruling rather than an implementation detail.
    chain_shadow_enabled: bool = True
    # SPEC-C1's acting half (#355, ruled 2026-11-29): a chained turn whose pinned machine **cannot serve
    # it at all** — offline or disabled, its owner's account parked, or #99's availability mode now
    # blocking the chain's model there — continues on another machine that hosts the model, when the
    # request body carries the conversation. That is the forced case: the holder cannot take the turn,
    # so the choice is refuse-or-answer-cold and there is no cost comparison to make, which is why it
    # does not wait on #414's hand-over price. The priced swap (holder up but busy, moving looks
    # cheaper) is still not built, and a body that carries only a new turn plus an id still waits for
    # the machine that holds its state. On by default because the ruling says a chain is re-homed and
    # never refused, and a default that kept refusing would be the behaviour the ruling is against; off
    # puts §6.8's hard route back exactly as it was, `503 sticky_target_unavailable` included.
    chain_rehome_enabled: bool = True
    # The "reasonable limit" half of #352's rule: one client's cache must not be rebuilt every few
    # seconds. Per (key, model) — the credential's pair, which a pin no longer shares (#868 moved
    # the pin to the conversation) — this window says how long a client may not be displaced again. Provisional by design: 90 s sits between #333's measured 60 s swap
    # window and `pin_ttl_s`, and the shadow verdicts above are what re-choose it once a fleet has
    # shown how often displacement actually repeats. 0 turns the limit off, which makes every
    # displacement verdict eligible and the flip-rate column on Analytics the only bound.
    pin_flip_cooldown_s: float = 90.0
    # Priced eviction of a resident model (#344, #165's Phase 3): when a single-model machine is
    # warm on some other model, the router asks whether pushing it out to load the model this
    # request wants is worth the swap — the *queue* decides (the wait the swap removes), the price
    # is what the pushed-out conversation pays when it comes back (#165's prefill rate). Recorded
    # only, never acted on: routing is identical either way, and the verdicts are the evidence the
    # acting commit needs. On by default for the same reason as #352's shadow — #344's decision can
    # only be made from rows a live fleet produced. Off means the planner asks nothing and the five
    # `shadow_evict_*` columns stay NULL, which reads "not evaluated" (#66), and costs nothing.
    model_evict_shadow_enabled: bool = True
    # Shared-backlog shadow (#315): at each freed slot the dispatcher also works out what **one
    # fleet-wide queue** would have handed this machine — the best-ranked waiter anywhere in the fleet
    # whose allowed-server rule permits this machine and whose model this machine may take now — and
    # records how that differs from the waiter this server's own heap chose, in the vocabulary
    # `routing/shared_backlog` defines (`same` / `owner_pass` / `batch` / `affinity` / `cross_server` /
    # `idle_fill`). Nothing is dispatched differently: the verdict rides the log row of the request it
    # describes and no queue, wait, or machine moves. On by default for the same reason as #352's and
    # #344's shadows — #315 reverses two recorded rules (§4.5's terminal queue-timeout, and owner
    # priority being absolute on one's own server) and its acceptance bar is that no rank's wait grows
    # past today's equivalent, which only rows from a live fleet can show. The scan is bounded by the
    # queue limits themselves and costs a read of heaps the dispatcher already holds. Off leaves the
    # five `backlog_*` columns NULL, which reads "not evaluated" (#66), and asks nothing.
    backlog_shadow_enabled: bool = True
    # Rotation-lease shadow (#381 Phase 1): at the same instant #333's swap guard decides, the router
    # also asks what the *lease* rule would have said — which of the models this machine's traffic moves
    # between it holds now and would be kept on or released from, how long the caller wanting another
    # would wait for that answer, how much waiting the answer spends, and how long the machine has been
    # rotating, including whether it is now being asked straight back to the model its last swap let go. Records only: the
    # six `shadow_lease_*` columns ride the request-log row and nothing is held, delayed, reordered or
    # dispatched differently, so a deployment with this on routes byte-identically to one with it off.
    # On by default, and deliberately not behind a Settings click: the box being deployed is a container
    # nobody can shell into, and a measurement that depends on someone remembering to turn it on in a UI
    # they have never opened is a measurement that does not happen (#381's ruling, 2026-11-18). This
    # ships **no ceiling of its own**, because the acting ceiling had not been priced when it was written:
    # the grace it reads is #400's, and a hand-over costs swap time *plus* the prefill cache it discards, so
    # the number had to come from #413's measured figures and #411's calibration rather than from
    # arithmetic. #478 has since ruled that number (`model_lease_s`, `model_lease_idle_release_s`) and put it
    # in the acting guard, so the shadow reads the same deadline the guard defers to and its rows are the
    # measurement of a rule that is live rather than of a rule being weighed. Off asks nothing and leaves the six columns NULL, which reads "not
    # evaluated" (#66), and costs nothing.
    lease_shadow_enabled: bool = True
    # SPEC-Q2's blind spot, measured (#475). #314's order puts a candidate that can start this request
    # this instant ahead of one that could only queue it, and it never asks what that start costs — so a
    # machine with the model **resident** but finishing another caller's turn always loses to an idle one
    # that will have to rebuild this client's prompt. The maintainer ruled on 2026-11-28 that the trade is
    # measured before it is balanced: at each dispatch where such a warm machine was passed over, record
    # how long it was projected to free up (#362's own drain estimate) beside what the chosen start costs
    # (#165's prefill rate), and print one number — how many admissions paid a start to avoid a wait, and
    # how many of those waits were shorter than the cost paid to avoid them. That number is what decides
    # whether SPEC-Q2 gains a second sentence; nothing here reorders, delays or dispatches a request
    # differently, so routing is identical either way. On by default for the same reason as the shadows
    # above: the ruling's evidence has to come from rows a live fleet produced, and the read is counters
    # the admission gate already trusts. Off asks nothing and leaves the four `warm_wait_*` columns NULL,
    # which reads "not evaluated" (#66), and costs nothing.
    warm_wait_shadow_enabled: bool = True
    # #381 ruling (comment 27428): the same comparison, given the acting edge **behind this switch**.
    # The shadow above records the trade a swap-guard defer makes one door later — wait for the machine
    # that already holds this model, or pay a start elsewhere — and the maintainer ruled that its verdict
    # may decide that defer, but only where a deployment says so: promoted from instrument to gate by
    # ruling, not by being convenient (#66). Off — the shipped default — the defer is exactly what it was
    # before this field existed, so no fleet changes behaviour when the code lands. On, a candidate the
    # rotation cooldown would have passed over is kept and admitted to its queue when this request's own
    # figures say waiting on that machine is cheaper than rebuilding its prompt where it would go; when
    # they say starting is cheaper, or when either side cannot be priced, the defer stands as it always
    # did. The grace window is untouched either way — this is one more input to the hold, never a
    # shorter hold.
    warm_wait_enforce_enabled: bool = False
    keepalive_interval_s: float = 15.0
    # Optional per-client-key request-rate cap (§11). Token-bucket capacity per minute;
    # 0 disables. Enforced in the /v1 auth dependency; excess → 429 + Retry-After.
    rate_limit_per_key_per_min: int = 0
    # Per-source-address caps (#212). Two buckets, because credentialed traffic must not be
    # punished for the address it arrives from. The unauthenticated one charges requests with
    # no credential or one that does not resolve, before the database lookup a bad key
    # triggers; a request whose key turns out valid is refunded. On by default — a guard that
    # ships off protects nobody. The authenticated one is opt-in: one address is often a whole
    # office behind one NAT or proxy exit, so capping credentialed traffic by address is an
    # explicit operator choice. Address resolution follows `trusted_proxy_cidrs` (#443).
    rate_limit_per_ip_unauth_per_min: int = 60
    rate_limit_per_ip_per_min: int = 0
    # Realtime session bounds (#270). A realtime socket is not a request: an idle one asks for
    # nothing, but the router carries its task, buffers and identity until the *client* decides to
    # close it, and every turn that socket later asks for takes a slot on a real server for its whole
    # duration (§6.2). Nothing bounded either half before this: #106's pass opened 400 idle sessions
    # from one key with no refusal (+33 MB RSS, 16 → 415 file descriptors), and the per-key rate
    # bucket charges one token per handshake, so a key limited to 4/min can still open 4 sessions
    # every minute forever. Checked *before* `websocket.accept()`; the refusal is 429 with its own
    # code so a client can tell "too many sessions" from "out of request budget".
    realtime_max_sessions_per_key: int = 8
    # The per-address variant, off by default for the #212 reason: one address is often a whole
    # office behind one exit. Turning it on is what bounds idle accumulation across many keys that
    # share a NAT — the per-key cap alone does not.
    realtime_max_sessions_per_ip: int = 0
    # How many events a session may bank while its current turn is running (§8). Turns serialize per
    # session, so frames sent during a turn wait; the WebSocket's own flow control bounds their
    # *bytes* (#106 measured 30 MB of unread frames at +1 MB RSS) but never their count, and each
    # banked turn is a later engine request that gets billed. Deliberately generous: this is a
    # stated bound plus an error event to the flooding client, not a throttle.
    realtime_max_queued_events: int = 32
    # Keyless access to the inference API (#208). Off by default: a request with no credential
    # keeps answering 401 `missing_key` exactly as before. When on, such a request is admitted as
    # an anonymous principal that can reach only servers shared with everyone — never another
    # account's `owner` or `specific` server, never a virtual profile — and it queues below every
    # credentialed request.
    # It refuses to turn on while `rate_limit_per_ip_unauth_per_min` is 0, and the read path
    # checks both again per request: keyless traffic no bucket bounds is precisely the traffic
    # this setting must never create (#208's answer on #212). The unauthenticated address bucket is
    # the abuse control, not an extra knob — it already charges every keyless request.
    allow_anonymous_access: bool = False
    # Health checks (§11): probe GET /v1/models every interval; this many consecutive
    # probe failures marks a server degraded (excluded from routing) until it recovers.
    health_check_interval_s: float = 60.0
    health_failure_threshold: int = 3
    # Model discovery (#232) has no interval of its own: it rides the cycle above, since each
    # health probe is `GET /v1/models` and therefore *is* discovery. `discovery_interval_s` and
    # `discovery_interval_seconds` existed here and in the boot block with nothing reading
    # either, so setting one changed nothing; both are deleted rather than wired up, and
    # `docs/deployment.md` now states the cadence that actually runs.
    # Slow-response guard (#221): an HTTP response whose first byte takes longer than this is logged
    # as `slow_response` with the path, status and duration. The admin pages and REST endpoints have no
    # per-request log of their own, so without it a handler regression is only ever a pause someone
    # feels. 0 turns the guard off.
    slow_response_log_ms: float = 300.0
    # Offline backoff (#32): a request for a model cached only on an unavailable (offline /
    # degraded / disabled) server returns 503 + Retry-After. The wait starts at backoff_base_s and
    # doubles per consecutive failed health probe, capped at backoff_max_s (~5 minutes), until the
    # server becomes healthy again.
    backoff_base_s: float = 1.0
    backoff_max_s: float = 300.0
    # Warm-handoff guard (#103): gate requests to a cold or mid-swap model on a
    # single-model server, so client traffic never lands in the window where the engine
    # refuses every attempt in milliseconds. Kill switch: set False to route exactly as
    # before (failover absorbs swap-window 5xx instead of preventing them).
    warm_guard_enabled: bool = True
    # Native engine load-state reads (LM Studio /api/v0/models, Ollama /api/ps) are cached
    # this long per server; it is also the poll interval while waiting out a "loading" state.
    warm_state_cache_s: float = 2.0
    # A model proven warm (native state / probe / served request) stays believed warm for
    # up to this long; on a single-model server a served request for a *different* model
    # clears it immediately (swap inference).
    warm_valid_s: float = 120.0
    # An internal 1-token warm-up probe waits this long for a JIT engine to load the model
    # and answer.
    warm_probe_timeout_s: float = 180.0
    # A single-model engine has one swap window shared by all its models, so warm-up probes
    # are single-flight per engine (#180): an arrival that wants to probe while another model
    # is mid-probe waits behind it this long (kept well under the queue-wait ceiling so probe-waiting
    # never manufactures extra 504s), then re-evaluates. Waiting out the bound answers 503
    # model_warming + Retry-After with no engine attempt.
    warm_probe_wait_s: float = 45.0
    # When the engine reports the model as "loading", wait this long for it to finish. #312 raised
    # it from 60 s to 120 s against the queue wait of the day (60 s): the router had to be more patient
    # than the caller's queue or it skipped a machine that was about to serve. #409 moved the queue
    # ceiling to 600 s and broke that ladder's premise — a caller now waits far longer than this bound,
    # so an expired wait skips a machine that may well have been seconds away. Whether this knob rises
    # with the ceiling is asked on #410, not answered here.
    # The cost of that patience is bounded by the load-failure memory below — an expired wait is
    # recorded as a failed load, so the requests queued behind it do not each pay it again. Keep it
    # under `warm_probe_timeout_s` (180), which is the bound on the probe that carries a load.
    warm_wait_timeout_s: float = 120.0
    # After a failed warm probe, skip that candidate for this long. #312 extends the same window to a
    # failed **load**: a probe that spent real time and failed, or a load the engine reported as
    # "loading" whose wait ran out, is remembered here so the requests queued behind it do not each
    # pay for another doomed attempt. One knob rather than two because the promise is identical — how
    # often a struggling engine is asked again — and a load failure usually heals on its own (the
    # memory ends early when the model proves resident, a request is served, a probe answers, or the
    # server's learned warmth is invalidated).
    warm_cooldown_s: float = 30.0
    # #181: a probe failure carrying the swap-window signature (a 5xx that answers within
    # warm_instant_failure_ms) means the engine is mid-swap, not that the load is broken:
    # re-check the candidate after this shorter backoff. Failures that spent real time
    # (slow 5xx, probe read timeout, transport errors) still take the full warm_cooldown_s.
    warm_busy_cooldown_s: float = 3.0
    # An upstream 5xx that arrives faster than this is the swap-window signature: it
    # demotes the model's warm verdict so the next arrival re-checks before real traffic.
    warm_instant_failure_ms: int = 150
    # #333: the model-thrash axis. The three windows above all bound an engine that is *failing*;
    # none of them bounds how often the router deliberately makes a single-model machine swap, and a
    # swap costs more than the generation it serves (2026-11-05 on 2080ti: `warm_gate_ms` p50 7.7 s
    # against engine `latency_ms` p50 3.7 s, 99 swaps in 1 200 s). Ping-pong axis: a model this
    # machine evicted is not loaded back onto it for this long, so two callers alternating between
    # two models cannot each pay a load and neither ever get a warm answer.
    model_swap_cooldown_s: float = 60.0
    # #400: the quiet period. The two axes above refuse a swap; this one **waits** for it. A model this
    # machine has served is not pushed out for another model until it has served nothing for this long,
    # so the resident model gets its own window to attract the next request that would have been served
    # warm, instead of losing its cache to whichever caller arrived first. Measured, not inferred: three
    # days of the #344 shadow on this fleet weighed about a thousand candidate swaps and found 629 that
    # should not have happened — 338 of them because the resident model was serving at that very moment,
    # 178 already held by #333, 99 whose price was too high, 14 wanted by a waiter still on the machine —
    # against 335 worth paying, and the remainder with no measurement to price them on. The single largest
    # reason not to evict was that the resident was *busy now*, which is the fact this rule turns into a
    # wait rather than a veto.
    # The maintainer ruled the shape on #400: *"eviction waits out a quiet period, it is not a
    # refusal"*. So a request held here queues, in the router's own queue, bounded by
    # `queue_wait_timeout_s` like every other wait — it is never answered 503 for this reason, and the
    # hold releases early when a waiter has already waited as long as the hold has left to run.
    # 0 turns the rule off.
    #
    # #478 renamed this knob `model_lease_idle_release_s` and gave it a partner, because the quiet
    # period on its own only ever *renews*: `warmth._restart_quiet_clocks` pushes the deadline out on
    # every served turn, so a resident with steady demand holds a machine for as long as its traffic
    # arrives (#386 ruling 4's half that was built) and there was no number that ever said "this model
    # has had the machine long enough". The ruled pair, from the maintainer on 2026-11-26:
    #
    #     "When a model is loaded, it is loaded for X minutes. IF no requests come in for that model in
    #     Y seconds, it can be yielded early. A starting value could be 3 minutes, and 60 seconds grace
    #     period."
    #
    # A model's claim on a single-model machine now ends at
    # `min(lease_taken_at + model_lease_s, last_service + model_lease_idle_release_s)`: the grace renews
    # on activity, the lease does not. `model_lease_s = 180` is the ruling's 3 minutes and it is the
    # first absolute bound on how long one model may hold a machine while others wait; the idle release
    # is the release half #400 already was, with the ruling's 60 s as its default instead of the 10 s
    # that stood in for it while the shape was unproven. Both are settings, not policy, and the lease
    # half becomes real behaviour in the commit that puts the deadline in `routing/warmth` (#478).
    #
    # This reverses #414's "no acting default until a hand-over is priced": #386 ruling 4 asked for a
    # ceiling, #413's benchmark is what prices it, and #411's calibration is what tunes it. #478's
    # measured case is the swap that happens inside a lease, not the swap that is refused.
    model_lease_s: float = 180.0
    model_lease_idle_release_s: float = 60.0
    # Retired name of `model_lease_idle_release_s` (#478). Still read, so a value an operator saved
    # before the rename keeps its meaning instead of silently becoming 60: `settings_runtime` folds it
    # into the new field unless the new field has an override of its own, and logs
    # `setting_name_retired`. It has no card on the Settings page, so the retirement is visible rather
    # than a second knob to save.
    model_swap_quiet_period_s: float | None = None
    # Rate axis: at most `model_swap_cooldown_max_swaps` router-caused swaps per machine per window.
    # Both defaults come from the measured healthy rate rather than from a guess — the 2026-11-04
    # 30-minute run averaged one switch per ~225 s and served 182 of 199 — so these caps bind the
    # pathological shape and leave that run untouched. They are settings, not policy.
    model_swap_cooldown_window_s: float = 300.0
    # #400 moves this default from 4 to 12, and moves what the cap *is*: the quiet period above is now
    # the mechanism that protects a resident model's cache, and it binds per swap rather than as a
    # budget. The cap's remaining job is the pathological shape only — the 2026-11-05 run that made 99
    # swaps in 1 200 s on one 2-slot machine is about 25 per 300 s window, while the run this fleet
    # calls healthy is about 1.3. 12 sits an order of magnitude above the traffic the cap must never
    # touch and below the churn it exists to stop, so the cap stops being the line of defence and
    # starts being the backstop it was always described as.
    model_swap_cooldown_max_swaps: int = 12
    # Idle-time pre-warm (#334): while a model has waiters, its load happens because a waiter is
    # standing there (#312's rules 2 and 3). A load paid for a model with **no** waiters is allowed
    # only when a machine is doing nothing else, and then it targets the model the fleet actually
    # used most inside the window below. The maintainer's answer on #313 is the whole rule —
    # *"pre-warming should never be needed under active queue conditions, but yes you can pre warm a
    # server based on most used model when the queue is empty"* — so the trigger is emptiness read
    # from #314's backlog, never inferred, and the engine time is spent for a request that has not
    # arrived. That is why this ships **off**: everywhere else this router refuses to guess
    # (#64's "never guess", #317's tier rule, #319's trust boundary), and a pre-warm is the one place
    # it deliberately spends someone's GPU for nobody. The first deployment that wants it is a fleet
    # with idle machines and one stable popular model. It also needs `warm_guard_enabled` on, because
    # the load itself is the warm gate's probe; with the guard off nothing is asked of an engine.
    prewarm_enabled: bool = False
    # How often the loop wakes to look for an idle machine. Deliberately not a knob that changes the
    # decision — only how often the same decision is re-asked. Each pass may load at most a few
    # machines (bounded in `routing/prewarm.py`), so a fleet with many idle machines warms over
    # several passes rather than putting every engine into a cold load at once.
    prewarm_interval_s: float = 30.0
    # The demand window: how far back the request log is counted to decide which model is "most
    # used". One hour matches the shape of the fleets this is for — a service whose popular model
    # changes over a working day, not over a request. A longer window drags an old model's traffic
    # into the ranking; a shorter one follows a burst and pre-warms whatever just happened.
    prewarm_window_s: float = 3600.0
    # The price cap: a pre-warm is allowed only when this machine's own history says a load of that
    # model costs no more than this. Read as the median `warm_gate_ms` of real served loads for the
    # exact (server, model) pair, so `2080ti`'s measured ~6 s gate passes and a 26 B model's 120 s
    # load does not. A pair with no load history is **unpriced** and is skipped rather than tried:
    # an unknown cost is not a cheap one (#66), which is what keeps a first run from loading whatever
    # it happens to have advertised.
    prewarm_max_warm_ms: int = 30_000
    # --- On-demand benchmarking (#413). The pre-warm above spends GPU minutes for *nobody* and is off
    # until asked; a benchmark spends them for the person who pressed the button, on a machine they
    # own. These three settings are what makes the job comparable across machines and the spend
    # bounded: the prompt and the output size are fixed by the router rather than taken from whoever
    # asked, because two numbers measured against different jobs answer different questions.
    # The fixed prompt's size in characters. It has to be long enough that prefill dominates the
    # round trip — a 1-token warm-up measures the load and nothing else, which is exactly why the
    # warmth probe cannot answer #411's prefill question — and short enough that one press costs
    # seconds rather than minutes on a small engine. 4,000 characters is roughly 1,000 tokens.
    benchmark_prompt_chars: int = 4000
    # The fixed output size, in tokens. Decode rate is the one figure that is meaningless without it:
    # a decode rate mined from traffic is the rate of whatever reply that caller happened to want.
    # 64 tokens is long enough that the generation window dwarfs the request's own overhead and short
    # enough that a benchmark on a slow CPU box still finishes in seconds.
    benchmark_output_tokens: int = 64
    # How many benchmark runs one machine may be asked for in a rolling 24 hours. A press is a load,
    # and #338's lesson is that an unbounded retry loop is how one throwaway key produced 140,742
    # ledger rows in an hour. 0 turns the bound off, in the direction #407 says every cap must have.
    benchmark_max_runs_per_day: int = 4
    # Failover backoff (#104): pause before transparently retrying the next candidate after
    # an upstream 5xx / transport failure, so a retry never hammers a mid-swap engine.
    # 0 disables the pause.
    failover_backoff_s: float = 0.25
    # Retention (§9): prune RequestLog / ServerMetrics older than this many days, and
    # expired ResponseState, on this cadence.
    request_log_retention_days: int = 30
    # #1023: how long a signup request waits for an admin decision before the retention job
    # removes it and frees the squatted username. 0 = never expire.
    pending_signup_expiry_days: int = 14
    retention_interval_s: float = 3600.0
    # How often the same job rewrites the database file (#716). Deleting rows returns their pages to
    # SQLite's free list, not to the filesystem, so a router that prunes 30 days of traffic every week
    # keeps a file the size of its busiest week. `0` leaves compaction to the operator.
    db_vacuum_interval_s: float = 86400.0
    # #293: how long a deleted account's identity stays in the encrypted deletion vault before the
    # retention job purges it. Erasure anonymizes the live rows immediately; this window is the
    # security-investigation half only (GDPR names no period — Art. 5(1)(e) wants one that is
    # documented, purpose-driven and enforced, and Recital 49 recognises security processing).
    # `0` turns the vault off and restores #292's immediate, unrecoverable erasure. The ceiling is
    # 90 days in code, not in this field's bound alone: an environment value above it cannot make the
    # purge wait longer either.
    deleted_account_pii_retention_days: int = 30

    # Notification framework (#110): router events (server status flips, traffic spikes,
    # pending signups) fan out to pluggable providers — built-in: the structured log, plus
    # Gotify (#111). notify_enabled is the master switch; providers are disabled by name in
    # notify_disabled_providers. A provider's secrets (e.g. the Gotify app token) are
    # env-only by design: never Setting rows, never exposed via the admin API.
    notify_enabled: bool = True
    notify_disabled_providers: list[str] = []
    notify_check_interval_s: float = 30.0  # bus wake-up: dispatch tick + spike-detector cadence
    notify_rate_limit_per_min: int = 30  # storm guard across all providers; 0 disables the cap
    notify_queue_max: int = 1000  # bounded bus; oldest event dropped when saturated
    # traffic_spike detection: current-window request count vs trailing per-window baseline.
    notify_spike_enabled: bool = True
    notify_spike_window_s: int = 60
    notify_spike_factor: float = 3.0
    notify_spike_min_rpm: int = 20
    notify_spike_cooldown_s: int = 300
    # Event-type gating (#111): which catalog events reach providers. Unknown (future)
    # catalog entries pass — enabled by default, like new providers. notify_servers scopes
    # further: a server-name allowlist for server-scoped events, empty = every server.
    notify_status_enabled: bool = True
    notify_signup_enabled: bool = True
    notify_login_storm_enabled: bool = True  # #244: failed sign-ins past the guard's threshold
    notify_server_edit_enabled: bool = True  # #243 D: an admin changed a server someone else owns
    notify_servers: list[str] = []
    # Gotify provider (#111 as amended by #325): both halves are runtime settings whose default is
    # BUNCHA_AI_NOTIFY_GOTIFY_URL / _TOKEN, so pointing alerts at a server from the Settings page
    # takes effect on the next event rather than at the next restart. The token is a *credential*: it
    # is stored as #247's envelope under ENGINE_SECRET, held on the live settings object as that
    # ciphertext, masked in every outward read, dropped from a config export, and decrypted only
    # inside the send that posts it. Everything else in that class (the signing secrets, ENGINE_SECRET,
    # PII_SECRET, the bootstrap password, client keys, admin tokens, tunnel tokens) stays env-only.
    # Priority is runtime-editable; every message carries event-name + payload metadata
    # (Gotify `extras`), which is the per-recipient targeting hook (#111) — clients filter
    # recipient-side on it, and Gotify itself scopes apps per user.
    notify_gotify_url: str = ""
    notify_gotify_token: str = ""
    notify_gotify_priority: int = 5  # Gotify message priority: 0 quiet .. 10 loud

    # Candidate scoring weights (§6.3). Warm-model preference (§6.9) is applied as a
    # primary sort tier (ready before loading before unloaded), not an additive term.
    score_w_tps: float = 0.35
    score_w_lat: float = 0.20
    score_w_err: float = 0.15
    score_w_load: float = 0.20
    score_w_node: float = 0.10
    # node_type == auto: infer fast vs slow from EWMA tokens/sec vs this threshold.
    node_fast_tps_threshold: float = 50.0
    # Responses API sticky-routing state TTL (§6.8).
    response_state_ttl_s: int = 3600

    @field_validator("security_contact")
    @classmethod
    def _check_security_contact(cls, value: str) -> str:
        """A bad `BUNCHA_AI_SECURITY_CONTACT` refuses the boot rather than publishing a bad file (#281).

        The runtime write path validates the same value in `settings_runtime._coerce`, so the Settings
        page and the config API refuse it as one row in a response instead of failing startup.
        """
        return normalize_security_contact(value)

    @field_validator("ui_locale")
    @classmethod
    def _check_ui_locale(cls, value: str) -> str:
        """A bad `BUNCHA_AI_UI_LOCALE` refuses the boot rather than quietly rendering English (#353).

        Same division of labour as `security_contact` above: the two write paths validate in
        `settings_runtime._coerce` (one refused row, no restart), and startup validates here so an
        operator who sets a language this build has no catalog for learns that from the startup error
        instead of from a page that looks un-translated. Read-time resolution is deliberately
        tolerant (`i18n.resolve_locale`): a `?lang=` value or an account preference naming a locale that
        has since been dropped falls back to English rather than failing the request.
        """
        return validate_locale(value)

    @property
    def database_url(self) -> str:
        return f"sqlite+aiosqlite:///{self.data_dir / DB_NAME}"

    @property
    def config_yaml_path(self) -> Path:
        return self.data_dir / "config.yaml"


@lru_cache
def get_settings() -> Settings:
    settings = Settings()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    if settings.model_swap_quiet_period_s is not None and (
        "model_lease_idle_release_s" not in settings.model_fields_set
    ):
        # #478 renamed `model_swap_quiet_period_s` to `model_lease_idle_release_s`. pydantic-settings
        # ignores a misspelled or retired variable silently, so an upgrade still setting
        # BUNCHA_AI_MODEL_SWAP_QUIET_PERIOD_S would boot on the new default and lose the window someone
        # tuned. Fold the old value into the new field; `settings_runtime` does the same for a stored
        # row, and the retired name is no longer writable.
        settings.model_lease_idle_release_s = settings.model_swap_quiet_period_s
        # The notice belongs to startup, not here: `get_settings` runs before `configure_logging`, so a
        # line from this module would render before the log format exists.
        # `settings_runtime.load_runtime_settings` logs `setting_name_retired` for both paths.
    if settings.conv_residency_slice_floor_replies is not None and (
        "conv_residency_min_replies" not in settings.model_fields_set
    ):
        # #668 renamed `conv_residency_slice_floor_replies` to `conv_residency_min_replies`, keeping the
        # value (#664's AND made this knob the run's minimum, so an override still means something —
        # which is why it is folded rather than retired-and-dropped the way #390 drops a dead name).
        # pydantic-settings ignores a retired variable silently, so a deployment still setting
        # BUNCHA_AI_CONV_RESIDENCY_SLICE_FLOOR_REPLIES would boot on 3 and lose the number it chose.
        settings.conv_residency_min_replies = settings.conv_residency_slice_floor_replies
        # The notice belongs to `settings_runtime.load_runtime_settings`, which runs once the log
        # format exists — same reason as the rename above.
    if not settings.session_secret and settings.secret_key:
        # #247 retired `secret_key` in favour of `session_secret` + `engine_secret`. A misspelled
        # or renamed env variable is ignored silently by pydantic-settings, so an upgrade that
        # still sets BUNCHA_AI_SECRET_KEY would otherwise boot with a fresh random secret: every
        # session dead, and every stored upstream key unreadable. Fold the old value into the new
        # field and let startup say so.
        settings.session_secret = settings.secret_key
        settings.session_secret_from_legacy_name = True
    if not settings.session_secret:
        # Dev convenience: an ephemeral secret keeps sessions working within one process, but
        # they will not survive a restart, and neither will any upstream key stored while
        # `engine_secret` is unset (it then rides a key derived from this value). Production must
        # set BUNCHA_AI_SESSION_SECRET — and BUNCHA_AI_ENGINE_SECRET (#247).
        import secrets as _secrets

        settings.session_secret = _secrets.token_urlsafe(48)
        settings.session_secret_is_ephemeral = True
    return settings


# ----------------------------------------------------------- the runtime-settings revision (#529)
#
# Most settings are read where they are used, so an edit on the Settings page reaches the next request
# by itself. A handful are not: they are read once, when an outbound client is *built*, and are then
# baked into that object. Before #529 that was invisible, because a client was built per dispatch
# attempt and "baked in" and "fresh" were the same moment. Reusing one client per server is what makes
# the difference matter, and #529's ruling answers it with an invalidation rather than by giving the
# property up: these keys bump a counter, and a cached client stamped with an old value of it is
# retired so the next dispatch rebuilds it.
#
# The list is exactly the settings a transport reads at construction time, and it is checked against
# the source of the two transport modules by
# `tests/test_upstream_clients.py::test_every_construction_time_setting_is_listed` — a new
# `get_settings()` read in a transport constructor has to join this set in the same commit that adds it.
TRANSPORT_CONSTRUCTION_SETTINGS: frozenset[str] = frozenset({
    # `proxy/transport.py::upstream_timeout` (connect and read; write and pool reuse the connect value).
    "upstream_connect_timeout",
    "upstream_read_timeout",
    # `tunnel/transport.py::TunnelTransport.__init__` — how long a tunnel request waits for its head.
    "tunnel_head_timeout_s",
})

_runtime_revision = 0


def runtime_revision() -> int:
    """What generation of runtime settings a construction-time read belongs to (#529)."""
    return _runtime_revision


def bump_runtime_revision() -> int:
    """Say that a setting some live object was built from has moved, and return the new revision.

    Called by `settings_runtime` after the live values are updated, never before: a reader that stamps
    the revision while a write is half-applied would then keep an object built from the old value and
    stamp it with the new one. Callers are per-process, like every other in-process structure here
    (`docs/routing.md` §13), so an edit applied by another worker reaches this worker when that worker
    next applies a settings write or restarts — the same bound the runtime settings themselves have
    always had, since `apply_runtime_settings` only ever moved *this* process's `get_settings()`.
    """
    global _runtime_revision
    _runtime_revision += 1
    return _runtime_revision
