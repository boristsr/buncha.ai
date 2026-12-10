"""The deletion vault (#293): what survives an erasure, for how long, and who may read it.

#292 decided that deletion *anonymizes* — tombstone username, email cleared, unverifiable hash — and
that is the right privacy rule with one hole: an abuse investigation opened the day after an account
is erased has nothing to investigate. #293 copies exactly the identity the cascade destroys into an
encrypted, bounded, admin-only table before destroying it.

What this file pins, in the order the ticket states its acceptance criteria:

* **The copy happens before the destruction.** A vault row written after `deactivate_user` would
  record a tombstone; the row holds the real username, email, source addresses and key labels while
  the live `User` row holds none of them.
* **Its own secret.** A row decrypts with `BUNCHA_AI_PII_SECRET` and refuses with another one — the
  refusal names the key id and returns nothing, so a restore under a different secret fails closed
  instead of reading as "nothing was kept".
* **Bounded, in three distinct ways.** `0` writes nothing; the window purges at the configured age;
  the 90-day ceiling binds even when the *environment* carries a larger number, so the purge cannot
  be talked into waiting longer. A held row never ages out, and only that row.
* **Reads are narrow and audited.** One route decrypts, it requires a stated reason, every read logs
  actor + subject + reason, and the identity appears in no listing page and no config export.
"""
from __future__ import annotations

import asyncio
import json
import os
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlmodel import SQLModel, select

from buncha_ai.admin.pii_vault import (
    MAX_ADDRESSES,
    VaultUnreadable,
    capture,
    collect_identity,
    get_row,
    purge_expired,
    read_identity,
    vault_enabled,
)
from buncha_ai.config import PII_RETENTION_CEILING_DAYS, get_settings, pii_retention_days
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ClientKey, DeletionVault, RequestLog, User, utcnow
from buncha_ai.security import decrypt_secret, key_id, sha256_hex
from buncha_ai.settings_runtime import BOUND_HELP, RUNTIME_SETTINGS

# Long set (#354): 9.8 s measured — each test pays real argon2 hashing for accounts and sign-ins.
pytestmark = pytest.mark.slow


ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
USER_PASS = "passw0rd123"
VAULT_SECRET = "vault-secret-under-test"
OTHER_SECRET = "a-different-pii-secret"
REASON = "abuse investigation: repeated scraping from one address"
REPO = Path(__file__).resolve().parents[1]


# --------------------------------------------------------------------------- harness
def _login_admin(client: TestClient) -> None:
    client.get("/login")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS,
              "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _admin() -> TestClient:
    client = TestClient(app)
    _login_admin(client)
    return client


def _create_user(username: str, *, email: str | None = None) -> int:
    with _admin() as admin:
        payload: dict[str, object] = {"username": username, "password": USER_PASS}
        if email:
            payload["email"] = email
        r = admin.post("/admin/api/v1/users", json=payload)
        assert r.status_code == 201, r.text
        return int(r.json()["id"])


def _vault_on(monkeypatch: pytest.MonkeyPatch, *, days: int = 30,
              secret: str = VAULT_SECRET) -> None:
    """Turn the vault on for one test: the window and the secret are the two independent switches."""
    settings = get_settings()
    monkeypatch.setattr(settings, "pii_secret", secret)
    monkeypatch.setattr(settings, "deleted_account_pii_retention_days", days)


def _vault_off(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "pii_secret", "")
    monkeypatch.setattr(settings, "deleted_account_pii_retention_days", 30)


def _seed_history(user_id: int, *, addresses: list[str], key_names: list[str]) -> None:
    """The account's traffic and credentials: the vault's address and label halves come from here."""

    async def _go() -> None:
        factory = get_session_factory()
        async with factory() as session:
            for ip in addresses:
                session.add(RequestLog(user_id=user_id, client_ip=ip, model_requested="m", status=200))
            for name in key_names:
                session.add(ClientKey(user_id=user_id, name=name,
                                      key_hash=sha256_hex(f"{user_id}-{name}"),
                                      key_prefix="sk-lr-v"))
            await session.commit()

    asyncio.run(_go())


def _delete(user_id: int) -> None:
    with _admin() as admin:
        r = admin.delete(f"/admin/api/v1/users/{user_id}")
        assert r.status_code == 204, r.text


def _rows(user_id: int) -> list[DeletionVault]:
    async def _go() -> list[DeletionVault]:
        factory = get_session_factory()
        async with factory() as session:
            return list((await session.exec(
                select(DeletionVault).where(DeletionVault.user_id == user_id)
            )).all())

    return asyncio.run(_go())


def _row(user_id: int) -> DeletionVault:
    rows = _rows(user_id)
    assert len(rows) == 1, f"expected one vault row, got {len(rows)}"
    return rows[0]


def _plain(row: DeletionVault, secret: str = VAULT_SECRET) -> str:
    return decrypt_secret(secret, row.pii_enc)


def _payload(row: DeletionVault, secret: str = VAULT_SECRET) -> dict[str, object]:
    return json.loads(_plain(row, secret))


def _live_user(user_id: int) -> User:
    async def _go() -> User:
        factory = get_session_factory()
        async with factory() as session:
            user = await session.get(User, user_id)
            assert user is not None
            return user

    return asyncio.run(_go())


def _collect(user_id: int) -> dict[str, object]:
    async def _go() -> dict[str, object]:
        factory = get_session_factory()
        async with factory() as session:
            user = await session.get(User, user_id)
            assert user is not None
            return await collect_identity(session, user)

    return asyncio.run(_go())


def _age(user_id: int, *, days: float) -> None:
    """Backdate the vault row, since the retention clock is what is under test."""

    async def _go() -> None:
        factory = get_session_factory()
        async with factory() as session:
            row = await get_row(session, user_id)
            assert row is not None
            row.created_at = utcnow() - timedelta(days=days)
            session.add(row)
            await session.commit()

    asyncio.run(_go())


def _purge() -> int:
    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            return await purge_expired(session)

    return asyncio.run(_go())


def _logs(capfd, events: set[str]) -> list[dict]:
    """Structured log lines this process wrote, filtered by event.

    Read from the captured file descriptor rather than `structlog.testing.capture_logs`: startup
    configures structlog with `cache_logger_on_first_use=True`, so a module-level logger is bound to
    the JSON writer on its first use and a later `capture_logs()` cannot intercept it. The JSON lines
    are what an operator greps for, so asserting those is the honest check (#247's pattern).
    """
    out: list[dict] = []
    for line in capfd.readouterr().out.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and entry.get("event") in events:
            out.append(entry)
    return out


def _status(user_id: int) -> tuple[int, dict[str, object]]:
    with _admin() as admin:
        r = admin.get(f"/admin/api/v1/users/{user_id}/pii-vault")
        return r.status_code, (r.json() if r.status_code == 200 else {})


def _identity(user_id: int, *, reason: str = REASON) -> tuple[int, str]:
    with _admin() as admin:
        r = admin.get(f"/admin/api/v1/users/{user_id}/pii-vault/identity",
                      params={"reason": reason})
        return r.status_code, r.text


def _hold(user_id: int, *, reason: str = "incident still open: coordinated scraping") -> int:
    with _admin() as admin:
        return admin.post(f"/admin/api/v1/users/{user_id}/pii-vault/hold",
                          json={"reason": reason}).status_code


def _clear_hold(user_id: int) -> int:
    with _admin() as admin:
        return admin.delete(f"/admin/api/v1/users/{user_id}/pii-vault/hold").status_code


# --------------------------------------------------------------------------- the copy, and its order
def test_an_erasure_writes_the_identity_it_is_about_to_destroy(monkeypatch):
    """The vault row holds the pre-anonymized identity; the live row holds none of it."""
    _vault_on(monkeypatch)
    uid = _create_user("vault-subject", email="subject@example.com")
    _seed_history(uid, addresses=["10.1.1.1", "10.2.2.2"], key_names=["scraper", "laptop"])

    _delete(uid)

    live = _live_user(uid)
    assert live.email is None
    assert not live.is_active and not live.is_admin
    assert live.deleted_at is not None
    assert "vault-subject" not in live.username and "subject@example.com" not in live.username

    payload = _payload(_row(uid))
    assert payload["username"] == "vault-subject"
    assert payload["email"] == "subject@example.com"
    assert set(payload["addresses"] or ()) == {"10.1.1.1", "10.2.2.2"}
    assert sorted(payload["key_labels"] or []) == ["laptop", "scraper"]
    assert payload["counts"] == {"servers": 0, "profiles": 0, "keys": 2, "requests": 2}


def test_the_row_is_ciphertext_and_names_the_key_that_made_it(monkeypatch):
    """Nothing readable at rest: the username appears only inside the encrypted payload."""
    _vault_on(monkeypatch)
    uid = _create_user("vault-cipher", email="cipher@example.com")
    _delete(uid)

    row = _row(uid)
    assert row.pii_enc.startswith("lrk1:")
    assert "vault-cipher" not in row.pii_enc and "cipher@example.com" not in row.pii_enc
    assert row.key_ref == key_id(VAULT_SECRET)


def test_the_stored_identity_is_identity_and_address_only(monkeypatch):
    """A vault row says *who* an account was, never what it asked for (#293's own rule)."""
    _vault_on(monkeypatch)
    uid = _create_user("vault-scope", email="scope@example.com")
    _seed_history(uid, addresses=["10.3.3.3"], key_names=["k1"])

    payload = _collect(uid)
    assert set(payload) == {"username", "email", "addresses", "key_labels", "counts"}
    assert set(payload["counts"] or {}) == {"servers", "profiles", "keys", "requests"}


def test_the_address_list_is_bounded_to_the_recent_ones(monkeypatch):
    """An investigation wants "where did this come from", which is a handful of addresses."""
    _vault_on(monkeypatch)
    uid = _create_user("vault-many-addrs", email="many@example.com")
    _seed_history(uid, addresses=[f"10.9.{i // 256}.{i % 256}" for i in range(MAX_ADDRESSES + 12)],
                  key_names=[])

    assert len(_collect(uid)["addresses"] or []) == MAX_ADDRESSES


def test_the_copy_only_reads_the_live_row(monkeypatch):
    """`capture` runs before `deactivate_user`, and it changes nothing on the account itself.

    The ordering claim that matters is that the gathered payload is the *live* identity: a copy taken
    after the cascade would read back the tombstone, which is the failure this ticket exists to stop.
    """
    _vault_on(monkeypatch)
    uid = _create_user("vault-order", email="order@example.com")

    async def _go() -> tuple[str, str]:
        factory = get_session_factory()
        async with factory() as session:
            user = await session.get(User, uid)
            assert user is not None
            row = await capture(session, user)
            assert row is not None
            after = await session.get(User, uid)
            assert after is not None
            return json.loads(_plain(row))["username"], after.username

    copied, live_name = asyncio.run(_go())
    assert copied == "vault-order"
    assert live_name == "vault-order", "capture must not touch the account row it is reading"


# --------------------------------------------------------------------------- the two switches
def test_no_secret_means_no_row_and_erasure_is_the_plain_anonymize(monkeypatch, capfd):
    """The documented default: losing the investigation trail is the safe failure, plaintext is not."""
    _vault_off(monkeypatch)
    assert vault_enabled(get_settings()) is False
    uid = _create_user("vault-no-secret", email="gone@example.com")

    _delete(uid)

    assert _rows(uid) == []
    skipped = _logs(capfd, {"pii_vault_skipped"})
    assert skipped and skipped[-1]["reason"] == "BUNCHA_AI_PII_SECRET unset"


def test_zero_window_writes_nothing_and_purges_what_exists(monkeypatch):
    """`0` disables the vault: no new row, and a row already written is due immediately."""
    _vault_on(monkeypatch, days=30)
    uid = _create_user("vault-zero", email="zero@example.com")
    _delete(uid)
    assert len(_rows(uid)) == 1

    monkeypatch.setattr(get_settings(), "deleted_account_pii_retention_days", 0)
    assert vault_enabled(get_settings()) is False

    uid2 = _create_user("vault-zero-2", email="zero2@example.com")
    _delete(uid2)
    assert _rows(uid2) == [], "a disabled vault writes nothing for a new erasure"

    assert _purge() >= 1, "switching the window off means the existing rows go now"
    assert _rows(uid) == []


def test_the_ceiling_refuses_a_runtime_write_above_90_days():
    """The refusal is a sentence an operator can act on, not an arithmetic bound."""
    try:
        with _admin() as admin:
            r = admin.put("/admin/api/v1/settings", json={"deleted_account_pii_retention_days": 91})
            assert r.status_code == 422, r.text
            assert str(PII_RETENTION_CEILING_DAYS) in r.text
            assert "hold" in r.text, "the refusal should say what to do instead of raising the window"
            assert admin.put("/admin/api/v1/settings",
                             json={"deleted_account_pii_retention_days": 90}).status_code == 200
            assert admin.put("/admin/api/v1/settings",
                             json={"deleted_account_pii_retention_days": 0}).status_code == 200
        assert "deleted_account_pii_retention_days" in BOUND_HELP
        assert "deleted_account_pii_retention_days" in RUNTIME_SETTINGS
    finally:
        # A persisted override survives the test and is re-applied on every later startup, which
        # would leave the rest of this module with a vault switched off.
        with _admin() as admin:
            admin.put("/admin/api/v1/settings", json={"deleted_account_pii_retention_days": None})


def test_the_ceiling_binds_the_environment_value_too(monkeypatch):
    """An env value above the ceiling must not make the purge wait longer (#293's rule)."""
    monkeypatch.setattr(get_settings(), "deleted_account_pii_retention_days", 365)
    assert pii_retention_days(get_settings()) == PII_RETENTION_CEILING_DAYS

    _vault_on(monkeypatch, days=365)
    uid = _create_user("vault-ceiling", email="ceiling@example.com")
    _delete(uid)
    _age(uid, days=PII_RETENTION_CEILING_DAYS + 5)
    assert _purge() >= 1, "a row past the ceiling must purge whatever the setting says"
    assert _rows(uid) == []


# --------------------------------------------------------------------------- the clock
def test_a_row_survives_its_window_and_purges_at_it(monkeypatch):
    _vault_on(monkeypatch, days=30)
    uid = _create_user("vault-clock", email="clock@example.com")
    _delete(uid)

    _age(uid, days=29)
    _purge()
    assert len(_rows(uid)) == 1, "a row inside its window is not due yet"

    _age(uid, days=31)
    _purge()
    assert _rows(uid) == []


def test_a_held_row_never_purges_and_clearing_it_restores_aging(monkeypatch):
    """The hold is per subject: keeping one incident's evidence must not keep everyone's."""
    _vault_on(monkeypatch, days=30)
    keep = _create_user("vault-held", email="held@example.com")
    release = _create_user("vault-released", email="released@example.com")
    _delete(keep)
    _delete(release)
    _age(keep, days=200)
    _age(release, days=200)

    assert _hold(keep) == 200
    code, body = _status(keep)
    assert code == 200 and body["held"] is True
    assert body["expires_at"] is None, "a date the purge will ignore would be a lie"
    assert body["hold_by"] == ADMIN_USER and body["hold_reason"]

    _purge()
    assert len(_rows(keep)) == 1, "a held row is not purged however old it is"
    assert _rows(release) == [], "the unheld row on the same clock does go"

    assert _clear_hold(keep) == 200
    code, body = _status(keep)
    assert code == 200 and body["held"] is False and body["expires_at"]
    _purge()
    assert _rows(keep) == [], "clearing the hold puts the row back on the ordinary clock"


def test_a_hold_is_logged_and_named_on_the_row(monkeypatch, capfd):
    """The hold is the escape valve, so it has to be explainable afterwards (#293)."""
    _vault_on(monkeypatch)
    uid = _create_user("vault-hold-log", email="holdlog@example.com")
    _delete(uid)

    assert _hold(uid, reason="incident open: credential sharing") == 200
    held = _logs(capfd, {"pii_vault_held"})
    assert held and held[-1]["user_id"] == uid and held[-1]["actor_name"] == ADMIN_USER
    assert held[-1]["reason"] == "incident open: credential sharing"

    assert _clear_hold(uid) == 200
    row = _row(uid)
    assert row.hold is False and row.hold_reason is None and row.hold_by is None


def test_the_purge_count_is_reported_by_the_retention_loop(monkeypatch):
    """#293's acceptance: the vault's removals appear in the same report as the other tables."""
    from buncha_ai.monitor.retention import prune_expired

    _vault_on(monkeypatch, days=30)
    uid = _create_user("vault-report", email="report@example.com")
    _delete(uid)
    _age(uid, days=40)

    counts = asyncio.run(prune_expired())
    assert counts["deletion_vault"] >= 1
    assert {"request_log", "server_metrics", "response_state"} <= set(counts)


# --------------------------------------------------------------------------- reading it
def test_the_status_route_says_what_exists_without_the_secret(monkeypatch):
    """Existence, age, expiry, reads — enough to decide whether to decrypt, with nothing decrypted."""
    _vault_on(monkeypatch)
    uid = _create_user("vault-status", email="status@example.com")
    _delete(uid)

    code, body = _status(uid)
    assert code == 200
    assert body["user_id"] == uid and body["readable"] is True
    assert body["retention_days"] == 30 and body["ceiling_days"] == PII_RETENTION_CEILING_DAYS
    assert body["key_ref"] == key_id(VAULT_SECRET) and body["read_count"] == 0
    assert "vault-status" not in json.dumps(body)
    assert "status@example.com" not in json.dumps(body)


def test_the_identity_route_decrypts_for_an_admin_who_states_a_reason(monkeypatch, capfd):
    _vault_on(monkeypatch)
    uid = _create_user("vault-read", email="read@example.com")
    _seed_history(uid, addresses=["10.4.4.4"], key_names=["only-key"])
    _delete(uid)

    code, text = _identity(uid)
    assert code == 200, text
    body = json.loads(text)
    assert body["username"] == "vault-read" and body["email"] == "read@example.com"
    assert body["addresses"] == ["10.4.4.4"] and body["key_labels"] == ["only-key"]
    assert body["status"]["read_count"] == 1

    read = _logs(capfd, {"pii_vault_read"})
    assert read and read[-1]["user_id"] == uid
    assert read[-1]["actor_name"] == ADMIN_USER and read[-1]["reason"] == REASON


def test_a_read_needs_a_reason_and_the_reason_is_bounded(monkeypatch):
    """3-300 characters: "because" is not an acceptable reason to read somebody's erased identity."""
    _vault_on(monkeypatch)
    uid = _create_user("vault-reason", email="reason@example.com")
    _delete(uid)

    with _admin() as admin:
        assert admin.get(f"/admin/api/v1/users/{uid}/pii-vault/identity").status_code == 422
        assert admin.get(f"/admin/api/v1/users/{uid}/pii-vault/identity",
                         params={"reason": "x"}).status_code == 422
        assert admin.get(f"/admin/api/v1/users/{uid}/pii-vault/identity",
                         params={"reason": "y" * 301}).status_code == 422
        assert admin.post(f"/admin/api/v1/users/{uid}/pii-vault/hold",
                          json={"reason": "x"}).status_code == 422
    assert _row(uid).read_count == 0, "a refused request is not a read"


def test_every_read_counts_even_when_it_cannot_decrypt(monkeypatch):
    """A failed attempt is a fact worth seeing, so the count moves on failure too."""
    _vault_on(monkeypatch)
    uid = _create_user("vault-count", email="count@example.com")
    _delete(uid)

    monkeypatch.setattr(get_settings(), "pii_secret", OTHER_SECRET)
    assert _identity(uid)[0] == 409 and _row(uid).read_count == 1
    assert _identity(uid)[0] == 409 and _row(uid).read_count == 2


def test_a_secret_that_does_not_match_fails_closed(monkeypatch, capfd):
    """A restore under another secret reads as a refusal with the key id, never as plaintext or "none"."""
    _vault_on(monkeypatch)
    uid = _create_user("vault-restore", email="restore@example.com")
    _delete(uid)

    monkeypatch.setattr(get_settings(), "pii_secret", OTHER_SECRET)
    code, text = _identity(uid)
    assert code == 409
    assert "restore@example.com" not in text and "vault-restore" not in text
    assert key_id(VAULT_SECRET) in text, "the operator's question is which secret this wants"
    assert "BUNCHA_AI_PII_SECRET" in text
    _identity(uid)
    assert _logs(capfd, {"pii_vault_unreadable"})

    code, body = _status(uid)
    assert code == 200 and body["readable"] is False

    # Back on the original secret the same row is readable again: the failed read destroyed nothing.
    monkeypatch.setattr(get_settings(), "pii_secret", VAULT_SECRET)
    assert _identity(uid)[0] == 200


def test_a_mismatched_secret_raises_the_typed_error_not_a_bare_invalid_token(monkeypatch):
    """A bare `InvalidToken` reaching a 500 is the failure #247 already documented once (#293)."""
    _vault_on(monkeypatch)
    uid = _create_user("vault-exc", email="exc@example.com")

    async def _write() -> None:
        factory = get_session_factory()
        async with factory() as session:
            user = await session.get(User, uid)
            assert user is not None
            assert await capture(session, user) is not None
            await session.commit()

    asyncio.run(_write())
    monkeypatch.setattr(get_settings(), "pii_secret", OTHER_SECRET)

    async def _read() -> str:
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            assert admin is not None
            try:
                await read_identity(session, uid, admin, REASON)
            except VaultUnreadable as exc:
                return str(exc)
            raise AssertionError("expected VaultUnreadable, got a plaintext read")

    message = asyncio.run(_read())
    assert "does not match" in message and key_id(VAULT_SECRET) in message


def test_only_an_admin_may_reach_any_vault_route(monkeypatch):
    """A vault row is PII about somebody who can no longer administer anything, so ownership has
    nothing to grant: the operator investigating them is the only legitimate caller."""
    _vault_on(monkeypatch)
    uid = _create_user("vault-target", email="target@example.com")
    _delete(uid)

    _create_user("vault-plain-user")
    with TestClient(app) as visitor:
        visitor.get("/login")
        r = visitor.post(
            "/login",
            data={"username": "vault-plain-user", "password": USER_PASS,
                  "csrf_token": visitor.cookies.get("lr_csrf")},
            follow_redirects=False,
        )
        assert r.status_code == 303
        assert visitor.get(f"/admin/api/v1/users/{uid}/pii-vault").status_code == 403
        assert visitor.get(f"/admin/api/v1/users/{uid}/pii-vault/identity",
                           params={"reason": REASON}).status_code == 403
        assert visitor.post(f"/admin/api/v1/users/{uid}/pii-vault/hold",
                            json={"reason": "not mine to decide"}).status_code == 403
        assert visitor.delete(f"/admin/api/v1/users/{uid}/pii-vault/hold").status_code == 403

    with TestClient(app) as anon:
        assert anon.get(f"/admin/api/v1/users/{uid}/pii-vault").status_code == 401


def test_no_row_is_reported_as_no_row_with_its_reason(monkeypatch):
    """`0`-window and already-purged both mean "nothing to read" — 404, and the detail says so."""
    _vault_off(monkeypatch)
    uid = _create_user("vault-none", email="none@example.com")
    _delete(uid)

    code, body = _status(uid)
    assert code == 404 and body == {}
    with _admin() as admin:
        detail = admin.get(f"/admin/api/v1/users/{uid}/pii-vault").json()["detail"]
        assert "retention window" in detail or "vault was off" in detail
        assert admin.get(f"/admin/api/v1/users/{uid}/pii-vault/identity",
                         params={"reason": REASON}).status_code == 404
        assert admin.post(f"/admin/api/v1/users/{uid}/pii-vault/hold",
                          json={"reason": "nothing to hold"}).status_code == 404
        assert admin.delete(f"/admin/api/v1/users/{uid}/pii-vault/hold").status_code == 404


def test_an_unknown_account_is_404_rather_than_a_vault_shaped_answer(monkeypatch):
    _vault_on(monkeypatch)
    assert _status(999_999)[0] == 404
    assert _identity(999_999)[0] == 404


# --------------------------------------------------------------------------- nowhere else
def test_the_identity_is_absent_from_the_config_export(monkeypatch):
    """The export is a document you can paste into a ticket or a repository, so it carries no PII."""
    _vault_on(monkeypatch)
    uid = _create_user("vault-export", email="export@example.com")
    _seed_history(uid, addresses=["10.5.5.5"], key_names=["labeled-key"])
    _delete(uid)

    with _admin() as admin:
        for url in ("/admin/api/v1/config", "/admin/api/v1/config?format=yaml"):
            r = admin.get(url)
            assert r.status_code == 200, r.text
            assert "vault-export" not in r.text
            assert "export@example.com" not in r.text
            assert "labeled-key" not in r.text
            assert "deletionvault" not in r.text.lower() and "pii" not in r.text.lower()


def test_the_users_page_still_shows_the_anonymized_projection(monkeypatch):
    """Nothing decrypts into a listing: the page shows the tombstone and no vault field (#293)."""
    _vault_on(monkeypatch)
    uid = _create_user("vault-page", email="page@example.com")
    _seed_history(uid, addresses=["10.6.6.6"], key_names=["page-key"])
    _delete(uid)

    with _admin() as admin:
        page = admin.get("/users").text
        assert str(uid) in page, "the tombstone row is still listed"
        assert "vault-page" not in page
        assert "page@example.com" not in page
        assert "10.6.6.6" not in page and "page-key" not in page


def test_no_page_and_no_export_touches_the_table():
    """The vault has exactly one decrypting surface: the REST route, and no panel renders it."""
    web_source = (REPO / "packages/router/src/buncha_ai/admin/web.py").read_text(encoding="utf-8")
    assert "pii_vault" not in web_source and "DeletionVault" not in web_source, (
        "an admin page that renders vault rows would put PII in a listing (#293's rule)"
    )
    export_source = (REPO / "packages/router/src/buncha_ai/admin/config_io.py").read_text(
        encoding="utf-8")
    assert "DeletionVault" not in export_source and "pii_vault" not in export_source
    for template in (REPO / "packages/router/src/buncha_ai/templates").glob("*.html"):
        assert "pii-vault" not in template.read_text(encoding="utf-8"), template.name


def test_the_settings_catalog_documents_both_fields():
    """A field nobody can see is a field nobody can use (#303's exhaustive-reference rule)."""
    from buncha_ai import settings_catalog

    assert settings_catalog.SETTING_LABELS["deleted_account_pii_retention_days"]
    assert settings_catalog.SETTING_MEANINGS["deleted_account_pii_retention_days"]
    assert settings_catalog.SETTING_MEANINGS["pii_secret"]
    assert settings_catalog.default_text("deleted_account_pii_retention_days") == "30"
    assert settings_catalog.default_text("pii_secret") == "unset"

    reference = (REPO / "docs" / "settings.md").read_text(encoding="utf-8")
    assert "| `deleted_account_pii_retention_days` |" in reference
    assert "| `pii_secret` |" in reference
    assert "`BUNCHA_AI_PII_SECRET`" in reference

    deployment = (REPO / "docs" / "deployment.md").read_text(encoding="utf-8")
    assert "| `BUNCHA_AI_PII_SECRET` |" in deployment, "a boot-only secret needs its env row (#291)"


def test_the_erasure_documentation_says_purged_is_not_never_existed():
    """The sentence an erasure request turns on, in the security guide (#293's stated consequence)."""
    security = (REPO / "docs/security.md").read_text(encoding="utf-8")
    assert "deletion vault" in security
    assert "never existed" in security
    assert "90" in security and "30 days" in security


# --------------------------------------------------------------------------- the schema
def test_the_table_is_declared_with_the_columns_the_purge_needs():
    """`hold` and `created_at` are what the purge's predicate reads; both must be real columns."""
    table = SQLModel.metadata.tables["deletionvault"]
    assert {"user_id", "pii_enc", "key_ref", "created_at", "hold", "hold_reason", "hold_by",
            "held_at", "read_count", "last_read_at"} <= set(table.columns.keys())
    assert table.columns["pii_enc"].nullable is False
    assert table.columns["hold"].nullable is False
    assert table.columns["hold_reason"].nullable is True


def test_the_revision_chain_stays_linear():
    """One head, no fork: a revision that branches the chain, or a head left behind beside it, is what
    this catches.

    `head_revision()` is the guard — it raises `SchemaSkewError` when `get_heads()` returns more than one,
    the same condition that makes `alembic upgrade head` refuse to pick a branch.

    What used to sit beside it was a second copy of the tip as a literal. The tip is pinned in
    `tests/test_warm_gate_ledger.py`, which every commit runs; this module is `slow`, so #569 adding
    `d3a8c6f2b9e4` left this copy stale and nothing in the inner loop saw it (#635). One fact, pinned in
    one place. Every revision's *place* in the order is guarded there too.
    """
    from buncha_ai.schema_gate import SchemaSkewError, head_revision

    try:
        tip = head_revision()
    except SchemaSkewError as exc:  # more than one head, which is the failure this file guards
        pytest.fail(f"the revision chain has forked: {exc}")
    assert tip, f"no revision chain visible: {tip!r}"
