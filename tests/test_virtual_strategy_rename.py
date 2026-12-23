"""#988 renamed the virtual-model strategy `best` to `preferred_order`.

#1033 closed the migration window: the first deployment rewrote every stored profile, so the
temporary write alias is removed and `best` must now read the way any unknown strategy does.
"""
from __future__ import annotations

import os
import uuid

import pytest
from fastapi.testclient import TestClient

from buncha_ai.main import app
from buncha_ai.models import VirtualStrategy

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]


def _client() -> TestClient:
    client = TestClient(app)
    client.get("/login")
    r = client.post("/login", data={"username": ADMIN_USER, "password": ADMIN_PASS,
                                    "csrf_token": client.cookies.get("lr_csrf")},
                    follow_redirects=False)
    assert r.status_code == 303
    return client


def test_the_enum_names_preferred_order_and_no_longer_maps_best() -> None:
    assert [member.value for member in VirtualStrategy] == [
        "any", "preferred_order", "fastest", "custom",
    ]
    assert VirtualStrategy("preferred_order") is VirtualStrategy.preferred_order
    # #1033: the write alias is gone — the retired spelling raises like any unknown value.
    with pytest.raises(ValueError):
        VirtualStrategy("best")


def test_the_api_rejects_best_on_write() -> None:
    name = f"pref-{uuid.uuid4().hex[:8]}"
    with _client() as c:
        refused = c.post("/admin/api/v1/virtual",
                         json={"name": name, "strategy": "best", "entries": []})
        assert refused.status_code == 422, refused.text
        # The valid spelling still writes and reads end to end.
        created = c.post("/admin/api/v1/virtual",
                         json={"name": name, "strategy": "preferred_order", "entries": []})
        assert created.status_code == 201, created.text
        assert created.json()["strategy"] == "preferred_order"
        pid = created.json()["id"]
        assert c.patch(f"/admin/api/v1/virtual/{pid}",
                       json={"strategy": "best"}).status_code == 422
        assert c.get(f"/admin/api/v1/virtual/{pid}").json()["strategy"] == "preferred_order"
        assert c.delete(f"/admin/api/v1/virtual/{pid}").status_code == 204
