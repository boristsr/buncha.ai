"""#668: the residency reply minimum is called `conv_residency_min_replies`, and an override survives it.

The maintainer's ruling (comment 24593, option A) is the spec this file checks, and it has three parts:

* the knob is renamed, because "slice floor" named one half of a pair #664 broke up and the Settings
  page was left asking a reader what the floor was the floor *of* (`conv_residency_floor_replies` was
  rejected — `conv_residency_floor_chars` already owns "floor" for a different job);
* **the stored value carries over**: read the old key, write the new key, log that it moved. #390's
  retire-and-log-and-drop is right only where a value has stopped meaning something, and this one
  still bounds a run, so dropping it would discard an override somebody chose;
* the rename covers the field, the runtime key, the stored row, the catalog's label/help/group/card
  entries, the page card, `scripts/queue_guard.py`'s `_slice_knobs`, and every test or doc that named
  the old key.

Each guard below is one of those surfaces. The one thing deliberately *not* renamed is the log event
`conv_residency_slice_floor` (#618's once-per-decision line) and `queue_guard`'s
`--slice-floor-replies` flag: neither is the setting's name, both have consumers outside this repo, and
the ruling lists the settings surfaces. Those keep the old phrase and say what they measure.
"""
from __future__ import annotations

import asyncio
import os

import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from scripts.queue_guard import _KNOBS, _slice_knobs
from sqlmodel import SQLModel, select
from structlog.testing import capture_logs

from buncha_ai.config import Settings, get_settings
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import Setting, User
from buncha_ai.security import hash_password
from buncha_ai.settings_catalog import SETTING_LABELS
from buncha_ai.settings_runtime import (
    RETIRED_SETTING_NAMES,
    RETIRED_SLICE_FLOOR,
    RUNTIME_SETTINGS,
    SLICE_FLOOR_LIVE,
    load_runtime_settings,
)
from db_states import (
    ALEMBIC_DIR,
    full_schema,
    isolated_database,
    stamp,
    sync_engine,
)

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]

#: `a6c1e4f8b2d7_rename_residency_min_replies_setting.py`'s `down_revision`. The migration test stamps a
#: file to the revision before the rename and then runs `upgrade head`, so a later revision landing on
#: top of #668's does not move this test.
BEFORE_RENAME = "f7a2c5d8e3b1"

DEFAULT_MIN_REPLIES = Settings().conv_residency_min_replies


# --------------------------------------------------------------------------- the names themselves
def test_the_live_key_is_the_new_name_and_the_old_one_is_retired_not_forgotten() -> None:
    assert SLICE_FLOOR_LIVE == "conv_residency_min_replies"
    assert RETIRED_SLICE_FLOOR == "conv_residency_slice_floor_replies"
    assert RUNTIME_SETTINGS[SLICE_FLOOR_LIVE] == (int, 0, 100), "same type and bounds as before"
    assert RETIRED_SLICE_FLOOR not in RUNTIME_SETTINGS, (
        "a rename is one key, not two knobs on one page"
    )
    assert RETIRED_SLICE_FLOOR in RETIRED_SETTING_NAMES, (
        "the retired name must still be readable at boot and unwritable on a write"
    )
    # Readable at boot means a field: the fold has somewhere to put the number (#478's shape).
    assert RETIRED_SLICE_FLOOR in Settings.model_fields
    assert Settings.model_fields[RETIRED_SLICE_FLOOR].default is None
    assert DEFAULT_MIN_REPLIES == 3, "#480's ruled minimum, untouched by the rename"


def test_the_page_labels_the_knob_for_what_it_enforces() -> None:
    """The ruling's complaint was a label, so the label is the first thing checked."""
    assert SETTING_LABELS[SLICE_FLOOR_LIVE] == "Residency minimum replies"
    assert "floor" not in SETTING_LABELS[SLICE_FLOOR_LIVE].lower(), (
        "`conv_residency_floor_chars` is 'Residency floor'; two floors meet a Settings reader"
    )


# --------------------------------------------------------------------------- the page and the write
def _ensure_admin() -> None:
    async def work() -> None:
        async with get_engine().begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
        async with get_session_factory()() as session:
            existing = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            if existing is None:
                session.add(
                    User(username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS), is_admin=True)
                )
                await session.commit()

    asyncio.run(work())


def _login(client: TestClient) -> None:
    client.get("/login")
    csrf = client.cookies.get("lr_csrf")
    response = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": csrf},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text


def test_the_page_offers_one_control_under_the_new_name() -> None:
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        page = c.get("/settings")
        assert page.status_code == 200
        assert 'name="conv_residency_min_replies"' in page.text
        assert 'name="conv_residency_slice_floor_replies"' not in page.text, (
            "the retired name has no card, so the move is announced rather than doubled"
        )
        assert "Residency minimum replies" in page.text
        assert "Residency slice floor" not in page.text


def test_the_retired_name_is_unknown_to_every_write() -> None:
    """One answer per question: after the rename only the new key can be saved."""
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        refused = c.put("/admin/api/v1/settings", json={RETIRED_SLICE_FLOOR: 6})
        assert refused.status_code == 422
        assert "Unknown setting" in refused.text
        good = c.put("/admin/api/v1/settings", json={SLICE_FLOOR_LIVE: 6})
        assert good.status_code == 200, good.text
        assert get_settings().conv_residency_min_replies == 6
    _clear_setting(SLICE_FLOOR_LIVE)
    _apply_default()


# --------------------------------------------------------------------------- the stored row carries
def _store_setting(key: str, value: str) -> None:
    """Write a stored settings row the way the runtime stores one: `value_json` holds the JSON."""

    async def work() -> None:
        async with get_session_factory()() as session:
            row = (await session.exec(select(Setting).where(Setting.key == key))).first()
            if row is None:
                row = Setting(key=key, value_json=value)
            else:
                row.value_json = value
            session.add(row)
            await session.commit()

    asyncio.run(work())


def _clear_setting(key: str) -> None:
    async def work() -> None:
        async with get_session_factory()() as session:
            row = (await session.exec(select(Setting).where(Setting.key == key))).first()
            if row is not None:
                await session.delete(row)
                await session.commit()

    asyncio.run(work())


def _drop_rows(*keys: str) -> None:
    for key in keys:
        _clear_setting(key)


def _apply_default() -> None:
    """Put the live field back where a fresh boot would put it."""
    setattr(get_settings(), SLICE_FLOOR_LIVE, DEFAULT_MIN_REPLIES)
    setattr(get_settings(), RETIRED_SLICE_FLOOR, None)


def test_a_stored_row_on_the_retired_name_boots_on_its_own_number() -> None:
    """The ruling's whole point: an operator who raised the minimum to 6 does not wake up on 3."""
    _store_setting(RETIRED_SLICE_FLOOR, "6")
    try:
        with capture_logs() as logs:
            applied = asyncio.run(load_runtime_settings())
        try:
            assert get_settings().conv_residency_min_replies == 6
            assert RETIRED_SLICE_FLOOR not in applied, (
                "a retired name folds into the live field; it never becomes a live key of its own"
            )
            lines = [e for e in logs if e.get("event") == "setting_name_retired"
                     and e.get("key") == RETIRED_SLICE_FLOOR]
            assert lines, [e.get("event") for e in logs]
            assert lines[0]["renamed_to"] == SLICE_FLOOR_LIVE
            assert lines[0]["value"] == 6
            assert "carries over" in lines[0]["note"]
        finally:
            _apply_default()
    finally:
        _drop_rows(RETIRED_SLICE_FLOOR)


def test_a_row_on_the_new_name_wins_over_a_retired_row() -> None:
    """An override under the current key has answered the question already.

    Both rows exist only on a database written by hand or restored from an old backup beside a new
    save, and the precedence is the one #478's quiet-period fold uses: the retired row must not answer
    underneath the operator who wrote the live one.
    """
    _store_setting(RETIRED_SLICE_FLOOR, "6")
    _store_setting(SLICE_FLOOR_LIVE, "9")
    try:
        with capture_logs() as logs:
            asyncio.run(load_runtime_settings())
        try:
            assert get_settings().conv_residency_min_replies == 9
            assert not [e for e in logs if e.get("event") == "setting_name_retired"
                        and e.get("key") == RETIRED_SLICE_FLOOR], (
                "the fold is silent when the live name has a row of its own"
            )
        finally:
            _apply_default()
    finally:
        _drop_rows(RETIRED_SLICE_FLOOR, SLICE_FLOOR_LIVE)


def test_a_boot_variable_on_the_retired_name_is_read_as_the_new_knob() -> None:
    """The other door onto the same value, and the case a migration cannot reach.

    pydantic-settings ignores a variable with no field quietly, which is why `config.get_settings`
    folds it and why `load_runtime_settings` says so: a deployment still setting the old variable has
    to learn the name moved, not watch its number vanish into the default.
    """
    key = "BUNCHA_AI_CONV_RESIDENCY_SLICE_FLOOR_REPLIES"
    previous = os.environ.get(key)
    os.environ[key] = "5"
    get_settings.cache_clear()
    try:
        assert get_settings().conv_residency_min_replies == 5
        with capture_logs() as logs:
            asyncio.run(load_runtime_settings())
        lines = [e for e in logs if e.get("event") == "setting_name_retired"
                 and e.get("key") == RETIRED_SLICE_FLOOR]
        assert lines, [e.get("event") for e in logs]
        assert lines[0]["source"] == "boot environment"
        assert "BUNCHA_AI_CONV_RESIDENCY_MIN_REPLIES" in lines[0]["note"]
    finally:
        if previous is None:
            del os.environ[key]
        else:
            os.environ[key] = previous
        get_settings.cache_clear()
        _apply_default()


# --------------------------------------------------------------------------- the migration
def _alembic(action: str, revision: str = "head") -> None:
    """Run one Alembic command against the database the isolated app would open (#257's shape)."""
    config = Config()
    config.set_main_option("script_location", str(ALEMBIC_DIR))
    getattr(command, action)(config, revision)


def _rows(db) -> dict[str, str]:
    with sync_engine(db) as engine, engine.connect() as conn:
        return {str(k): str(v) for k, v in conn.execute(
            sa.text("SELECT key, value_json FROM setting")
        ).fetchall()}


def _seed(db, rows: dict[str, str]) -> None:
    with sync_engine(db) as engine, engine.begin() as conn:
        full_schema(engine)
        stamp(engine, BEFORE_RENAME)
        for key, value in rows.items():
            conn.execute(
                sa.text("INSERT INTO setting (key, value_json) VALUES (:k, :v)"),
                {"k": key, "v": value},
            )


def test_upgrade_renames_the_stored_row_and_keeps_its_value(tmp_path) -> None:
    """"Write the new key" read literally: the row itself moves, so it is not lost and not repeated."""
    with isolated_database(tmp_path) as db:
        _seed(db, {RETIRED_SLICE_FLOOR: "6", "conv_residency_window_s": "90"})

        _alembic("upgrade", "head")

        rows = _rows(db)
        assert rows.get(SLICE_FLOOR_LIVE) == "6", (
            "#668's carry-over: the migration moves the row, it does not re-derive a default"
        )
        assert RETIRED_SLICE_FLOOR not in rows, "one question, one row"
        assert rows.get("conv_residency_window_s") == "90", "the neighbour is not touched"


def test_upgrade_keeps_the_new_names_override_when_both_rows_exist(tmp_path) -> None:
    """The saved-later spelling wins, which is the precedence the boot fold applies too."""
    with isolated_database(tmp_path) as db:
        _seed(db, {RETIRED_SLICE_FLOOR: "6", SLICE_FLOOR_LIVE: "9"})

        _alembic("upgrade", "head")

        rows = _rows(db)
        assert rows.get(SLICE_FLOOR_LIVE) == "9"
        assert RETIRED_SLICE_FLOOR not in rows


def test_downgrade_puts_the_row_back(tmp_path) -> None:
    """A rollback lands on a build that still reads the retired name, so it has to find its number."""
    with isolated_database(tmp_path) as db:
        _seed(db, {RETIRED_SLICE_FLOOR: "6"})
        _alembic("upgrade", "head")
        assert _rows(db).get(SLICE_FLOOR_LIVE) == "6"

        _alembic("downgrade", BEFORE_RENAME)

        rows = _rows(db)
        assert rows.get(RETIRED_SLICE_FLOOR) == "6"
        assert SLICE_FLOOR_LIVE not in rows


# --------------------------------------------------------------------------- the guard's reading
_KNOB_BASE = {"conv_residency_window_s": 60}


def test_the_guard_asks_for_both_spellings_and_says_which_one_it_used() -> None:
    """`_slice_knobs` must not read a pre-#668 router's number as though it came from the new key."""
    assert "conv_residency_min_replies" in _KNOBS
    assert RETIRED_SLICE_FLOOR in _KNOBS

    new = _slice_knobs({**_KNOB_BASE, "conv_residency_min_replies": 6},
                       slice_s=60.0, floor_replies=3)
    assert new[1] == 6
    assert "`conv_residency_min_replies`" in new[3]
    assert "predates" not in new[3]

    old = _slice_knobs({**_KNOB_BASE, RETIRED_SLICE_FLOOR: 4}, slice_s=60.0, floor_replies=3)
    assert old[1] == 4, "the same bound under its old name is still the bound"
    assert RETIRED_SLICE_FLOOR in old[3]
    assert "predates #668" in old[3], "a report must not imply the current name produced the number"

    blind = _slice_knobs(dict(_KNOB_BASE), slice_s=60.0, floor_replies=3)
    assert blind[1] == 3
    assert "the ruled 3-reply minimum" in blind[3]


def test_the_enforcement_path_reads_the_key_the_page_writes() -> None:
    """The rename moved a name, not a value: the code that enforces #480's minimum reads the live key.

    `tests/test_residency_enforcement.py` measures the rule end to end. This is the smaller claim that
    no half-renamed reference was left behind, because a `getattr(settings, <retired name>)` would read
    the always-None retired field and silently enforce "no minimum" on every deployment.
    """
    import inspect

    from buncha_ai.routing import residency

    text = inspect.getsource(residency)
    assert f"settings.{SLICE_FLOOR_LIVE}" in text or f".{SLICE_FLOOR_LIVE}" in text, (
        "residency.py no longer reads the live key"
    )
    assert RETIRED_SLICE_FLOOR not in text, (
        "the enforcement path must not read the retired name: that field is None unless a boot "
        "variable set it, so reading it would enforce no minimum at all"
    )
