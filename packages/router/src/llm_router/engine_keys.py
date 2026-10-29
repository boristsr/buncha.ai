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
the accepted list, restart, then re-encrypt the stored rows — either lazily as they are used or in
one action. An accepted key is only dropped once no row still uses it.

Compatibility: rows written before this change have no key-id prefix, and key version 0 is
defined as the derivation from the **session** secret — the same value `secret_key` used to hold —
so the rename alone rewrites nothing. Legacy rows stay coupled to the session secret until they are
re-encrypted under a real `engine_secret`.

With no `engine_secret` configured the engine key rides a derivation of the session secret, which
keeps development and tests working; startup says in plain words that stored keys will not survive
a restart of an instance whose session secret is itself ephemeral.
"""
from __future__ import annotations

from .config import get_settings
from .security import InvalidToken, decrypt_secret, encrypt_secret, key_id, unwrap_key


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
    guessing secrets against a ciphertext buys nothing and only blurs the diagnosis.
    """
    key = stored_key_id(stored)
    secret = accepted_keys().get(key)
    if secret is None:
        raise EngineKeyUnreadable(key, server_id, server_name)
    try:
        return decrypt_secret(secret, stored)
    except InvalidToken as exc:  # the id matched but the ciphertext does not: corrupt or truncated
        raise EngineKeyUnreadable(key, server_id, server_name) from exc


def needs_reencrypt(stored: str) -> bool:
    """True when this row is readable but sits on another key, so it is due to be rewritten."""
    return stored_key_id(stored) != active_key_id()
