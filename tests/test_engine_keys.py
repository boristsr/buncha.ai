"""#247: two secrets that each do one job, and a stored engine key that says which key it needs.

Before this ticket one secret signed browser sessions *and* encrypted every server's upstream API
key, so rotating it logged everyone out and made every engine call fail, with an `InvalidToken`
reaching a bare Starlette 500. Covers the split (`session_secret` / `engine_secret` plus the
accepted-previous list), the key-id envelope, the legacy compatibility rule (rows written before
the change read under the session secret), the named `EngineKeyUnreadable` failure, the retired
`BUNCHA_AI_SECRET_KEY` alias, and the startup wording for an instance with no engine secret.
"""
from __future__ import annotations

import asyncio
import contextlib

import pytest
from cryptography.fernet import Fernet, InvalidToken
from structlog.testing import capture_logs

from buncha_ai.auth.serializers import flash_serializer, session_serializer
from buncha_ai.auth.sessions import create_session_token, read_session_cookie
from buncha_ai.config import Settings, get_settings
from buncha_ai.engine_keys import (
    EngineKeyUnreadable,
    accepted_keys,
    active_key_id,
    decrypt_engine_key,
    encrypt_engine_key,
    needs_reencrypt,
    stored_key_id,
)
from buncha_ai.main import log_secret_config
from buncha_ai.models import ConnectMode, Server
from buncha_ai.proxy.transport import build_client
from buncha_ai.security import decrypt_secret, fernet_key, key_id, unwrap_key

SESSION = "session-secret-value"
ENGINE = "engine-secret-value"
OTHER_ENGINE = "rotated-engine-secret-value"
SECRET_EVENTS = {"engine_secret_unset", "ephemeral_session_secret", "session_secret_name_retired"}


@contextlib.contextmanager
def _settings(**values):
    """Set fields on the cached Settings instance, restoring them afterwards."""
    settings = get_settings()
    old = {key: getattr(settings, key) for key in values}
    for key, value in values.items():
        setattr(settings, key, value)
    try:
        yield
    finally:
        for key, value in old.items():
            setattr(settings, key, value)


def _refresh_serializers() -> None:
    """Cookie serializers are cached per process, so a secret change needs the caches dropped.

    Two, not three (#804): `lr_csrf` is an opaque random token, so there is no serializer for it and no
    cache to drop. `tests/test_cookie_forgery.py` asserts the module still exposes exactly these two.
    """
    session_serializer.cache_clear()
    flash_serializer.cache_clear()


@contextlib.contextmanager
def _split(session_secret: str = SESSION, engine_secret: str = ENGINE,
           previous: list[str] | None = None):
    """The shape a real deployment has: both secrets configured.

    The cookie serializers are rebuilt on the way in *and* out, so a test cannot read a cookie with
    a serializer left over from a secret that has already been restored.
    """
    try:
        with _settings(
            session_secret=session_secret, engine_secret=engine_secret,
            engine_secret_previous=previous or [], session_secret_is_ephemeral=False,
        ):
            _refresh_serializers()
            yield
    finally:
        _refresh_serializers()


def _close(client) -> None:
    asyncio.run(client.aclose())


def _read(token: str, epoch: int = 0) -> int | None:
    """Resolve a cookie against an epoch (#247): the epoch is a payload field, checked per read.

    The production reader takes the epoch from the request's own database row; these unit tests
    hand it in directly because they exercise the serializer, not the storage. The issue stamp it
    also returns (#276) is not what these tests are about, so it is dropped here.
    """
    resolved = asyncio.run(read_session_cookie(token, epoch))
    return resolved[0] if resolved is not None else None


# --------------------------------------------------------------------------- the split itself
def test_the_two_secrets_are_separate_fields_and_never_printed():
    """Each field exists, and neither survives a repr() — settings objects end up in logs."""
    fields = Settings.model_fields
    assert "session_secret" in fields
    assert "engine_secret" in fields
    assert "engine_secret_previous" in fields
    settings = Settings(session_secret="s3cret-session", engine_secret="s3cret-engine")
    assert "s3cret-session" not in repr(settings)
    assert "s3cret-engine" not in repr(settings)


def test_neither_secret_is_runtime_editable():
    """Secrets stay env-only, like the Gotify token (#111): never a Setting row, never the API."""
    from buncha_ai.settings_catalog import SETTING_LABELS
    from buncha_ai.settings_runtime import RUNTIME_SETTINGS

    # `session_epoch` (#247) is on this list too: it is a boot-time sign-out lever, not a knob,
    # and the `Setting` table is the wrong place for it — reset_runtime_settings() deletes rows.
    for key in ("secret_key", "session_secret", "engine_secret", "engine_secret_previous",
                "session_epoch"):
        assert key not in RUNTIME_SETTINGS
        assert key not in SETTING_LABELS


def test_the_session_secret_signs_cookies_and_the_engine_secret_does_not():
    with _split():
        token = create_session_token(7)
        stored = encrypt_engine_key("sk-engine-creds")
        assert _read(token) == 7
        assert decrypt_engine_key(stored) == "sk-engine-creds"

    with _split(session_secret="another-session-value"):
        # A cookie signed under the old session secret is refused, while the stored credential —
        # written under the engine secret — still reads. That is the split, asserted from both sides.
        assert _read(token) is None
        assert decrypt_engine_key(stored) == "sk-engine-creds"


# --------------------------------------------------------------------------- rotating one, not the other
def test_rotating_the_session_secret_logs_browsers_out_but_leaves_engine_keys_readable():
    """The whole point of the split: the browser damage and the credential damage are separable."""
    with _split():
        token = create_session_token(7)
        stored = encrypt_engine_key("sk-engine-creds")

    with _split(session_secret="a-new-session-secret"):
        assert _read(token) is None  # every browser is signed out
        assert decrypt_engine_key(stored) == "sk-engine-creds"  # nothing was orphaned


def test_rotating_the_engine_secret_breaks_stored_keys_but_not_sessions():
    with _split():
        token = create_session_token(7)
        stored = encrypt_engine_key("sk-engine-creds")

    with _split(engine_secret=OTHER_ENGINE):
        assert _read(token) == 7  # sessions are untouched
        with pytest.raises(EngineKeyUnreadable):
            decrypt_engine_key(stored)


def test_a_previous_engine_secret_stays_accepted_until_the_rotation_finishes():
    with _split():
        stored = encrypt_engine_key("sk-engine-creds")

    with _split(engine_secret=OTHER_ENGINE, previous=[ENGINE]):
        assert decrypt_engine_key(stored) == "sk-engine-creds"
        assert stored_key_id(stored) == key_id(ENGINE)
        assert needs_reencrypt(stored)  # readable, but due to move onto the new key

    with _split(engine_secret=OTHER_ENGINE):  # the accepted list dropped too early
        with pytest.raises(EngineKeyUnreadable):
            decrypt_engine_key(stored)


def test_the_active_key_is_the_engine_secret_when_one_is_configured():
    with _split():
        assert active_key_id() == key_id(ENGINE)
        with _settings(engine_secret=""):
            assert active_key_id() == key_id(SESSION)  # the legacy derivation (#247)


# --------------------------------------------------------------------------- the stored envelope
def test_a_stored_key_names_the_key_that_encrypted_it():
    with _split():
        stored = encrypt_engine_key("sk-engine-creds")
        key, ciphertext = unwrap_key(stored)
        assert key == key_id(ENGINE)
        assert ciphertext  # the payload is still a plain Fernet token
        assert decrypt_engine_key(stored) == "sk-engine-creds"
        # A row is only ever tried against the key it names — guessing secrets at a ciphertext
        # buys nothing and blurs the diagnosis.
        with pytest.raises(InvalidToken):
            decrypt_secret(OTHER_ENGINE, stored)


def test_a_row_written_before_the_split_still_reads():
    """Key version 0 is the derivation of the session secret, so the rename rewrites nothing."""
    legacy = Fernet(fernet_key(SESSION)).encrypt(b"sk-before-the-split").decode("ascii")
    assert not legacy.startswith("lrk1:")  # the pre-#247 shape: no marker at all
    with _split(engine_secret=ENGINE):
        assert stored_key_id(legacy) == key_id(SESSION)
        assert decrypt_engine_key(legacy) == "sk-before-the-split"
        assert needs_reencrypt(legacy)  # still coupled to the session secret until rewritten


def test_a_legacy_row_survives_a_session_secret_rotation_only_until_it_is_reencrypted():
    """The consequence of the compatibility rule, which the docs state: legacy rows ride the
    session secret, so the first thing after the upgrade is to re-encrypt them under a real
    `engine_secret`.
    """
    legacy = Fernet(fernet_key(SESSION)).encrypt(b"sk-before-the-split").decode("ascii")
    with _split(engine_secret=ENGINE):
        assert decrypt_engine_key(legacy) == "sk-before-the-split"
    with _split(session_secret="rotated-session-secret", engine_secret=ENGINE):
        with pytest.raises(EngineKeyUnreadable):
            decrypt_engine_key(legacy)


def test_an_unreadable_key_is_named_and_no_secret_is_leaked():
    with _split():
        stored = encrypt_engine_key("sk-engine-creds")

    with _split(engine_secret=OTHER_ENGINE):
        with pytest.raises(EngineKeyUnreadable) as exc:
            decrypt_engine_key(stored, server_id=3, server_name="gpu1")
        message = str(exc.value)
        assert "gpu1" in message
        assert key_id(ENGINE) in message  # the key id is public and is what the operator needs
        for secret in (SESSION, ENGINE, OTHER_ENGINE, "sk-engine-creds"):
            assert secret not in message


def test_a_stored_value_that_is_not_valid_ciphertext_is_reported_as_unreadable():
    with _split():
        garbage = f"lrk1:{key_id(ENGINE)}:not-a-fernet-token"
        with pytest.raises(EngineKeyUnreadable):
            decrypt_engine_key(garbage, server_name="gpu1")


def test_accepted_keys_covers_the_current_previous_and_legacy_derivations():
    with _split(previous=["older-engine-secret"]):
        assert set(accepted_keys()) == {key_id(SESSION), key_id(ENGINE), key_id("older-engine-secret")}


# --------------------------------------------------------------------------- the transport boundary
def test_build_client_raises_the_named_error_instead_of_a_bare_invalid_token():
    """The one call site that reads an engine credential must fail with a name (#247)."""
    with _split():
        stored = encrypt_engine_key("sk-engine-creds")

    with _split(engine_secret=OTHER_ENGINE):
        server = Server(
            owner_id=1, name="gpu1", connect_mode=ConnectMode.direct,
            engine_url="http://127.0.0.1:1", engine_api_key_enc=stored,
        )
        with pytest.raises(EngineKeyUnreadable) as exc:
            build_client(server)
        assert "gpu1" in str(exc.value)


def test_build_client_still_injects_a_readable_key():
    with _split():
        server = Server(
            owner_id=1, name="gpu1", connect_mode=ConnectMode.direct,
            engine_url="http://127.0.0.1:1", engine_api_key_enc=encrypt_engine_key("sk-live"),
        )
        client = build_client(server)
        try:
            assert client.headers.get("authorization") == "Bearer sk-live"
        finally:
            _close(client)


# --------------------------------------------------------------------------- the retired name
def test_the_retired_variable_still_seeds_the_session_secret(monkeypatch):
    """An upgrade must not silently drop a deployment's secret: unknown env names are ignored.

    `get_settings()` is cached, so the cache is dropped inside the patched environment and dropped
    again afterwards, leaving the suite's own settings to be rebuilt from the restored environment.
    """
    monkeypatch.setenv("BUNCHA_AI_SECRET_KEY", "legacy-deployment-secret")
    monkeypatch.delenv("BUNCHA_AI_SESSION_SECRET", raising=False)
    get_settings.cache_clear()
    try:
        settings = get_settings()
        assert settings.session_secret == "legacy-deployment-secret"
        assert settings.session_secret_from_legacy_name is True
    finally:
        get_settings.cache_clear()


def test_the_new_variable_wins_when_both_names_are_set(monkeypatch):
    monkeypatch.setenv("BUNCHA_AI_SECRET_KEY", "legacy-deployment-secret")
    monkeypatch.setenv("BUNCHA_AI_SESSION_SECRET", "current-deployment-secret")
    get_settings.cache_clear()
    try:
        settings = get_settings()
        assert settings.session_secret == "current-deployment-secret"
        assert settings.session_secret_from_legacy_name is False
    finally:
        get_settings.cache_clear()


def test_an_unset_session_secret_is_still_ephemeral_and_says_so(monkeypatch):
    """A dev instance with no secret still boots; the flag is what the startup warnings read."""
    monkeypatch.delenv("BUNCHA_AI_SESSION_SECRET", raising=False)
    monkeypatch.delenv("BUNCHA_AI_SECRET_KEY", raising=False)
    get_settings.cache_clear()
    try:
        settings = get_settings()
        assert settings.session_secret  # still generated, so a dev instance keeps working
        assert settings.session_secret_is_ephemeral is True
    finally:
        get_settings.cache_clear()


# --------------------------------------------------------------------------- startup wording
def _secret_warnings(settings: Settings) -> list[dict]:
    """Run the startup helper with the log pipeline captured, and return its secret-related lines."""
    import structlog

    with capture_logs() as logs:
        log_secret_config(settings, structlog.get_logger())
    return [entry for entry in logs if entry["event"] in SECRET_EVENTS]


def test_an_instance_without_an_engine_secret_warns_and_names_the_field():
    warnings = _secret_warnings(Settings(session_secret=SESSION, engine_secret=""))
    unreadable = [entry for entry in warnings if entry["event"] == "engine_secret_unset"]
    assert unreadable
    assert "BUNCHA_AI_ENGINE_SECRET" in unreadable[0]["note"]
    assert SESSION not in unreadable[0]["note"]  # the secret itself is never echoed


def test_an_ephemeral_session_secret_without_an_engine_secret_says_the_keys_die():
    settings = Settings(session_secret="", engine_secret="")
    settings.session_secret_is_ephemeral = True
    notes = [entry["note"] for entry in _secret_warnings(settings)]
    assert any("unreadable at the next restart" in note for note in notes)
    assert any("sessions will not survive a restart" in note for note in notes)


def test_the_retired_name_is_reported_at_startup():
    settings = Settings(session_secret=SESSION, engine_secret=ENGINE)
    settings.session_secret_from_legacy_name = True
    assert "session_secret_name_retired" in [entry["event"] for entry in _secret_warnings(settings)]


def test_a_fully_configured_instance_says_nothing_about_secrets():
    assert _secret_warnings(Settings(session_secret=SESSION, engine_secret=ENGINE)) == []
