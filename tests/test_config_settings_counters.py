"""#782: a config import says what it left alone in the `settings` section.

Every other section of the config document has carried a `*_skipped` since #243 — `servers_skipped`,
`costs_skipped`, `capabilities_skipped` — and #336 later added the counters that name each refused
entry. The settings section did not: a row the write refused (an unknown key, a value outside its
bounds, a pair rule from #208) went only to the log, so an import that applied three of twelve lines
answered `settings: 3` and said nothing about the nine. That is the opposite of how every other
refusal here reports, and the worst case is the one #666 measured: a document full of values this
router refuses is indistinguishable from a document that changed nothing.

Two counters are added, and both are *beside* the existing numbers rather than inside them:

* `settings_rows_skipped` / `settings_rows_skipped_reasons` — rows the write refused, each with the
  sentence that refused it. Named so rather than `settings_skipped`, because that key is #336's
  **section** flag: it is 1 when a scoped caller is refused the whole section and no row is attempted.
  One key for both would make "nine rows refused" and "this section is not mine to touch" one number.
* `settings_unchanged` — rows that landed on the value already in force. A subset of `settings`, the
  shape #279 gave `posture_applied`, so re-importing onto a box that already matches reports that
  instead of the same figure an import onto a cold box reports.

Assertions run in the directions that keep the old meanings: a posture row refused by #279 is still
`posture_skipped` only, a scoped call still reports the section flag and attempts nothing, and the
credential rules still hold — a credential is never reported as unchanged (its write stores fresh
ciphertext for the same secret), and no refusal sentence in the response quotes a secret.
"""
from __future__ import annotations

import asyncio
import os
import uuid
from pathlib import Path

from fastapi.testclient import TestClient
from sqlmodel import SQLModel, select

from buncha_ai.admin.config_io import _apply_settings, import_result
from buncha_ai.auth.tokens import hash_token
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import AdminApiToken, User
from buncha_ai.security import hash_password
from buncha_ai.settings_runtime import (
    SECRET_RUNTIME_SETTINGS,
    SECRET_VALUE_MAX_CHARS,
    get_runtime_overrides,
    reset_runtime_settings,
)

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
USER_PASS = "passw0rd123"
REPO = Path(__file__).resolve().parents[1]

# A key that is a plain tuning knob: bool, not one of #279's three posture keys, so a row written
# here cannot be confused with a posture decision on its way through the same loop. Its default is
# False, which matters to the unchanged assertions below: writing `True` is a move on a clean box,
# so `settings_unchanged` starting at 0 is measuring the write rather than a value that already
# matched. (The telemetry switch beside it defaults to True, and reading a test off that default is
# how an assertion like "a fresh import changes everything" quietly becomes "…changes one thing".)
SWITCH = "conv_shadow_enabled"
NUMERIC = "pin_ttl_s"          # int, bounds 1..86_400
FLOAT_KEY = "queue_wait_timeout_s"  # float, bounds 0..3600
ANON = "allow_anonymous_access"
ANON_CAP = "rate_limit_per_ip_unauth_per_min"


def _ensure_admin() -> None:
    async def _go() -> None:
        async with get_engine().begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
        async with get_session_factory()() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            if admin is None:
                session.add(User(username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS),
                                 is_admin=True))
                await session.commit()

    asyncio.run(_go())


def _login(client: TestClient) -> None:
    client.get("/login")
    csrf = client.cookies.get("lr_csrf")
    assert client.post("/login", data={"username": ADMIN_USER, "password": ADMIN_PASS,
                                       "csrf_token": csrf}, follow_redirects=False).status_code == 303


def _import(client: TestClient, doc: dict) -> dict:
    r = client.post("/admin/api/v1/config?format=json", json=doc)
    assert r.status_code == 200, r.text
    return r.json()


def _clean() -> None:
    asyncio.run(reset_runtime_settings())


def _overrides() -> dict:
    return asyncio.run(get_runtime_overrides())


def _seed_user_with_token() -> str:
    """A non-admin account and its bearer token, for the scoped door (#336)."""
    async def _go() -> str:
        raw = f"lr-782-test-{uuid.uuid4().hex}"
        async with get_session_factory()() as session:
            user = User(username=f"op-{uuid.uuid4().hex[:8]}",
                        password_hash=hash_password(USER_PASS), is_admin=False)
            session.add(user)
            await session.commit()
            await session.refresh(user)
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            assert admin is not None and admin.id is not None
            session.add(AdminApiToken(user_id=user.id, created_by=admin.id, name="782-scoped",
                                      token_hash=hash_token(raw)))
            await session.commit()
        return raw

    return asyncio.run(_go())


# --------------------------------------------------------------------------- always present
def test_both_new_counters_exist_on_every_answer_whether_or_not_anything_was_refused():
    """#286's rule for a new counter: present always, so `0` means "nothing refused" and not "silent".

    A key that appears only when something went wrong is worse than no key: a script reading a
    successful import cannot tell a router that reports refusals from one that does not.
    """
    _ensure_admin()
    _clean()
    with TestClient(app) as client:
        _login(client)
        body = _import(client, {"servers": []})
        assert body["settings_rows_skipped"] == 0
        assert body["settings_rows_skipped_reasons"] == {}
        assert body["settings_unchanged"] == 0
        # And on the seed document, which runs no model sections at all: one builder, two callers.
        seed = import_result(model_sections=False)
        assert {"settings_rows_skipped", "settings_rows_skipped_reasons", "settings_unchanged"} <= seed.keys()


# --------------------------------------------------------------------------- what was refused
def test_a_row_the_write_refused_is_counted_and_named():
    """Each refusal shape #782 measured, counted once, with the sentence the write raised."""
    _ensure_admin()
    cases = [
        ({"no_such_setting": 1}, "no_such_setting"),
        ({NUMERIC: 0}, "must be >="),                     # below the key's own bound
        ({NUMERIC: 1_000_000}, "must be <="),             # above it
        ({FLOAT_KEY: "NaN"}, "finite number"),            # #666's stored-poison value
        ({SWITCH: "banana"}, "boolean"),                  # #779's vocabulary
        ({NUMERIC: "banana"}, "invalid literal"),         # not a number at all
    ]
    for doc, needle in cases:
        _clean()
        with TestClient(app) as client:
            _login(client)
            body = _import(client, {"settings": doc})
            key = next(iter(doc))
            assert body["settings"] == 0, f"{doc}: {body}"
            assert body["settings_rows_skipped"] == 1, f"{doc}: {body}"
            reason = body["settings_rows_skipped_reasons"][key]
            assert needle in reason, f"{doc}: reason {reason!r} does not say {needle!r}"


def test_a_pair_rule_refusal_is_counted_with_the_rule_that_refused_it():
    """#208's refusal is the one the old code logged and reported nowhere else."""
    _ensure_admin()
    _clean()
    with TestClient(app) as client:
        _login(client)
        # Turning the cap off is legal while keyless access is off; turning access on afterwards is not.
        assert _import(client, {"settings": {ANON_CAP: 0}})["settings"] == 1
        body = _import(client, {"settings": {ANON: True}})
        assert body["settings"] == 0
        assert body["settings_rows_skipped"] == 1
        reason = body["settings_rows_skipped_reasons"][ANON]
        assert ANON_CAP in reason and "address cap" in reason, reason


def test_a_refused_row_does_not_stop_the_rows_around_it():
    """The atomic rule (#243) is unchanged: one bad line, the rest of the section still applies."""
    _ensure_admin()
    _clean()
    with TestClient(app) as client:
        _login(client)
        body = _import(client, {"settings": {NUMERIC: 42, "no_such_setting": 1, SWITCH: True}})
        assert body["settings"] == 2, body
        assert body["settings_rows_skipped"] == 1
        assert list(body["settings_rows_skipped_reasons"]) == ["no_such_setting"]
        assert _overrides()[NUMERIC] == 42


def test_the_two_counts_account_for_every_row_the_section_named():
    """`settings` + `settings_rows_skipped` is the section's row count — nothing lands uncounted."""
    _ensure_admin()
    _clean()
    doc = {"settings": {NUMERIC: 30, SWITCH: True, "no_such_setting": 1, FLOAT_KEY: "NaN"}}
    with TestClient(app) as client:
        _login(client)
        body = _import(client, doc)
        assert body["settings"] + body["settings_rows_skipped"] == len(doc["settings"]), body


def test_a_refusal_sentence_is_capped_so_a_value_cannot_fill_the_response():
    """The reason is the write's own sentence, truncated rather than echoed whole.

    The worst shape here is a long key name: `UnknownSettingError` stringifies to the key, so an
    unbounded reason would put the caller's 300-character typo in the response for every reader of
    the audit trail to sort through.
    """
    _ensure_admin()
    _clean()
    long_key = "x" * 260
    with TestClient(app) as client:
        _login(client)
        body = _import(client, {"settings": {long_key: 1}})
        reason = body["settings_rows_skipped_reasons"][long_key]
        assert len(reason) == 200, len(reason)


# --------------------------------------------------------------------------- what changed nothing
def test_a_row_that_lands_on_the_value_already_in_force_is_reported_as_unchanged():
    """The declarative use of this document: re-importing a fleet that already matches."""
    _ensure_admin()
    _clean()
    with TestClient(app) as client:
        _login(client)
        first = _import(client, {"settings": {NUMERIC: 77, SWITCH: True}})
        assert (first["settings"], first["settings_unchanged"]) == (2, 0), first
        again = _import(client, {"settings": {NUMERIC: 77, SWITCH: True}})
        assert (again["settings"], again["settings_unchanged"]) == (2, 2), again
        assert again["settings_rows_skipped"] == 0
        assert _overrides()[NUMERIC] == 77


def test_an_unchanged_row_is_still_written_so_the_count_means_in_effect(monkeypatch):
    """#784's ruling, on the half no response field can show.

    `settings` counting an unchanged row is the confirmation it promises — *every setting in this
    document is now in force* — only while the row really was written. A later change that skipped the
    write and kept the count would leave every response byte identical, and the re-import assertions
    above would still pass, because they read the counters. So this checks the write. The ruling accepts
    what that costs (one `UPDATE` per unchanged row, `updated_at` moving with identical content, and
    #277's guard reconciliation running for a switch that did not move), which is precisely the cost an
    optimisation would come back to remove.
    """
    _ensure_admin()
    _clean()
    from buncha_ai.admin import config_io

    written: list[str] = []
    real = config_io.set_runtime_setting

    async def spy(key, value, **kwargs):
        written.append(key)
        return await real(key, value, **kwargs)

    monkeypatch.setattr(config_io, "set_runtime_setting", spy)
    with TestClient(app) as client:
        _login(client)
        _import(client, {"settings": {NUMERIC: 42, SWITCH: True}})
        written.clear()
        again = _import(client, {"settings": {NUMERIC: 42, SWITCH: True}})

    assert (again["settings"], again["settings_unchanged"]) == (2, 2), again
    assert sorted(written) == sorted([NUMERIC, SWITCH]), (
        f"the re-import wrote {written}: an unchanged row has to reach the write, or `settings` reports "
        "a confirmation this door did not deliver (#784)"
    )


def test_a_row_written_onto_its_env_default_is_still_only_unchanged():
    """A value with no override row is "in force" too, so a cold box agrees with a warm one."""
    _ensure_admin()
    _clean()
    from buncha_ai.config import Settings

    default = getattr(Settings(), NUMERIC)
    assert default not in _overrides(), "the default should not be an override row after a reset"
    with TestClient(app) as client:
        _login(client)
        body = _import(client, {"settings": {NUMERIC: default}})
        assert body["settings"] == 1 and body["settings_unchanged"] == 1, body


def test_a_row_that_moves_reports_no_unchanged_row():
    """The counter is not a synonym for `settings`: it is the part that did not move."""
    _ensure_admin()
    _clean()
    with TestClient(app) as client:
        _login(client)
        body = _import(client, {"settings": {NUMERIC: 500, SWITCH: True}})
        assert body["settings"] == 2 and body["settings_unchanged"] == 0, body


def test_a_mixed_section_separates_the_rows_that_moved_from_the_rows_that_did_not():
    _ensure_admin()
    _clean()
    with TestClient(app) as client:
        _login(client)
        _import(client, {"settings": {NUMERIC: 21, SWITCH: True}})
        body = _import(client, {"settings": {NUMERIC: 21, SWITCH: False}})
        assert body["settings"] == 2, body
        assert body["settings_unchanged"] == 1, body


# --------------------------------------------------------------------------- the old meanings hold
def test_a_posture_row_refused_by_279_is_still_only_posture_skipped():
    """Not folded into the new counter: one number for two different reasons would be worse.

    #279's docstring says `posture_skipped` rows are counted nowhere else, and `settings_rows_skipped`
    answers "the write refused this row", which a posture refusal is not — the value is fine, the call
    did not acknowledge the move.
    """
    _ensure_admin()
    _clean()
    with TestClient(app) as client:
        _login(client)
        _import(client, {"settings": {"cookie_secure": True}})
        body = _import(client, {"settings": {"cookie_secure": False}})
        assert body["posture_skipped"] == 1, body
        assert body["settings"] == 0
        assert body["settings_rows_skipped"] == 0, body
        assert body["settings_rows_skipped_reasons"] == {}


def test_a_scoped_call_reports_the_section_flag_and_attempts_no_rows():
    """#336's flag keeps its meaning beside the new row counters (#782's naming reason)."""
    _ensure_admin()
    _clean()
    raw = _seed_user_with_token()
    with TestClient(app, headers={"Authorization": f"Bearer {raw}"}) as client:
        r = client.post("/admin/api/v1/config/account?format=json",
                        json={"settings": {NUMERIC: 12, SWITCH: True}})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["settings_skipped"] == 1, body
        assert set(body["settings_keys"]) == {NUMERIC, SWITCH}
        assert body["settings"] == 0
        assert body["settings_rows_skipped"] == 0, body
        assert body["settings_rows_skipped_reasons"] == {}
        assert body["settings_unchanged"] == 0
        assert NUMERIC not in _overrides()


def test_a_credential_row_is_never_reported_as_unchanged():
    """Same secret twice is a fresh ciphertext each write (#247), so "did this move" is unanswerable."""
    _clean()
    key = next(iter(SECRET_RUNTIME_SETTINGS))
    secret = "gotify-app-token-1234567890"
    first = import_result(model_sections=False)
    asyncio.run(_apply_settings({key: secret}, first))
    assert first["settings"] == 1
    second = import_result(model_sections=False)
    asyncio.run(_apply_settings({key: secret}, second))
    assert second["settings"] == 1
    assert second["settings_unchanged"] == 0, second


def test_a_refused_credential_row_names_the_rule_and_quotes_no_value():
    """#325's rule extends to the new response field: the sentence, never the secret."""
    _clean()
    key = next(iter(SECRET_RUNTIME_SETTINGS))
    secret = "s" * (SECRET_VALUE_MAX_CHARS + 40)
    result = import_result(model_sections=False)
    asyncio.run(_apply_settings({key: secret}, result))
    reason = result["settings_rows_skipped_reasons"][key]
    assert secret not in reason, reason
    assert "at most" in reason, reason
    assert result["settings_rows_skipped"] == 1


# --------------------------------------------------------------------------- the docs say it too
def test_the_new_counters_are_documented_where_the_other_import_counters_are():
    """A counter a caller has to read belongs in the guide, the MCP page, and the tool's own text.

    `docs/mcp.md` is written off the MCP client's docstring, so asserting both is what stops the
    description an agent sees from promising a counter the guide says exists and vice versa (#782
    was found by reading the response, so a doc that still says "read `servers_skipped`" would keep
    that blind spot for the next caller).
    """
    admin_doc = (REPO / "docs" / "admin-api.md").read_text(encoding="utf-8")
    assert "settings_rows_skipped" in admin_doc and "settings_unchanged" in admin_doc
    assert (REPO / "docs" / "mcp.md").read_text(encoding="utf-8").count("settings_rows_skipped") >= 1
    client = (REPO / "packages" / "mcp" / "src" / "buncha_ai_mcp" / "client.py").read_text(encoding="utf-8")
    assert "settings_rows_skipped_reasons" in client


def test_the_rule_cites_the_ticket_that_added_it():
    """#243's habit: a new counter is traceable where it is stated, not only in a commit message."""
    admin_doc = (REPO / "docs" / "admin-api.md").read_text(encoding="utf-8")
    at = admin_doc.find("settings_rows_skipped")
    assert "#782" in admin_doc[max(0, at - 1500):at + 1500]
