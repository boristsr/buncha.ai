"""#781: `log_level` names a level, and writing it moves the logger.

Two defects, measured on the shipped build, made the Settings page's Logging card decorative:

1. **Anything stored.** `RUNTIME_SETTINGS["log_level"]` is an unbounded `str`, so
   `PUT {"log_level": "banana"}` answered `200`, the settings API reported `banana` as the effective
   level, and `logging_config.configure_logging`'s `getattr(logging, name.upper(), logging.INFO)`
   quietly read it as INFO. The caller was told its value was saved; the log did something else.
2. **Nothing applied.** The old `configure_logging` set the level with `logging.basicConfig(level=…)`,
   and `basicConfig` is a no-op once any handler exists — under uvicorn one always does. Even the
   levels that *are* words never arrived: after `PUT {"log_level": "DEBUG"}` the effective map said
   DEBUG, the root logger stayed INFO, and a `log.debug` line printed nothing. A level saved earlier
   was also never applied at boot, because the lifespan ran `configure_logging()` first and
   `load_runtime_settings()` afterwards.

What the fix commits to, and what these tests hold:

* the vocabulary is Python's five names, in any case, stored canonically upper-case;
* the level reaches the root logger **and** structlog's filtering bound logger, at a write, at a
  per-key Reset, at a whole-document Reset, and at boot from a stored row;
* a module-level `get_logger()` handle follows the change (structlog's first-use logger cache is off
  — the alternative was that the proxy's own loggers, which are module-level, never moved);
* #274's httpx pin survives a DEBUG pass, because httpx's request line prints a whole URL;
* a row this build cannot read is skipped at boot rather than bricking the logger, and an
  environment value no door validated still falls back to INFO instead of raising.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select
from structlog.testing import capture_logs

from buncha_ai import models
from buncha_ai.config import Settings, get_settings
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.logging_config import LEVEL_NAMES, apply_log_level, get_logger
from buncha_ai.main import app
from buncha_ai.models import Setting, User
from buncha_ai.security import hash_password
from buncha_ai.settings_runtime import (
    load_runtime_settings,
    reset_runtime_settings,
    set_runtime_setting,
    validate_log_level,
)

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]

NOT_A_LEVEL = ["banana", "TRACE", "NOTSET", "", " ", "None", "critical ly", "5", 5, 5.0, None,
               [1], {"a": 1}, True, "debu"]
# `logging` knows NOTSET and TRACE is not in the stdlib vocabulary a router operator is meant to pick;
# NOTSET in particular means "delegate to the parent", which is not a level this setting can promise.
# A padded word is *not* in this list: `validate_log_level` strips, and #779 set the precedent that a
# submitted setting value may carry surrounding space (the page's inputs can hold it).


def _root_level() -> str:
    return logging.getLevelName(logging.getLogger().level)


def _applied_lines(stdout: str) -> list[dict]:
    """The `log_level_applied` records in a chunk of the router's JSON stdout."""
    out = []
    for line in stdout.splitlines():
        if "log_level_applied" not in line:
            continue
        payload = json.loads(line)
        if payload.get("event") == "log_level_applied":
            out.append(payload)
    return out


@pytest.fixture(autouse=True)
def _settings_and_logger_restored():
    """No override rows, the cached `Settings` back at its env values, and the log level back too.

    The level is process-global state — `settings_runtime._sync_log_level` moves it for the whole
    test session if a test leaves it at DEBUG, which would change what every later file logs. The
    uvicorn access logger is restored to inheritance as well, since #269's floor is set on it here and
    a leftover level would quiet another file's request lines.
    """
    asyncio.run(reset_runtime_settings())
    apply_log_level("INFO")
    logging.getLogger("uvicorn.access").setLevel(logging.NOTSET)
    yield
    asyncio.run(reset_runtime_settings())
    apply_log_level("INFO")
    logging.getLogger("uvicorn.access").setLevel(logging.NOTSET)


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
    r = client.post("/login", data={
        "username": ADMIN_USER, "password": ADMIN_PASS,
        "csrf_token": client.cookies.get("lr_csrf")}, follow_redirects=False)
    assert r.status_code == 303
    return client


def _csrf(client: TestClient) -> str:
    client.get("/login")
    return client.cookies.get("lr_csrf") or ""


# --------------------------------------------------------------------------- the vocabulary
@pytest.mark.parametrize("name", LEVEL_NAMES)
def test_every_name_python_recognises_is_accepted_in_any_case(name: str):
    for spelling in (name, name.lower(), f"  {name.lower()}  "):
        assert validate_log_level(spelling) == name


@pytest.mark.parametrize("value", NOT_A_LEVEL)
def test_a_word_that_names_no_level_is_refused(value: object):
    """`banana` used to store with `HTTP 200` and be read as INFO by the fallback two lines away."""
    with pytest.raises(ValueError, match="must be one of"):
        validate_log_level(value)


def test_the_refusal_lists_the_vocabulary_it_accepts():
    with pytest.raises(ValueError) as exc:
        validate_log_level("banana")
    for name in LEVEL_NAMES:
        assert name in str(exc.value)
    assert "CRITICAL/ERROR/WARNING/INFO/DEBUG" in str(exc.value)


# --------------------------------------------------------------------------- a write moves the logger
@pytest.mark.parametrize("name", LEVEL_NAMES)
def test_a_saved_level_moves_the_root_logger_and_the_structlog_filter(name: str):
    """The headline: `PUT {"log_level": "DEBUG"}` used to leave both of these at INFO.

    Two levels have to move because two things filter: the root logger (which is what uvicorn's
    handler defers to) and structlog's bound logger, whose level was fixed when the lifespan first
    configured it.
    """
    assert _root_level() == "INFO"
    with _client() as client:
        r = client.put("/admin/api/v1/settings", json={"log_level": name.lower()})
        assert r.status_code == 200, r.text[:200]
    assert get_settings().log_level == name, "not stored as the canonical upper-case name"
    assert _root_level() == name
    assert get_logger("x").is_enabled_for(logging.CRITICAL)
    expected = getattr(logging, name)
    for level in (logging.DEBUG, logging.INFO, logging.WARNING, logging.ERROR, logging.CRITICAL):
        got = get_logger("x").is_enabled_for(level)
        assert got == (level >= expected), f"{name}: is_enabled_for({level}) returned {got}"


def test_a_module_level_logger_follows_the_change():
    """The reason structlog's first-use cache is off, rather than a per-call `get_logger()` sweep.

    `proxy/router.py:165` and a dozen other modules hold a module-level logger — including every
    routing decision an operator would turn DEBUG on to see. With `cache_logger_on_first_use=True`
    the first log line froze that handle's filter level and no later reconfiguration reached it.
    """
    held = get_logger("proxy")
    assert held.is_enabled_for(logging.DEBUG) is False
    asyncio.run(set_runtime_setting("log_level", "DEBUG", actor_name="tester"))
    assert held.is_enabled_for(logging.DEBUG) is True, "a module-level logger never saw the new level"
    asyncio.run(set_runtime_setting("log_level", "ERROR", actor_name="tester"))
    assert held.is_enabled_for(logging.INFO) is False


def test_the_change_is_said_aloud_once_with_the_actor(capfd):
    """Every settings write is auditable; the level moving is the part the log itself has to agree to.

    Read from the process's own stdout, not from `capture_logs()`: `apply_log_level` replaces
    structlog's configuration, so a capture installed at the caller's level is gone by the time the
    notice is written — and that is the behaviour worth knowing, not a defect to work around. What
    these assertions hold is that the line is written exactly once, names the actor and the level it
    left, and that the level really moved on the same call.
    """
    asyncio.run(set_runtime_setting("log_level", "DEBUG", actor_name="ops@example"))
    events = _applied_lines(capfd.readouterr().out)
    assert len(events) == 1, events
    assert events[0]["log_level"] == "DEBUG" and events[0]["requested"] == "DEBUG"
    assert events[0]["actor"] == "ops@example" and events[0]["previous_level"] == "INFO"
    assert get_logger("x").is_enabled_for(logging.DEBUG), "the line printed, but the level did not"
    asyncio.run(set_runtime_setting("log_level", "DEBUG", actor_name="ops@example"))
    assert _applied_lines(capfd.readouterr().out) == [], "a no-op save logged a move"


def test_the_quiet_third_party_logger_survives_a_debug_pass():
    """#274: httpx logs the *whole* URL per request, userinfo and query string included.

    Turning DEBUG on is a troubleshooting act, and the last thing a troubleshooting run needs is a
    credential stream that was only ever kept quiet by a level.
    """
    asyncio.run(set_runtime_setting("log_level", "DEBUG", actor_name="tester"))
    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpx._client").level == logging.WARNING


@pytest.mark.parametrize(("name", "expected"), [("DEBUG", logging.INFO), ("INFO", logging.NOTSET),
                                                ("WARNING", logging.NOTSET), ("ERROR", logging.NOTSET)])
def test_the_operational_access_log_has_a_floor_below_info(name: str, expected: int):
    """#269: the per-request line is the operational log, so a deep-debug run must not quiet it.

    `uvicorn.access` inherits from the root logger, which is exactly what this function now moves.
    Only DEBUG gets a floor — a DEBUG pass is a troubleshooting act, and it should add detail, not
    remove the request line. INFO behaves as it always has (inheritance), and ERROR or CRITICAL
    silence the stream as they already did through the boot argument, because that is a choice an
    operator made deliberately rather than a side effect.
    """
    asyncio.run(set_runtime_setting("log_level", name, actor_name="tester"))
    assert logging.getLogger("uvicorn.access").level == expected


# --------------------------------------------------------------------------- what refuses
@pytest.mark.parametrize("value", ["banana", "", "TRACE", 5, [1]])
def test_the_api_refuses_a_word_that_names_no_level(value: object):
    with _client() as client:
        before = client.get("/admin/api/v1/settings").json()["effective"]["log_level"]
        r = client.put("/admin/api/v1/settings", json={"log_level": value})
        assert r.status_code == 422, f"HTTP {r.status_code}: {value!r} was accepted"
        detail = r.json()["detail"]
        assert "log_level" in detail and "must be one of" in detail, detail
        assert client.get("/admin/api/v1/settings").json()["effective"]["log_level"] == before
        assert _root_level() == "INFO", "a refused write moved the logger anyway"


def test_the_settings_page_answers_a_bad_level_with_its_own_flash():
    with _client() as client:
        r = client.post("/settings", data={"csrf_token": _csrf(client), "log_level": "banana"},
                        follow_redirects=False)
        assert r.status_code == 303, f"HTTP {r.status_code}: the page got a body, not a flash"
        assert "Invalid value for log_level" in client.get("/settings").text
        assert _root_level() == "INFO"


def test_a_config_document_row_that_names_no_level_is_left_alone():
    """The import door shares the cast, and a bad row must not brick the first-boot seed (#658)."""
    with _client() as client:
        assert client.put("/admin/api/v1/settings",
                          json={"log_level": "WARNING"}).status_code == 200
        r = client.post("/admin/api/v1/config", json={"settings": {"log_level": "banana"}})
        assert r.status_code == 200
        assert r.json()["settings"] == 0
        assert get_settings().log_level == "WARNING"
        assert _root_level() == "WARNING"


def test_clearing_the_override_falls_back_to_the_environment_level():
    """The per-key Reset: `INFO` is what the test environment starts with, and the logger follows."""
    with _client() as client:
        assert client.put("/admin/api/v1/settings", json={"log_level": "DEBUG"}).status_code == 200
        assert _root_level() == "DEBUG"
        assert client.put("/admin/api/v1/settings", json={"log_level": None}).status_code == 200
        assert get_settings().log_level == "INFO"
        assert _root_level() == "INFO"


# --------------------------------------------------------------------------- boot and reset
def test_a_level_stored_by_an_earlier_session_is_applied_at_boot():
    """The lifespan's own order, asserted: rows are read *after* logging is configured.

    Until #781 that order meant a saved level was applied never — not at boot, because the logger was
    configured before the rows were read, and not later, because nothing reconfigured it.
    """
    async def store(raw: str) -> None:
        async with get_session_factory()() as session:
            row = await session.get(Setting, "log_level")
            if row is None:
                row = Setting(key="log_level", value_json=raw)
            else:
                row.value_json = raw
            session.add(row)
            await session.commit()

    asyncio.run(store('"DEBUG"'))
    apply_log_level("INFO")  # what the lifespan's `configure_logging(settings.log_level)` leaves
    applied = asyncio.run(load_runtime_settings())
    assert applied["log_level"] == "DEBUG"
    assert _root_level() == "DEBUG", "the stored level was read at boot and not applied"
    assert get_logger("proxy").is_enabled_for(logging.DEBUG) is True


def test_a_stored_word_that_names_no_level_does_not_stop_the_logger():
    """A row this build refuses is skipped with a warning, and the logger keeps the env level."""
    async def store(raw: str) -> None:
        async with get_session_factory()() as session:
            row = await session.get(Setting, "log_level")
            if row is None:
                row = Setting(key="log_level", value_json=raw)
            else:
                row.value_json = raw
            session.add(row)
            await session.commit()

    asyncio.run(store('"banana"'))
    with capture_logs() as logs:
        applied = asyncio.run(load_runtime_settings())
    assert "log_level" not in applied
    assert [rec for rec in logs if rec["event"] == "runtime_setting_invalid" and rec["key"] == "log_level"]
    assert get_settings().log_level == "INFO"
    assert _root_level() == "INFO"
    assert get_logger("x").is_enabled_for(logging.INFO) is True


def test_an_environment_word_that_names_no_level_falls_back_instead_of_raising():
    """`BUNCHA_AI_LOG_LEVEL=banana` is not something a write door ever saw, and must not crash boot."""
    assert Settings(log_level="banana").log_level == "banana"
    assert apply_log_level("banana") == "INFO"
    assert _root_level() == "INFO"
    assert get_logger("x").is_enabled_for(logging.INFO) is True


def test_a_whole_document_reset_restores_the_environment_level():
    with _client() as client:
        assert client.put("/admin/api/v1/settings", json={"log_level": "ERROR"}).status_code == 200
        assert _root_level() == "ERROR"
        asyncio.run(reset_runtime_settings(actor_name="an operator"))
        assert get_settings().log_level == "INFO"
        assert _root_level() == "INFO"
