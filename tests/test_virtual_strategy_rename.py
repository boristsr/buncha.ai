"""#988: the virtual-model strategy `best` is renamed to `preferred_order`."""
from __future__ import annotations

import os
import uuid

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


def test_the_enum_names_preferred_order_and_keeps_best_as_a_write_alias() -> None:
    assert [member.value for member in VirtualStrategy] == [
        "any", "preferred_order", "fastest", "custom",
    ]
    assert VirtualStrategy("best") is VirtualStrategy.preferred_order
    assert VirtualStrategy("preferred_order") is VirtualStrategy.preferred_order


def test_the_api_reads_preferred_order_and_accepts_best_on_write() -> None:
    name = f"pref-{uuid.uuid4().hex[:8]}"
    with _client() as c:
        created = c.post("/admin/api/v1/virtual",
                         json={"name": name, "strategy": "best", "entries": []})
        assert created.status_code == 201, created.text
        assert created.json()["strategy"] == "preferred_order"
        pid = created.json()["id"]
        patched = c.patch(f"/admin/api/v1/virtual/{pid}", json={"strategy": "best"})
        assert patched.status_code == 200, patched.text
        assert patched.json()["strategy"] == "preferred_order"
        assert c.get(f"/admin/api/v1/virtual/{pid}").json()["strategy"] == "preferred_order"
        assert c.delete(f"/admin/api/v1/virtual/{pid}").status_code == 204
