"""Phase 1 scaffold tests: health endpoints + full schema present."""
from __future__ import annotations

from fastapi.testclient import TestClient

from llm_router import models
from llm_router.main import app

EXPECTED_TABLES = {
    "user", "clientkey", "server", "serveruser", "servermodel", "requestlog",
    "servermetrics", "connection_pin", "virtual_profile", "profile_user", "modelpair",
    "admin_api_token", "response_state", "invite_code", "invite_use", "setting",
}


def test_health_and_ready():
    with TestClient(app) as c:
        assert c.get("/healthz").status_code == 200
        assert c.get("/healthz").json() == {"status": "ok"}
        r = c.get("/readyz")
        assert r.status_code == 200
        assert r.json() == {"status": "ready"}


def test_all_schema_tables_defined():
    assert set(models.SQLModel.metadata.tables) >= EXPECTED_TABLES
