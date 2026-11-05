"""Which key a stored upstream API key is encrypted under, and what happens when it cannot be
read (#247).

`LLM_ROUTER_SECRET_KEY` used to do two unrelated jobs: it signed browser sessions and it derived
the Fernet key for every server's engine credential. Rotating it therefore logged everyone out
*and* made every engine call fail, and the failure was a bare `InvalidToken` reaching a Starlette
500 — no mention of the secret, the server, or what to do about it. Health probes and model
discovery went down the same path, so a fleet silently stopped reporting.

Two secrets now, one job each:

- `session_secret` signs session, CSRF and flash cookies (`auth/serializers.py`).
- `engine_secret` encrypts `Server.engine_api_key_enc`.

Stored values say which key produced them (`security.wrap_key`: `lrk1:<key-id>:<token>`), and
`engine_secret_previous` lists keys still accepted for decryption. That is what makes rotation a
procedure instead of an incident: put the new secret in the environment *and* keep the old one in
the accepted list, restart, then re-encrypt the stored rows — `engine_key_migration.py` drains them
in bounded batches, and the Settings page runs the same drain on demand. An accepted key is dropped
only once those counts show no row left on it; dropping it early leaves those servers' rows
unreadable, which startup and the migration loop report as `engine_keys_unreadable` instead of
refusing to boot (a router that will not start cannot be fixed from its own UI).

Every reader of a stored credential names the failure: `report_decrypt_failure` logs one
`decrypt_failed` line naming the server and the key id, and `EngineKeyUnreadable.as_openai_error`
answers a proxied request with `500 server_misconfigured` saying which server and what to do.

Compatibility: rows written before this change have no key-id prefix, and key version 0 is
defined as the derivation from the **session** secret — the same value `secret_key` used to hold —
so the rename alone rewrites nothing. Legacy rows stay coupled to the session secret until they are
re-encrypted under a real `engine_secret`.

With no `engine_secret` configured the engine key rides a derivation of the session secret, which
keeps development and tests working; startup says in plain words that stored keys will not survive
a restart of an instance whose session secret is itself ephemeral.

A second kind of stored credential joins this machinery in #325: the Gotify app token, which is a
runtime setting rather than a server row. It is encrypted with the same envelope under the same key
set, so `engine_key_migration` counts it in the rotation census and the re-encrypt action moves it —
an operator who retires an accepted secret because "no rows are left on it" would otherwise stop
alerts with nothing saying so. `encrypt_credential` / `decrypt_credential` are its entry points, and
they name the subject ("the stored Gotify app token") instead of pretending a provider is a server.
"""
from __future__ import annotations

import time
from collections.abc import Iterable
from typing import TYPE_CHECKING

from .config import get_settings
from .logging_config import get_logger
from .security import InvalidToken, decrypt_secret, encrypt_secret, key_id, unwrap_key

if TYPE_CHECKING:
    from .proxy.errors import OpenAIAPIError

log = get_logger("engine_keys")

# How often one broken credential may speak up in the log (#247). A busy fleet re-reads the same
# unreadable key on every request; the requestlog records every attempt, so the log only needs to
# say the condition exists, once per window.
DECRYPT_FAILURE_LOG_COOLDOWN_S = 60.0
_decrypt_failure_at: dict[tuple[object, str], float] = {}

# The one sentence every named failure gives an operator. Kept here so the proxy answer, the
# health/discovery log line and the Settings page cannot drift into three different remedies
# (#247: the whole complaint was that the failure named nothing and pointed at nothing).
REMEDY = (
    "Re-enter this server's engine API key on its settings page, or add the previous "
    "LLM_ROUTER_ENGINE_SECRET to LLM_ROUTER_ENGINE_SECRET_PREVIOUS and restart the router."
)


class EngineKeyUnreadable(Exception):
    """A stored upstream key cannot be decrypted with any key this process accepts (#247).

    Carries the server it belongs to and the key id the ciphertext names, so the log line can say
    "server gpu1, key 1a2b3c4d, add it to LLM_ROUTER_ENGINE_SECRET_PREVIOUS or re-enter the key"
    instead of raising a bare `InvalidToken` into a 500.
    """

    def __init__(self, key: str, server_id: int | None = None, server_name: str | None = None) -> None:
        self.key = key
        self.server_id = server_id
        self.server_name = server_name
        super().__init__(
            f"upstream API key for server '{server_name or server_id or 'unknown'}' is encrypted "
            f"under key {key}, which this router does not accept"
        )

    def as_openai_error(self) -> OpenAIAPIError:
        """The client-facing answer for a request that cannot reach its engine (#247)."""
        return misconfigured_error([str(self.server_name or self.server_id or "unknown")])


def misconfigured_error(server_names: Iterable[str]) -> OpenAIAPIError:
    """`500 server_misconfigured` naming the server(s) whose stored key cannot be read (#247).

    500, not 502/503: the router is not busy and the engine was never touched — this instance
    cannot read its own stored credential, so `Retry-After` would be a lie and retrying cannot
    help. The server is named because the operator has to know which one to re-enter a key on,
    and no secret is ever echoed.
    """
    from .proxy.errors import OpenAIAPIError  # local: engine_keys sits below the proxy layer

    named = ", ".join(sorted(server_names)) or "an unknown server"
    return OpenAIAPIError(
        500,
        f"The stored engine API key of server '{named}' cannot be decrypted with any key this "
        f"router accepts, so the request cannot reach that engine. {REMEDY}",
        "server_error",
        code="server_misconfigured",
    )


# A credential that is not a server's engine key (#325): the Gotify app token, which lives in the
# settings table rather than in `Server.engine_api_key_enc`. It is the same kind of secret — one the
# router dials an upstream service with — so it uses the same envelope and the same key set, and it
# cannot share this module's *wording*: "server gpu1's upstream API key" is not something an operator
# can read about a notification target, and #247's whole fix was that the message names the thing.
CREDENTIAL_REMEDY = (
    "Re-enter the value on the Settings page, or add the previous LLM_ROUTER_ENGINE_SECRET to "
    "LLM_ROUTER_ENGINE_SECRET_PREVIOUS and restart the router."
)

_credential_failure_at: dict[tuple[str, str], float] = {}


class CredentialUnreadable(Exception):
    """A stored non-engine credential names a key this process does not accept (#325).

    `subject` is what the value belongs to, in words an operator acts on — "the stored Gotify app
    token" — because the remedy is always "re-enter that value" or "put the old secret back". The
    key id is carried for the same reason as in `EngineKeyUnreadable`: it is the thing to grep for,
    and it is public.
    """

    def __init__(self, key: str, subject: str) -> None:
        self.key = key
        self.subject = subject
        super().__init__(
            f"{subject} is encrypted under key {key}, which this router does not accept"
        )


def encrypt_credential(plaintext: str) -> str:
    """Encrypt a non-engine credential under the active key and record that key's id (#325).

    Deliberately the same envelope as `encrypt_engine_key`: #247's rotation census answers "how many
    rows still sit on this key", and a credential written some other way would make that answer
    false — the operator would retire a secret that a notification token was still reading.
    """
    return encrypt_secret(_active_secret(), plaintext)


def decrypt_credential(stored: str, *, subject: str) -> str:
    """Recover a non-engine credential, naming the failure the way an engine key names its server.

    A key id outside the accepted set is a named condition rather than an `InvalidToken`: a provider
    that cannot read its token must stop delivering and say why, not raise inside the notification
    bus on every event.
    """
    key = stored_key_id(stored)
    secret = accepted_keys().get(key)
    if secret is None:
        raise _unreadable_credential(key, subject)
    try:
        return decrypt_secret(secret, stored)
    except InvalidToken as exc:  # the id matched but the ciphertext does not: corrupt or truncated
        error = _unreadable_credential(key, subject)
        raise error from exc


def report_credential_decrypt_failure(exc: CredentialUnreadable) -> bool:
    """Log one `credential_decrypt_failed` line per (subject, key) per cooldown window (#325).

    Same dedup rule as `report_decrypt_failure`: a provider that cannot read its credential is asked
    again on every notification, and a wedged secret must not write one line per event. The subject
    and key id are the whole message — no ciphertext, and no plaintext either.
    """
    fingerprint = (exc.subject, exc.key)
    now = time.monotonic()
    last = _credential_failure_at.get(fingerprint)
    if last is not None and now - last < DECRYPT_FAILURE_LOG_COOLDOWN_S:
        return False
    _credential_failure_at[fingerprint] = now
    log.error("credential_decrypt_failed", subject=exc.subject, key_id=exc.key,
              note=CREDENTIAL_REMEDY)
    return True


def _unreadable_credential(key: str, subject: str) -> CredentialUnreadable:
    exc = CredentialUnreadable(key, subject)
    report_credential_decrypt_failure(exc)
    return exc


def report_decrypt_failure(exc: EngineKeyUnreadable) -> bool:
    """Log one `decrypt_failed` line per (server, key) per cooldown window (#247).

    Deduplicated because a busy fleet re-reads the same broken credential on every request: the
    requestlog row already records every attempt, so the *log* only needs to say the condition
    exists, loudly, once. The key id is public and is the thing an operator greps for.
    """
    fingerprint = (exc.server_id or exc.server_name, exc.key)
    now = time.monotonic()
    last = _decrypt_failure_at.get(fingerprint)
    if last is not None and now - last < DECRYPT_FAILURE_LOG_COOLDOWN_S:
        return False
    _decrypt_failure_at[fingerprint] = now
    log.error(
        "decrypt_failed",
        server_id=exc.server_id,
        server_name=exc.server_name,
        key_id=exc.key,
        note=REMEDY,
    )
    return True


def reset_decrypt_failure_log() -> None:
    """Forget the dedup state — for tests, and for a rotation that fixes the key mid-process.

    Covers both credential kinds: #325's notification token is the same rotation question, and a test
    or a fixed secret should quiet both, not one.
    """
    _decrypt_failure_at.clear()
    _credential_failure_at.clear()


def _active_secret() -> str:
    """The secret new ciphertexts are written under: `engine_secret`, else the legacy derivation."""
    settings = get_settings()
    return settings.engine_secret or settings.session_secret


def active_key_id() -> str:
    """The key id stored rows *should* be on — anything else is due for re-encryption."""
    return key_id(_active_secret())


def accepted_keys() -> dict[str, str]:
    """Key id → secret, for every key this process may decrypt with.

    The session secret is always in the set: key version 0 (#247's compatibility rule) is its
    derivation, so pre-split rows and rows written while `engine_secret` was unset stay readable.
    """
    settings = get_settings()
    keys = {key_id(settings.session_secret): settings.session_secret}
    engine = settings.engine_secret
    if engine:
        keys[key_id(engine)] = engine
    for previous in settings.engine_secret_previous:
        if previous:
            keys.setdefault(key_id(previous), previous)
    return keys


def stored_key_id(stored: str) -> str:
    """The key id a stored value names; a pre-#247 row reports the session secret's id."""
    key, _ = unwrap_key(stored)
    return key or key_id(get_settings().session_secret)


def encrypt_engine_key(plaintext: str) -> str:
    """Encrypt an engine credential under the active key and record that key's id."""
    return encrypt_secret(_active_secret(), plaintext)


def decrypt_engine_key(stored: str, *, server_id: int | None = None,
                       server_name: str | None = None) -> str:
    """Recover an engine credential, choosing the key the stored value names.

    A key id outside the accepted set raises `EngineKeyUnreadable` rather than trying every key:
    guessing secrets against a ciphertext buys nothing and only blurs the diagnosis. The failure is
    logged here — at the one place a credential is read — so every caller (proxy, discovery,
    health, warmth, realtime, the migration pass) reports it without repeating the wording.
    """
    key = stored_key_id(stored)
    secret = accepted_keys().get(key)
    if secret is None:
        raise _unreadable(key, server_id, server_name)
    try:
        return decrypt_secret(secret, stored)
    except InvalidToken as exc:  # the id matched but the ciphertext does not: corrupt or truncated
        error = _unreadable(key, server_id, server_name)
        raise error from exc


def _unreadable(key: str, server_id: int | None,
                server_name: str | None) -> EngineKeyUnreadable:
    exc = EngineKeyUnreadable(key, server_id, server_name)
    report_decrypt_failure(exc)
    return exc


def needs_reencrypt(stored: str) -> bool:
    """True when this row is readable but sits on another key, so it is due to be rewritten."""
    return stored_key_id(stored) != active_key_id()
