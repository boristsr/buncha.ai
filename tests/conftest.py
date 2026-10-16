"""Test fixtures: isolated temp data dir + deterministic bootstrap admin.

Runs before test modules import the app, so settings are built from these env vars.
"""
from __future__ import annotations

import glob
import os
import sqlite3

DATA_DIR = "/tmp/opencode/llm_router_tests"
os.environ["LLM_ROUTER_DATA_DIR"] = DATA_DIR
os.environ["LLM_ROUTER_SECRET_KEY"] = "test-secret-key-change-me"
os.environ["LLM_ROUTER_COOKIE_SECURE"] = "false"
os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"] = "admin"
os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"] = "admin-pass-123"
# Keep the suite hermetic: signup validates email syntax only, never a live MX lookup.
# The deliverability path itself is covered by dedicated tests that stub the resolver.
os.environ["LLM_ROUTER_EMAIL_CHECK_DELIVERABILITY"] = "false"
# Short SSE keep-alive interval so streaming tests can observe injection quickly.
os.environ["LLM_ROUTER_KEEPALIVE_INTERVAL_S"] = "1"

os.makedirs(DATA_DIR, exist_ok=True)
for _f in glob.glob(os.path.join(DATA_DIR, "*.db*")):
    os.remove(_f)

from llm_router.config import Settings, get_settings  # noqa: E402

# Isolate the suite from a developer's repo-root `.env`. pydantic-settings would otherwise
# read it, leaking real bootstrap creds/secret into tests (and breaking ones that
# deliberately unset those vars). Disabling env_file keeps the suite hermetic.
Settings.model_config = {**Settings.model_config, "env_file": None}
get_settings.cache_clear()


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _release_server_names():
    """Tombstone any still-active servers after each test.

    The active-scoped unique index (``ix_server_name_active``) is a real DB constraint that
    persists for the whole session, but several test modules reuse fixed server names
    ("direct", "tun", …) across test functions. Tombstoning leftovers excludes them from the
    index, so every test starts from a clean active-server slate and names never collide.
    Done with a plain sqlite3 connection (the app uses NullPool, so no writer is held open at
    teardown) to stay independent of the async test loop.
    """
    yield
    db = os.path.join(DATA_DIR, "llm_router.db")
    if not os.path.exists(db):
        return
    con = sqlite3.connect(db)
    try:
        con.execute("UPDATE server SET deleted_at = datetime('now') WHERE deleted_at IS NULL")
        con.commit()
    except sqlite3.Error:  # pragma: no cover - best-effort cleanup for DB-less unit tests
        pass
    finally:
        con.close()
