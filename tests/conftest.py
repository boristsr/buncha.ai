"""Test fixtures: isolated temp data dir + deterministic bootstrap admin.

Runs before test modules import the app, so settings are built from these env vars.
"""
from __future__ import annotations

import glob
import os

DATA_DIR = "/tmp/opencode/llm_router_tests"
os.environ["LLM_ROUTER_DATA_DIR"] = DATA_DIR
os.environ["LLM_ROUTER_SECRET_KEY"] = "test-secret-key-change-me"
os.environ["LLM_ROUTER_COOKIE_SECURE"] = "false"
os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"] = "admin"
os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"] = "admin-pass-123"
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
