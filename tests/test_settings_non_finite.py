"""#666: a non-finite number never reaches a runtime setting, and a poisoned row heals on restart.

Two holes in the same shared cast, `settings_runtime._coerce`. Measured on a throwaway router against
`devnext` at `ab6680d`, before the fix:

    PUT /admin/api/v1/settings  {"queue_wait_timeout_s": NaN}       -> 200   row stores 'NaN'
    PUT /admin/api/v1/settings  {"queue_wait_timeout_s": "nan"}     -> 200   row stores 'NaN'
    PUT /admin/api/v1/settings  {"queue_global_depth": 1e999}       -> 500
    PUT /admin/api/v1/settings  {"login_ip_limit_per_min": Infinity}-> 500

The float half is a blind spot in an arithmetic rule, not a missing rule: the bounds are two
comparisons, and `NaN < lo` and `NaN > hi` are both False, so all **36** float settings accepted NaN.
Every other bad value was already refused in words — `1e999` gets `must be <= 3600.0`, `-1` gets
`must be >= 0.0`, `abc` gets `could not convert string to float` — which is what makes NaN a defect
rather than an undocumented tolerance. What one stored NaN cost, measured:

    GET /admin/api/v1/settings   -> 200, the setting printed as `null`
    GET /admin/api/v1/config     -> 500   (Starlette will not encode NaN; #663's handler does not
                                           cover a stored value reaching an ordinary response)
    GET /admin/api/v1/config?format=yaml -> 200, writing `queue_wait_timeout_s: .nan` into the backup
    GET /settings                -> 200, with value="nan" in the field
    cold boot with that row      -> boots fine, logs `runtime_settings_loaded count=1` (it APPLIED it)

The integer half was a bare `500` because `int(inf)` raises `OverflowError`, and `_stage` catches only
`(ValueError, TypeError)`. Nothing was written by those requests — the refusal runs before any row —
so that half is exactly "the caller is told the wrong thing", which matters because a `500` points at
the router when the client sent the bad body.

Every assertion below is on the **row and the live settings object**, not on the status code: `200` is
what the bug answered.
"""
from __future__ import annotations

import asyncio
import json
import math
import os
import re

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
    RUNTIME_SETTINGS,
    _coerce,
    load_runtime_settings,
    reset_runtime_settings,
)

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]

FLOAT_KEY = "queue_wait_timeout_s"          # bounds 0..3600, the sharpest consumer (a wait ceiling)
INT_KEYS = ["queue_global_depth", "login_ip_limit_per_min"]
JSON_FLOAT_KEY = "conv_residency_enforce_ratio"  # a float setting whose bounds 1e999 would satisfy

# `1e999` is the quiet one: a well-formed JSON number that arrives as an overflow, so a client that
# serialised an overflowed float sends it without ever seeing it (#663 measured that sender).
NON_FINITE_LITERALS = ["NaN", "Infinity", "-Infinity", "1e999", "-1e999"]
NON_FINITE_STRINGS = ["nan", "NaN", "-nan", "inf", "-inf", "Infinity", "-Infinity", "1e999", "-1e999"]


@pytest.fixture(autouse=True)
def _settings_at_env_defaults():
    """No override rows, and the cached ``Settings`` instance restored.

    The instance is process-global and routing reads it live, so a value left here would decide the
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


def _rows() -> dict[str, object]:
    async def _go() -> dict[str, object]:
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


def _put_raw(client: TestClient, raw: str):
    """Send a body `json=` cannot express: python's encoder refuses `Infinity` and `NaN` by default."""
    return client.put("/admin/api/v1/settings", content=raw.encode(),
                      headers={"Content-Type": "application/json"})


def _flashes(client: TestClient) -> dict[str, str]:
    """Both flash categories from one page read — reading the page twice would consume the flash."""
    html = client.get("/settings").text
    out = {}
    for category in ("error", "success"):
        marker = f'class="flash flash-{category}">'
        if marker in html:
            start = html.index(marker) + len(marker)
            out[category] = html[start:html.index("</div>", start)]
    return out


# --------------------------------------------------------------------------- the float half
def test_every_float_setting_refuses_nan_at_the_shared_cast():
    """Iterated over the catalog rather than sampled, so a new float knob cannot arrive with the hole.

    All 36 float settings had it: the bounds are `val < lo` and `val > hi`, and both are False for NaN,
    so the only guard the setting has structurally cannot ask about it. `_coerce` is that shared cast —
    both doors and the boot-time load path call it, which is why one line here closes all three.
    """
    float_keys = sorted(key for key, (typ, _, _) in RUNTIME_SETTINGS.items() if typ is float)
    assert len(float_keys) >= 30, f"expected the 36 float settings, found {len(float_keys)}"
    for key in float_keys:
        for value in (float("nan"), "nan", "NaN"):
            with pytest.raises(ValueError, match="finite"):
                _coerce(key, value)


@pytest.mark.parametrize("literal", NON_FINITE_LITERALS)
def test_the_api_refuses_a_non_finite_float_and_changes_nothing(literal: str):
    """The headline: `{"queue_wait_timeout_s": NaN}` used to answer 200 and store the row as `'NaN'`.

    Read back, that setting printed as `null` while `queue_wait_timeout_s` became the timeout of an
    `asyncio.wait_for` — where NaN means *already expired*, so every queued caller was refused on
    arrival instead of waiting for a slot.
    """
    with _client() as client:
        before = _snapshot(client)
        r = _put_raw(client, f'{{"{FLOAT_KEY}": {literal}}}')
        assert r.status_code == 422, (literal, r.status_code, r.text[:200])
        assert FLOAT_KEY in r.text, r.text
        after = _snapshot(client)
        assert after["live"][FLOAT_KEY] == before["live"][FLOAT_KEY]
        assert FLOAT_KEY not in after["overrides"], f"{literal} was persisted"
        assert FLOAT_KEY not in after["rows"], f"{literal} reached the row store"


@pytest.mark.parametrize("value", NON_FINITE_STRINGS)
def test_the_settings_page_refuses_a_non_finite_value_without_a_success_flash(value: str):
    """The web door is the one an operator mistypes into, and it went through the same `float()` cast.

    A refusal has to say so: the field previously ended up holding `nan` under a page that looked
    saved, and because blanking it is *also* refused, the only way out was *reset to default* — not
    something an operator reading the word `nan` in a box would think to try.
    """
    with _client() as client:
        before = _snapshot(client)
        r = client.post("/settings", data={"csrf_token": _csrf(client), FLOAT_KEY: value},
                        follow_redirects=False)
        assert r.status_code == 303, r.status_code
        flash = _flashes(client)
        assert flash.get("error"), f"{value!r} produced no error flash: {flash}"
        assert "success" not in flash, f"{value!r} refused *and* claimed success: {flash}"
        assert FLOAT_KEY not in _snapshot(client)["overrides"]
        assert before["live"][FLOAT_KEY] == _snapshot(client)["live"][FLOAT_KEY]
        # and the page must not be left offering the bad value back
        page = client.get("/settings").text
        assert f'name="{FLOAT_KEY}"' in page
        assert 'value="nan"' not in page


def test_the_config_export_survives_a_refused_non_finite_write():
    """The route the bug took down, asserted on the route itself.

    `GET /admin/api/v1/config` answers 500 while any setting holds a NaN, because Starlette encodes
    with `allow_nan=False` — the mechanism #663 fixed for validation errors, reached instead by a
    stored value in an ordinary response, which that handler never sees. The config document is how an
    operator takes a backup, so a poisoned setting meant no backup and no re-import.
    """
    with _client() as client:
        assert _put_raw(client, f'{{"{FLOAT_KEY}": NaN}}').status_code == 422
        for url in ["/admin/api/v1/config", "/admin/api/v1/config?format=yaml"]:
            r = client.get(url)
            assert r.status_code == 200, (url, r.status_code, r.text[:120])
            assert ".nan" not in r.text and ": nan" not in r.text, f"{url} exported a NaN"


# --------------------------------------------------------------------------- the integer half
@pytest.mark.parametrize("key", INT_KEYS)
@pytest.mark.parametrize("literal", ["1e999", "Infinity", "-Infinity", "-1e999"])
def test_an_overflowed_integer_value_is_a_refusal_not_a_500(key: str, literal: str):
    """`int(float("inf"))` raises `OverflowError`, which `_stage` never caught.

    `1e999` is a well-formed JSON number, so this is a body a client can send by accident: Python's
    `json.dumps` emits `NaN` and `Infinity` by default, and a rate computed from a zero denominator
    becomes one. The request wrote nothing in every measured case — the whole defect was that the
    caller was told "Internal Server Error" about a body it sent.
    """
    with _client() as client:
        before = _snapshot(client)
        r = _put_raw(client, f'{{"{key}": {literal}}}')
        assert r.status_code == 422, (key, literal, r.status_code, r.text[:200])
        assert r.status_code != 500
        assert key in r.text, r.text
        assert _snapshot(client)["live"][key] == before["live"][key], "the row and field must not move"


def test_nan_on_an_integer_setting_was_already_refused():
    """Control: `int(nan)` raises `ValueError`, so only the overflow half was a 500.

    Pinned because the fix must not look like "wrap every int cast in a broad except": NaN was already
    answered, and the message that arrived is the one an operator already reads.
    """
    with _client() as client:
        r = _put_raw(client, f'{{"{INT_KEYS[0]}": NaN}}')
        assert r.status_code == 422, r.text
        assert "cannot convert float NaN to integer" in r.text, r.text


def test_an_ordinary_overflow_still_names_the_bound_it_broke():
    """The new check sits *below* the bounds on purpose.

    `1e999` on a bounded float used to answer `must be <= 3600.0`, which is the actionable sentence —
    it tells the operator what the ceiling is. Refusing it with "must be a finite number" instead would
    have traded a useful message for a true one, so this pins the order of the two checks.
    """
    assert FLOAT_KEY in RUNTIME_SETTINGS
    with pytest.raises(ValueError, match=re.escape(f"must be <= {RUNTIME_SETTINGS[FLOAT_KEY][2]}")):
        _coerce(FLOAT_KEY, "1e999")


# --------------------------------------------------------------------------- what must keep working
def test_real_values_still_save_on_both_doors():
    """The guard must not become a Settings page that cannot save.

    `0.0` is included deliberately: several of these keys are switches expressed as a number, and a
    check written as a truthiness test would pass everything above and still refuse the one value that
    means *off* — the same trap #203 names for a sub-cent price.
    """
    with _client() as client:
        r = _put_raw(client, f'{{"{FLOAT_KEY}": 12.5, "{INT_KEYS[0]}": 7}}')
        assert r.status_code == 200, r.text
        assert get_settings().queue_wait_timeout_s == 12.5
        assert get_settings().queue_global_depth == 7

        r = _put_raw(client, f'{{"{FLOAT_KEY}": 0.0}}')
        assert r.status_code == 200, r.text
        assert get_settings().queue_wait_timeout_s == 0.0

        resp = client.post("/settings", data={"csrf_token": _csrf(client), FLOAT_KEY: "45.5"},
                           follow_redirects=False)
        assert resp.status_code == 303
        assert _flashes(client).get("success"), _flashes(client)
        assert get_settings().queue_wait_timeout_s == 45.5


def test_a_finite_value_in_a_json_body_is_never_mistaken():
    """Guard against the over-broad reading of the fix: this key bounds are wide, so a NaN could only
    reach it through finiteness, and a legitimate extreme must still be accepted."""
    typ, lo, hi = RUNTIME_SETTINGS[JSON_FLOAT_KEY]
    assert typ is float
    for value in [v for v in (lo, hi, 0.0, 1.0) if v is not None]:
        if math.isfinite(value):
            assert _coerce(JSON_FLOAT_KEY, value) == value


# --------------------------------------------------------------------------- recovery
def test_a_stored_nan_from_before_the_fix_is_dropped_at_load():
    """The half that fixes the instance someone is already running.

    `load_runtime_settings` runs `_coerce` over every stored row at boot and skips an invalid one with
    a `runtime_setting_invalid` warning, so refusing NaN in the cast makes a poisoned deployment heal
    on its next restart — no migration and no cleanup script. Before the fix the same row was *applied*
    (the boot log said `runtime_settings_loaded count=1`) and the export stayed broken.
    """
    async def _plant() -> None:
        async with get_session_factory()() as session:
            session.add(Setting(key=FLOAT_KEY, value_json="NaN"))
            await session.commit()

    asyncio.run(_plant())
    assert _rows()[FLOAT_KEY] == "NaN", "the row is written raw: that is the pre-fix state"

    applied = asyncio.run(load_runtime_settings())
    settings = get_settings()
    assert FLOAT_KEY not in applied, "a NaN row must not be applied to the live settings"
    assert settings.queue_wait_timeout_s == Settings().queue_wait_timeout_s, (
        "the field must fall back to its env/default, not to the poisoned row")
    assert _rows()[FLOAT_KEY] == "NaN", (
        "the row is skipped, not silently rewritten — same handling as any other invalid row (#259)")


# --------------------------------------------------------------------------- the read path
def _plant(key: str, value_json: str) -> None:
    """Write a `Setting` row raw, which is the only way to reach the state the fix is about.

    No door in this build can persist a refused value any more, so a deployment poisoned by an older
    one has to be built by hand — exactly what the fix has to survive.
    """
    async def _go() -> None:
        async with get_session_factory()() as session:
            session.add(Setting(key=key, value_json=value_json))
            await session.commit()

    asyncio.run(_go())


def test_a_poisoned_row_no_longer_breaks_the_export_the_api_or_the_page():
    """The route this ticket is named for, on a deployment that stored a NaN before the fix.

    Boot skipping the row was measured to be **not enough**: the live setting healed to its default
    while `GET /admin/api/v1/config` still answered 500, because the export reads the rows and the row
    still held `NaN`. So `get_runtime_overrides` applies the same test boot does — which is also what
    stops the page offering `value="nan"` back and the API's override map printing `null` for a setting
    whose live value is 600. Three readers, one rule, no disagreement left to debug.
    """
    _plant(FLOAT_KEY, "NaN")
    with _client() as client:
        for url in ["/admin/api/v1/config", "/admin/api/v1/config?format=yaml"]:
            r = client.get(url)
            assert r.status_code == 200, (url, r.status_code, r.text[:120])
            assert "NaN" not in r.text and ".nan" not in r.text, f"{url} still carried the NaN"
        assert FLOAT_KEY not in client.get("/admin/api/v1/settings").json()["overrides"]
        assert 'value="nan"' not in client.get("/settings").text


def test_the_read_filter_still_reports_every_value_the_cast_would_take():
    """The filter must drop only what boot refuses, or it becomes a Settings page that forgets things.

    One key per type, planted as a stored row and read back through the API's override map: a float, an
    int, a bool, a string and a name list. Asserted on the *stored* value rather than a coerced one,
    because the function returns rows untouched — normalising behind the caller would be its own bug.
    """
    planted = {
        FLOAT_KEY: "45.5",
        INT_KEYS[0]: "7",
        "warm_guard_enabled": "true",
        "server_name": '"Guarded Router"',
        "notify_disabled_providers": "[]",
    }
    for key, value_json in planted.items():
        _plant(key, value_json)
    with _client() as client:
        overrides = client.get("/admin/api/v1/settings").json()["overrides"]
    for key, value_json in planted.items():
        assert overrides.get(key) == json.loads(value_json), (
            f"{key} was stored as a valid value and dropped anyway: {overrides.get(key)!r}")
