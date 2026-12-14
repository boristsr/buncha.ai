"""#779: a switch refuses a value that cannot name a switch position.

`settings_runtime._coerce` used to read a boolean setting with Python's own truthiness:

```python
if typ is bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)
```

so every string that was not one of four words meant **off** and every truthy non-string meant **on**,
each answering `200`. Measured on the shipped build over 27 bool settings × 12 values
(`secure_content/probe_bool_settings.py`), the ones that matter:

    PUT {"cookie_secure": "banana"}              -> 200, secure-cookie flag OFF
    PUT {"cookie_secure": ""}                    -> 200, secure-cookie flag OFF
    PUT {"allow_private_engine_urls": 2}         -> 200, loopback engines back in rotation
    PUT {"allow_private_engine_urls": 1e25}      -> 200, same
    PUT {"allow_anonymous_access": [1]}          -> 200, keyless tier open
    PUT {"allow_public_signup": -1}              -> 200, anyone may create an account

`PUT /admin/api/v1/settings`'s docstring already promised `Invalid value for <key>` for a value "of the
wrong type", and `POST /admin/api/v1/config` shares this cast, so a document row landed the same way.
What is refused now is anything the vocabulary cannot read; what is accepted is exactly what the three
doors actually write — a JSON boolean, the page's `true`/`false` (`settings.html`'s hidden input beside
the checkbox, #372's whole-document save), and `1`/`0`/`yes`/`no`/`on`/`off` from a hand-written
document.

Every assertion is on the **stored row and the live settings object**, not on the status code: `200` is
what the bug answered.
"""
from __future__ import annotations

import asyncio
import os

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai import models
from buncha_ai.config import Settings, get_settings
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import Setting, User
from buncha_ai.security import hash_password
from buncha_ai.settings_runtime import (
    BOOL_FALSE_WORDS,
    BOOL_TRUE_WORDS,
    RUNTIME_SETTINGS,
    _coerce,
    load_runtime_settings,
    reset_runtime_settings,
)

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]

# Keys where the two outcomes are a protection on and a protection off, so guessing is the defect.
# All switches: the third security posture key is a list since #443 (`trusted_proxy_cidrs`), and its
# own validation — every entry must parse as an address — is tested in `test_trusted_proxies.py`.
SECURITY_KEYS = ("cookie_secure", "allow_private_engine_urls",
                 "allow_anonymous_access", "allow_public_signup")
# What a caller can send that is well-formed JSON but says nothing about on or off.
NOT_A_SWITCH = ["banana", "yess", "", "ture", "enabled", 2, -1, 10**25, 1.0, [1], {"a": 1}]
# What the doors really write. `True`/`False` are kept out of this dict rather than in it: they are
# `int` subclass keys, so `1` and `True` would be one entry and the pair would be measured once.
WORDS_OK = {"true": True, "false": False, "True": True, "ON": True, " off ": False,
            "yes": True, "no": False, "1": True, "0": False, 1: True, 0: False}
BOOL_LITERALS = ((True, True), (False, False))


@pytest.fixture(autouse=True)
def _settings_at_env_defaults():
    """No override rows, and the cached ``Settings`` instance restored.

    The instance is process-global and routing reads it live, so a switch left here would decide the
    next test file's answers — the same reason #259's atomicity tests reset it.
    """
    asyncio.run(reset_runtime_settings())
    yield
    asyncio.run(reset_runtime_settings())


def _ensure_admin() -> None:
    async def _go() -> None:
        async with get_engine().begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        async with get_session_factory()() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            if admin is None:
                session.add(User(username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS),
                                 is_admin=True))
                await session.commit()

    asyncio.run(_go())


def _client() -> TestClient:
    _ensure_admin()
    client = TestClient(app)
    client.get("/login")
    r = client.post("/login", data={"username": ADMIN_USER, "password": ADMIN_PASS,
                                    "csrf_token": client.cookies.get("lr_csrf")},
                    follow_redirects=False)
    assert r.status_code == 303
    return client


def _csrf(client: TestClient) -> str:
    client.get("/login")
    return client.cookies.get("lr_csrf") or ""


def _rows() -> dict[str, str]:
    async def _go() -> dict[str, str]:
        async with get_session_factory()() as session:
            return {r.key: r.value_json for r in (await session.exec(select(Setting))).all()}

    return asyncio.run(_go())


def _snapshot(client: TestClient) -> dict[str, object]:
    """Everything a settings write could have changed, read three ways (#259's pattern)."""
    body = client.get("/admin/api/v1/settings").json()
    settings = get_settings()
    return {
        "overrides": body["overrides"],
        "rows": _rows(),
        "live": {key: getattr(settings, key) for key in body["effective"]},
    }


def _bool_keys() -> list[str]:
    return sorted(key for key, (typ, _, _) in RUNTIME_SETTINGS.items() if typ is bool)


# --------------------------------------------------------------------------- the shared cast
def test_every_switch_refuses_a_value_that_cannot_name_one():
    """Iterated over the catalog, so a bool knob added next month cannot arrive with the hole.

    #666's float guard is the model: the enumeration rather than a sample is the point, and the count
    is asserted so the enumeration cannot go quietly empty.
    """
    keys = _bool_keys()
    assert len(keys) >= 25, f"expected the 27 bool settings, found {len(keys)}: {keys}"
    for key in keys:
        for value in NOT_A_SWITCH:
            with pytest.raises(ValueError, match="must be a boolean"):
                _coerce(key, value)


def test_every_switch_reads_what_the_three_doors_write():
    """The refusal must not cost the page or a document anything they already depend on."""
    keys = _bool_keys()
    for key in keys:
        for value, expected in list(WORDS_OK.items()) + list(BOOL_LITERALS):
            assert _coerce(key, value) is expected, f"{key} read {value!r} wrongly"


def test_the_vocabulary_is_written_down_rather_than_inferred():
    """Widening this list is a deliberate edit, and the refusal sentence quotes it.

    The truthy half is what the door has always accepted; the falsy half is named now instead of being
    "everything else". A test on the exact sets is what stops either half drifting without a ticket.
    """
    assert set(BOOL_TRUE_WORDS) == {"1", "true", "yes", "on"}
    assert set(BOOL_FALSE_WORDS) == {"0", "false", "no", "off"}
    with pytest.raises(ValueError, match="1/true/yes/on/0/false/no/off"):
        _coerce("cookie_secure", "banana")


# --------------------------------------------------------------------------- the REST door
@pytest.mark.parametrize("key", SECURITY_KEYS)
@pytest.mark.parametrize("value", [2, 10**25, [1], "banana"])
def test_the_api_refuses_a_value_that_would_move_a_security_switch(key: str, value: object):
    """The headline: `{"cookie_secure": "banana"}` used to answer 200 and take the flag off.

    Each of these four keys decides something a stranger can reach — plain-HTTP session cookies,
    loopback engines, a spoofed client address, keyless inference — so the bug is not an untidy
    coercion, it is the router making a permission decision the caller never made.
    """
    with _client() as client:
        before = _snapshot(client)
        r = client.put("/admin/api/v1/settings", json={key: value})
        assert r.status_code == 422, f"HTTP {r.status_code}: {value!r} was accepted for {key}"
        detail = r.json()["detail"]
        assert key in detail, f"the refusal does not name the setting the caller sent: {detail}"
        assert "must be a boolean" in detail, detail
        assert _snapshot(client) == before, f"refused, and yet {key} moved (#259's atomic rule)"


def test_a_switch_still_saves_the_way_the_page_saves_it():
    """`{"allow_anonymous_access": true}` on the REST door and a real form post both still land."""
    with _client() as client:
        assert client.put("/admin/api/v1/settings",
                          json={"allow_public_signup": True}).status_code == 200
        assert get_settings().allow_public_signup is True
        assert client.put("/admin/api/v1/settings",
                          json={"allow_public_signup": "on"}).status_code == 200
        assert get_settings().allow_public_signup is True
        assert client.put("/admin/api/v1/settings",
                          json={"allow_public_signup": False}).status_code == 200
        assert get_settings().allow_public_signup is False
        # `null` is still "clear the override" (#121), not a value to coerce.
        assert client.put("/admin/api/v1/settings",
                          json={"allow_public_signup": None}).status_code == 200
        assert "allow_public_signup" not in client.get("/admin/api/v1/settings").json()["overrides"]


def test_a_refused_switch_does_not_move_the_rest_of_the_document():
    """#259's rule, aimed at this family: one bad switch refuses the payload, and nothing lands."""
    with _client() as client:
        before = _snapshot(client)
        r = client.put("/admin/api/v1/settings",
                       json={"cookie_secure": True, "notify_enabled": "banana"})
        assert r.status_code == 422
        assert "notify_enabled" in r.json()["detail"]
        assert _snapshot(client) == before


def test_the_settings_page_answers_a_bad_switch_with_its_own_flash():
    """The page's own controls offer `true`/`false`, so this value can only arrive from a hand-made
    post — and the shared door behind it must flash over the page it came from rather than crash
    (#745's rule for the other admin forms)."""
    with _client() as client:
        before = _snapshot(client)
        r = client.post("/settings", data={"csrf_token": _csrf(client),
                                           "cookie_secure": "banana"},
                        follow_redirects=False)
        assert r.status_code == 303, f"HTTP {r.status_code}: the page got a body instead of a flash"
        assert r.headers["location"] == "/settings"
        html = client.get("/settings").text
        # The page names the key and not the rule text: #325's two credential keys are the only ones
        # whose refusal sentence the flash carries, and this message quotes what was submitted.
        assert "Invalid value for cookie_secure" in html, "no flash naming the setting that refused"
        assert _snapshot(client) == before


# --------------------------------------------------------------------------- the import door
def test_a_document_row_that_names_no_switch_is_left_alone():
    """The importer skips what it cannot read, and the switch keeps this router's value.

    Before, `"banana"` was read as OFF and `2` as ON — on a posture key, ON is a loosening that #279
    exists to refuse, so the row's shape decided whether a protection moved. Skipping is also what
    keeps the first-boot seed from bricking: `_apply_settings` catches the same `ValueError`.
    """
    with _client() as client:
        before = _snapshot(client)
        r = client.post("/admin/api/v1/config",
                        json={"settings": {"allow_private_engine_urls": "banana"}})
        assert r.status_code == 200
        body = r.json()
        assert body["settings"] == 0, f"the import counted a write that refused: {body}"
        assert get_settings().allow_private_engine_urls == before["live"]["allow_private_engine_urls"]


def test_a_truthy_non_bool_cannot_loosen_a_posture_key_through_a_document():
    """#279's gate already coerced the value before comparing, so this was caught even with the bug.
    Kept as a test because the gate's whole premise is that it sees what the write will store."""
    with _client() as client:
        assert client.put("/admin/api/v1/settings",
                          json={"allow_private_engine_urls": False}).status_code == 200
        r = client.post("/admin/api/v1/config", json={"settings": {"allow_private_engine_urls": 2}})
        assert r.status_code == 200
        assert r.json()["settings"] == 0
        assert get_settings().allow_private_engine_urls is False


def test_a_document_still_lowers_a_switch_it_means():
    """`false` and `"false"` remain the same instruction — #279 judges them alike, and both apply."""
    with _client() as client:
        assert client.put("/admin/api/v1/settings",
                          json={"notify_enabled": True}).status_code == 200
        for value in (False, "false"):
            r = client.post("/admin/api/v1/config", json={"settings": {"notify_enabled": value}})
            assert r.status_code == 200, r.text[:160]
            assert get_settings().notify_enabled is False, f"{value!r} did not turn it off"


# --------------------------------------------------------------------------- what a live box holds
def test_a_row_stored_by_the_old_build_still_boots():
    """A bool row this bug wrote is a real boolean, so the restart path is unchanged — and a row that
    somehow holds a word outside the vocabulary is skipped with a warning, not a boot failure.

    The skipped row must not decide anything either: `load_runtime_settings` leaves the field at its
    environment value, which is what #666's poisoned-row recovery does for a float.
    """
    key = "cookie_secure"                   # default False, and no #208 pair rule folded at boot
    assert getattr(Settings(), key) is False

    async def store(raw: str) -> None:
        async with get_session_factory()() as session:
            row = await session.get(Setting, key)
            if row is None:
                row = Setting(key=key, value_json=raw)
            else:
                row.value_json = raw
            session.add(row)
            await session.commit()

    asyncio.run(store("true"))
    assert asyncio.run(load_runtime_settings())[key] is True
    # A fresh-boot view: no live value carried over, only the row on disk.
    asyncio.run(reset_runtime_settings())
    asyncio.run(store('"ture"'))
    applied = asyncio.run(load_runtime_settings())
    assert key not in applied, "a row this build cannot read was applied anyway"
    assert getattr(get_settings(), key) is False, "the skipped row left the poison live"
