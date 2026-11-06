"""A refused settings write changes nothing (#259).

Both settings surfaces used to walk the document key by key and apply each key as they validated it,
so a payload refused on a *later* key left the earlier ones persisted and live while answering that
the write had failed. The keys that happened to be in #259's payloads are security knobs — a caller
told "keyless access needs an address cap beside it" ended up with the address cap deleted, and an
operator who mistyped one key name ended up with keyless `/v1` traffic switched on — and the general
claim is bigger than those keys: every page, script and operator reads a non-2xx settings write as
"nothing changed".

So the tests below are the same shape twice, once per surface: put a value on a key, send a document
that must be refused, and assert that key is exactly where it was — in the response map, in the live
settings object, and in the `Setting` rows. All three are asserted because the REST map, the live
object and the rows are written by the same call and can drift apart on a partial apply; an operator
debugging from the page sees only one of them.

One behaviour these tests also pin is the improvement the merged view brings: the pair rule now reads
the state a document *produces*, so `{keyless access on, address cap 30}` is accepted in one write
however the two keys are ordered — where it used to depend on which key the payload listed first.
"""
from __future__ import annotations

import asyncio
import os

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from llm_router import models
from llm_router.config import Settings, get_settings
from llm_router.db import get_engine, get_session_factory
from llm_router.main import app
from llm_router.models import Setting, User
from llm_router.security import hash_password
from llm_router.settings_runtime import (
    ANON_GUARD_KEY,
    ANON_KEY,
    anonymous_access_allowed,
    reset_runtime_settings,
)

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]

KEYLESS_SIZE_KEY = "anonymous_max_request_body_bytes"  # #208's cap, floor 1 MiB
PLAIN_KEY = "queue_global_depth"  # a runtime key with no pair rule, for the neutral cases
UNKNOWN_KEY = "not_a_setting_at_all"


@pytest.fixture(autouse=True)
def _settings_at_env_defaults():
    """No override rows, and the cached ``Settings`` instance restored.

    The instance is process-global and routing reads it live, so a value left behind here would
    decide the next test file's answers — which is precisely how a partial apply leaks.
    """
    asyncio.run(reset_runtime_settings())
    yield
    asyncio.run(reset_runtime_settings())


def _ensure_admin() -> None:
    async def _go() -> None:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            if admin is None:
                session.add(
                    User(username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS), is_admin=True)
                )
                await session.commit()

    asyncio.run(_go())


def _login(client: TestClient) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _csrf(client: TestClient) -> str:
    client.get("/login")
    return client.cookies.get("lr_csrf") or ""


def _flash_error(html: str) -> str:
    """The rendered error paragraph — the only place a page refusal can reach an operator."""
    return _flash_of(html, "error")


def _flash_success(html: str) -> str:
    """The rendered success paragraph, which is what #372's wording is under test in."""
    return _flash_of(html, "success")


def _flash_of(html: str, category: str) -> str:
    """One rendered flash paragraph, read by its category so an assertion cannot match the other."""
    marker = f'class="flash flash-{category}">'
    start = html.index(marker) + len(marker)
    return html[start:html.index("</div>", start)]


def _override_rows() -> dict[str, object]:
    async def _go() -> dict[str, object]:
        factory = get_session_factory()
        async with factory() as session:
            return {r.key: r.value_json for r in (await session.exec(select(Setting))).all()}

    return asyncio.run(_go())


def _snapshot(client: TestClient) -> dict[str, object]:
    """Everything a refused write could have changed, read three ways."""
    body = client.get("/admin/api/v1/settings").json()
    settings = get_settings()
    return {
        "effective": body["effective"],
        "overrides": body["overrides"],
        "rows": _override_rows(),
        "live": {key: getattr(settings, key) for key in body["effective"]},
    }


def _assert_unchanged(client: TestClient, before: dict[str, object]) -> None:
    after = _snapshot(client)
    assert after["effective"] == before["effective"], "a refused write applied a value"
    assert after["overrides"] == before["overrides"], "a refused write wrote or dropped an override"
    assert after["rows"] == before["rows"], "a refused write changed the persisted rows"
    assert after["live"] == before["live"], "a refused write mutated the live settings object"


# --------------------------------------------------------------------------- REST: refused, so nothing moved
def test_an_unknown_key_refuses_the_document_and_applies_nothing():
    """#259's shape, with the unknown key second so the first key used to land.

    The ticket reproduced this with `{"allow_anonymous_access": true, <unknown>: 0}` on a build where
    the size cap was not yet a known key: the response said `Unknown setting: …` and keyless inference
    was live. The payload here is the same shape with keys of the same roles — a key that opens a real
    change first, a refused key after it — and the whole document is refused.
    """
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        assert c.put("/admin/api/v1/settings", json={ANON_GUARD_KEY: 60}).status_code == 200
        before = _snapshot(c)
        assert before["effective"][ANON_KEY] is False
        assert before["overrides"][ANON_GUARD_KEY] == 60

        refused = c.put(
            "/admin/api/v1/settings", json={ANON_KEY: True, UNKNOWN_KEY: 0}
        )
        assert refused.status_code == 422
        assert refused.json()["detail"] == f"Unknown setting: {UNKNOWN_KEY}"

        _assert_unchanged(c, before)
        assert anonymous_access_allowed(get_settings()) is False, "the public door is still shut"


def test_a_value_outside_its_bounds_refuses_the_document_and_applies_nothing():
    """The other half of #259: the refused key is known, its value is not.

    `{"allow_anonymous_access": true, "anonymous_max_request_body_bytes": 0}` — the size cap's floor
    is 1 MiB (#208), so the second key is refused on its bounds while the first one used to be
    applied and left live.
    """
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        assert c.put("/admin/api/v1/settings", json={ANON_GUARD_KEY: 60}).status_code == 200
        before = _snapshot(c)

        refused = c.put(
            "/admin/api/v1/settings", json={ANON_KEY: True, KEYLESS_SIZE_KEY: 0}
        )
        assert refused.status_code == 422
        assert refused.json()["detail"].startswith(f"Invalid value for {KEYLESS_SIZE_KEY}:")

        _assert_unchanged(c, before)
        assert anonymous_access_allowed(get_settings()) is False


def test_the_cap_is_not_deleted_by_a_document_refused_for_needing_it():
    """#259's first repro, verbatim: `{address cap 0, keyless access on}` on current HEAD.

    The pair rule refuses the document — either key's turn to check produces the refusal, since both
    are judged against the merged result — and what the ticket measured was the *side effect*: the cap
    was 60 and came back 0, so the caller was told to raise it after the write had already deleted it.
    """
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        effective = c.put("/admin/api/v1/settings", json={ANON_GUARD_KEY: 60}).json()["effective"]
        assert effective[ANON_GUARD_KEY] == 60
        before = _snapshot(c)

        refused = c.put(
            "/admin/api/v1/settings", json={ANON_GUARD_KEY: 0, ANON_KEY: True}
        )
        assert refused.status_code == 422
        detail = refused.json()["detail"]
        assert ANON_KEY in detail and ANON_GUARD_KEY in detail, detail
        assert "unlimited per source address" in detail, detail

        _assert_unchanged(c, before)
        assert c.get("/admin/api/v1/settings").json()["effective"][ANON_GUARD_KEY] == 60


def test_a_refused_clear_leaves_the_override_it_was_about_to_drop():
    """`null` drops an override (#121), so a reset is a second way to un-pair the two keys — and a
    later refused key must not let the drop happen on its own."""
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        assert c.put("/admin/api/v1/settings", json={ANON_GUARD_KEY: 30}).status_code == 200
        assert c.put("/admin/api/v1/settings", json={ANON_KEY: True}).status_code == 200
        before = _snapshot(c)

        refused = c.put(
            "/admin/api/v1/settings", json={ANON_GUARD_KEY: None, UNKNOWN_KEY: 1}
        )
        assert refused.status_code == 422
        _assert_unchanged(c, before)
        assert c.get("/admin/api/v1/settings").json()["overrides"][ANON_GUARD_KEY] == 30


# --------------------------------------------------------------------------- REST: what a good document does
def test_a_document_that_moves_both_pair_keys_at_once_is_accepted_in_either_order():
    """The merged view is what makes a consistent document legal, whatever its key order.

    Pre-fix the pair rule read the live settings as each key was applied, so `access on` beside a cap
    the same payload raises was refused when `access` happened to come first — an operator had to
    guess the order. Judged against the result the document produces, both orders are accepted, and
    closing the door in one write works too.
    """
    assert Settings().rate_limit_per_ip_unauth_per_min == 0  # the suite's env value
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        for payload in (
            {ANON_KEY: True, ANON_GUARD_KEY: 30},
            {ANON_GUARD_KEY: 40, ANON_KEY: True},
        ):
            ok = c.put("/admin/api/v1/settings", json=payload)
            assert ok.status_code == 200, ok.text
            assert ok.json()["effective"][ANON_KEY] is True
            assert ok.json()["effective"][ANON_GUARD_KEY] == payload[ANON_GUARD_KEY]
            assert anonymous_access_allowed(get_settings()) is True

        # Off and uncapped in one write: the merged result satisfies the rule, so this closes the door.
        closed = c.put("/admin/api/v1/settings", json={ANON_KEY: False, ANON_GUARD_KEY: 0})
        assert closed.status_code == 200, closed.text
        assert closed.json()["effective"][ANON_KEY] is False
        assert anonymous_access_allowed(get_settings()) is False

        # Access alone, with the cap back at its env default of 0, is still refused (#208 unchanged).
        assert c.put("/admin/api/v1/settings", json={ANON_KEY: True}).status_code == 422


def test_the_success_response_is_unchanged():
    """The fix must not alter what a good write answers: the same three maps, read back after it.

    #325 adds one field to that envelope, and it is the exception the maps cannot express: a masked
    credential key is absent from all three, so a client needs `masked_keys` to tell "not writable
    here" from "no override".
    """
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        ok = c.put("/admin/api/v1/settings", json={PLAIN_KEY: 12})
        assert ok.status_code == 200
        body = ok.json()
        assert set(body) == {"effective", "overrides", "defaults", "masked_keys"}
        assert body["masked_keys"] == ["notify_gotify_token"]
        assert body["effective"][PLAIN_KEY] == 12
        assert body["overrides"][PLAIN_KEY] == 12
        assert body["defaults"][PLAIN_KEY] == Settings().queue_global_depth
        assert get_settings().queue_global_depth == 12


# --------------------------------------------------------------------------- the settings page: same defect, same fix
def test_the_page_refuses_a_pair_document_and_applies_no_field():
    """`POST /settings` walked its cards the same way, so a refused form left earlier cards saved.

    The page answers a refusal with a redirect and a flash rather than a status code, so the flash is
    checked as well: it has to name the pair rule (#208) while the fields stay where they were.
    """
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        assert c.post(
            "/settings",
            data={"csrf_token": _csrf(c), ANON_GUARD_KEY: "60"},
            follow_redirects=False,
        ).status_code == 303
        before = _snapshot(c)
        assert before["effective"][ANON_GUARD_KEY] == 60

        refused = c.post(
            "/settings",
            data={"csrf_token": _csrf(c), ANON_KEY: "on", ANON_GUARD_KEY: "0"},
            follow_redirects=False,
        )
        assert refused.status_code == 303, "the page reports a refusal as a flash, not a status code"
        flash = _flash_error(c.get("/settings").text)
        assert ANON_KEY in flash and ANON_GUARD_KEY in flash, flash
        assert "unlimited per source address" in flash, flash

        _assert_unchanged(c, before)
        assert anonymous_access_allowed(get_settings()) is False


def test_a_bad_field_on_the_page_leaves_the_other_fields_alone():
    """One malformed input among many: the flash names that field, and no field is saved."""
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        before = _snapshot(c)

        c.post(
            "/settings",
            data={
                "csrf_token": _csrf(c),
                PLAIN_KEY: "12",
                "pin_ttl_s": "not-a-number",
                ANON_KEY: "on",
            },
            follow_redirects=False,
        )
        flash = _flash_error(c.get("/settings").text)
        assert flash == "Invalid value for pin_ttl_s.", flash

        _assert_unchanged(c, before)
        assert anonymous_access_allowed(get_settings()) is False, (
            "the checkbox in the same refused form must not have been applied"
        )


def test_the_page_saves_a_good_document_and_names_what_it_moved():
    """The success path's flash names the keys that moved (#259 kept the write atomic, #372 made the
    flash say what that write changed rather than what the form posted)."""
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        assert c.post(
            "/settings",
            data={"csrf_token": _csrf(c), PLAIN_KEY: "12"},
            follow_redirects=False,
        ).status_code == 303
        c.post(
            "/settings",
            data={
                "csrf_token": _csrf(c),
                PLAIN_KEY: str(Settings().queue_global_depth),  # equals the env default → cleared
                "pin_ttl_s": "900",
            },
            follow_redirects=False,
        )
        flash = _flash_success(c.get("/settings").text)
        assert "updated pin_ttl_s" in flash and f"reset {PLAIN_KEY} to env default" in flash, flash
        body = c.get("/admin/api/v1/settings").json()
        assert PLAIN_KEY not in body["overrides"]
        assert body["effective"][PLAIN_KEY] == Settings().queue_global_depth
        assert body["overrides"]["pin_ttl_s"] == 900


def test_a_save_that_changes_one_field_writes_one_row_and_names_it():
    """#372: the page posts its whole document, and only the field that moved is written.

    The maintainer's repro is a keystroke in the instance name beside two unrelated overrides: the
    flash used to read `updated 3 setting(s), reset 94 to env default`, because the two untouched
    overrides were re-written with the values they already held and every unset key was counted as a
    reset of nothing. Here the document is the same shape — the posted document is what the browser
    sends, not what the operator edited — and the write, the live object and the flash all follow the
    edit: one row, one name.
    """
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        assert c.put(
            "/admin/api/v1/settings", json={"queue_wait_timeout_s": 120.0, "log_level": "warning"}
        ).status_code == 200
        before = _override_rows()
        assert set(before) == {"queue_wait_timeout_s", "log_level"}

        posted = c.post(
            "/settings",
            data={
                "csrf_token": _csrf(c),
                "queue_wait_timeout_s": "120",  # restated with the value it already holds
                "log_level": "warning",          # ditto
                "server_name": "Renamed instance",  # the only field the operator touched
            },
            follow_redirects=False,
        )
        assert posted.status_code == 303
        flash = _flash_success(c.get("/settings").text)
        assert flash == "Saved: updated server_name", flash

        rows = _override_rows()
        assert rows["server_name"] == '"Renamed instance"'
        for key in ("queue_wait_timeout_s", "log_level"):
            assert rows[key] == before[key], f"{key} was re-written with its own value"


def test_a_save_that_moves_nothing_says_no_changes_and_writes_no_row():
    """The Save bar firing on an already-correct field must not claim a write (#372).

    This is the fresh-database half of the repro: with no overrides at all, a save of the whole card
    used to answer `updated 1 setting(s), reset 96 to env default` — ninety-six settings "reset" that
    had nothing stored to reset, and a row created for every value that merely differed from its
    environment default.
    """
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        before = _snapshot(c)
        assert not before["rows"], "the repro needs a database with no overrides"

        posted = c.post(
            "/settings",
            data={"csrf_token": _csrf(c), PLAIN_KEY: str(before["effective"][PLAIN_KEY])},
            follow_redirects=False,
        )
        assert posted.status_code == 303
        assert _flash_success(c.get("/settings").text) == "No changes."
        _assert_unchanged(c, before)


def test_the_rest_api_reports_the_write_it_made_and_not_the_document_it_received():
    """`PUT /settings` merges key by key, so a key sent with its current value is not a write (#372).

    The REST path never counted phantom resets — it only sees the keys in the body — but it did
    re-create a row on every call, which is what re-encrypted credentials with a fresh IV (#247). The
    response maps are unchanged, because they describe the state, not the edit.
    """
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        assert c.put("/admin/api/v1/settings", json={PLAIN_KEY: 12}).status_code == 200
        before = _override_rows()

        again = c.put("/admin/api/v1/settings", json={PLAIN_KEY: 12})
        assert again.status_code == 200
        assert again.json()["overrides"][PLAIN_KEY] == 12
        assert _override_rows() == before, "a restated value re-wrote its row"

        cleared = c.put("/admin/api/v1/settings", json={PLAIN_KEY: None})
        assert cleared.status_code == 200
        assert PLAIN_KEY not in _override_rows(), "a clear that had a row to drop wrote nothing"
