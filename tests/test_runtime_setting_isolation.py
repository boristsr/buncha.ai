"""#1019: a runtime setting written by a test must not outlive the module that wrote it.

`POST /settings` moves the one cached `Settings` instance (`settings_runtime.apply_runtime_settings`
does `setattr` on it), and #148's per-module isolation rebuilt the database but never that object. The
repro in the ticket is `pytest tests/test_body_bounds.py tests/test_page_locale_gaps.py -p no:randomly`,
which fails #546's page guard because the landing page's `h1` carries the instance name `Galloping` —
a value that test posted and never put back, read by a template three files away. The suite normally
runs under `pytest-randomly`, so any unlucky shuffle could produce it.

These cases hold the fix from both ends: the first says the leak mechanism is real (a write moves the
shared object and nothing on the write path scopes it back), the second says the fixture's reset puts
every field — and the logging stack the `log_level` field drives — where a fresh boot would leave it.
"""
from __future__ import annotations

import logging
import os
import pathlib

import pytest
from fastapi.testclient import TestClient

from buncha_ai.config import Settings, get_settings
from buncha_ai.logging_config import apply_log_level
from buncha_ai.main import app
from conftest import _reset_runtime_settings

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]


def _login(client: TestClient) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token},
        follow_redirects=False,
    )


def test_a_settings_write_moves_the_shared_object_and_nothing_scopes_it_back():
    """The leak, stated as a fact: saving a runtime setting changes it for everyone after the call.

    Nothing on the write path is scoped to the caller — `get_settings()` hands the same object to the
    next request, the next test and the next module — so a test that saves a value without restoring
    it is not holding that value privately. That is why the fix belongs in the module fixture rather
    than in the one test that happened to be noticed (#1019's option B).
    """
    before = get_settings().server_name
    with TestClient(app) as client:
        _login(client)
        r = client.post("/settings",
                        data={"csrf_token": client.cookies.get("lr_csrf"),
                              "server_name": "Galloping"},
                        follow_redirects=False)
        assert r.status_code == 303

    assert get_settings().server_name == "Galloping"
    assert get_settings().server_name != before

    # Run the reset here so this test does not itself leak the name into whichever module runs next.
    _reset_runtime_settings()
    assert get_settings().server_name == before


def test_the_module_reset_returns_every_field_to_a_fresh_boot():
    """What `_reset_runtime_settings` promises: the live object equals a fresh `Settings()`.

    The fields are the shapes a suite leaves behind — a stored instance name, the two posture lists
    the #443 tests edit directly, a numeric timeout, and `log_level`, whose field alone is not the
    whole job (#781: the root logger and structlog's filter hold their own levels, so the reset has to
    move the stack with the field).
    """
    settings = get_settings()
    settings.server_name = "Galloping"
    settings.trusted_proxy_cidrs = ["198.51.100.0/24"]
    settings.ip_allowlist = ["198.51.100.7"]
    settings.queue_wait_timeout_s = 3.0
    settings.log_level = "DEBUG"
    apply_log_level("DEBUG")
    assert logging.getLogger().level == logging.DEBUG

    _reset_runtime_settings()

    fresh = Settings()
    live = get_settings()
    for name in Settings.model_fields:
        assert getattr(live, name) == getattr(fresh, name), (
            f"{name} survived the module reset: {getattr(live, name)!r} is not the boot value "
            f"{getattr(fresh, name)!r}"
        )
    assert logging.getLogger().level != logging.DEBUG, (
        "`log_level` was restored on the object while the root logger stayed where the test moved it"
    )


@pytest.mark.slow
def test_the_two_files_from_the_ticket_pass_in_that_order(tmp_path) -> None:
    """The ticket's repro, run as it was reported: the writer first, the reader second.

    In-process cases cannot prove the *fixture* is what restores the value, and the suite shuffles
    module order, so this runs the pair the maintainer measured with `pytest-randomly` off and the
    writer fixed first. It needs its own data directory: conftest holds an exclusive `flock` on this
    session's (#148), so a nested run would exit at once.
    """
    import subprocess
    import sys

    root = pathlib.Path(__file__).resolve().parent.parent
    run = subprocess.run(
        [sys.executable, "-m", "pytest",
         "tests/test_body_bounds.py", "tests/test_page_locale_gaps.py",
         "-p", "no:randomly", "-q", "--tb=short"],
        cwd=root, env={**os.environ, "BUNCHA_AI_TEST_DATA_DIR": str(tmp_path)},
        capture_output=True, text=True, timeout=300,
    )
    assert run.returncode == 0, (
        "the reported order fails again: `server_name` left by test_body_bounds reached "
        f"test_page_locale_gaps —\n{run.stdout[-2500:]}"
    )
