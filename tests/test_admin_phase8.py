"""Phase 8 admin-completion tests (§16.8): runtime settings, users + pending signup,
virtual profiles, model costs, analytics, config import/export, and the SSR pages —
including cascade-safe server/user deletion.
"""
from __future__ import annotations

import asyncio
import os
import re
import uuid
from datetime import UTC, datetime, timedelta
from html import unescape as html_unescape

import yaml
from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai import models
from buncha_ai.config import get_settings
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ServerModel, User
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]


# --------------------------------------------------------------------------- helpers
def _ensure_admin() -> None:
    """Guarantee the bootstrap admin exists regardless of test execution order."""

    async def _go() -> None:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            if admin is None:
                session.add(User(
                    username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS), is_admin=True
                ))
                await session.commit()

    asyncio.run(_go())


def _login(client: TestClient) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _csrf(client: TestClient) -> str:
    return client.cookies.get("lr_csrf")


def _flashes(client: TestClient, path: str) -> list[tuple[str, str]]:
    """The flashes a page is showing, as `(category, text)` — the panel answers with these, not JSON."""
    out = []
    for match in re.finditer(r'class="flash flash-(\w+)"[^>]*>(.*?)</div>', client.get(path).text, re.S):
        text = html_unescape(re.sub(r"<[^>]+>", " ", match.group(2)))
        out.append((match.group(1), re.sub(r"\s+", " ", text).strip()))
    return out


def _error_flash(client: TestClient, path: str) -> str:
    errors = [text for category, text in _flashes(client, path) if category == "error"]
    assert errors, f"expected an error flash on {path}, got {_flashes(client, path)}"
    return " | ".join(errors)


def _seed_model(server_id: int, model_id: str) -> int:
    """Insert a ServerModel row directly (discovery would otherwise need a live engine)."""

    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            row = ServerModel(server_id=server_id, model_id=model_id)
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return row.id

    return asyncio.run(_go())


def _seed_log(user_id: int) -> None:
    """Insert a RequestLog row owned by a user (analytics history that must survive deletion)."""

    async def _go() -> None:
        factory = get_session_factory()
        async with factory() as session:
            session.add(models.RequestLog(user_id=user_id, model_requested="m", status=200))
            await session.commit()

    asyncio.run(_go())


# --------------------------------------------------------------------------- settings (§10.1, §6.2)
def test_settings_api_update_and_reset():
    _ensure_admin()
    default_depth = get_settings().queue_global_depth
    with TestClient(app) as c:
        _login(c)

        got = c.get("/admin/api/v1/settings")
        assert got.status_code == 200
        body = got.json()
        assert "queue_global_depth" in body["effective"]
        assert "score_w_tps" in body["defaults"]

        updated = c.put("/admin/api/v1/settings", json={"queue_global_depth": 7, "score_w_tps": 0.5})
        assert updated.status_code == 200
        assert updated.json()["overrides"]["queue_global_depth"] == 7
        # The cached Settings instance routing reads is mutated live.
        assert get_settings().queue_global_depth == 7

        # Invalid value rejected.
        bad = c.put("/admin/api/v1/settings", json={"queue_global_depth": 0})
        assert bad.status_code == 422

        # #121: PUT *merges*, so the REST way to undo an override is an explicit `null` —
        # it drops the override and the key reverts live to its default, mirroring the
        # settings page's Reset. Other overrides in the body scope are untouched.
        nulled = c.put("/admin/api/v1/settings", json={"queue_global_depth": None})
        assert nulled.status_code == 200
        assert "queue_global_depth" not in nulled.json()["overrides"]
        assert nulled.json()["effective"]["queue_global_depth"] == default_depth
        assert get_settings().queue_global_depth == default_depth  # restored in the live app
        assert nulled.json()["overrides"]["score_w_tps"] == 0.5
        # Clearing a key with no override is an idempotent no-op; unknown keys still 422.
        again = c.put("/admin/api/v1/settings", json={"queue_global_depth": None})
        assert again.status_code == 200
        assert c.put("/admin/api/v1/settings", json={"nope": None}).status_code == 422

        # SSR reset restores defaults.
        reset = c.post("/settings/reset", data={"csrf_token": _csrf(c)}, follow_redirects=False)
        assert reset.status_code == 303
        assert get_settings().queue_global_depth == default_depth


def test_bearer_settings_update_survives_the_single_writer_db():
    """#183 regression: the bearer branch dirties `last_used_at` on its *dependency*
    session and the autoflush from the next query executes that UPDATE immediately.
    FastAPI keeps the dependency open until after the handler returns, and a file-backed
    SQLite deployment has exactly one writer slot (WAL + `busy_timeout`), so a handler that
    opens its own session (set/clear_runtime_setting) was a second writer blocked until
    busy_timeout fired -> 500 "database is locked". This suite's file DB is exactly that
    shape, so a Bearer PUT /settings — both the set and the #121 clear path — pins it.
    """
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        created = c.post("/admin/api/v1/tokens", json={"name": "settings-writer"}).json()
        api = {"Authorization": f"Bearer {created['token']}"}

        put = c.put("/admin/api/v1/settings", json={"queue_global_depth": 9}, headers=api)
        assert put.status_code == 200  # pre-fix: 500 (database is locked)
        assert put.json()["overrides"]["queue_global_depth"] == 9
        assert put.json()["effective"]["queue_global_depth"] == 9

        cleared = c.put("/admin/api/v1/settings", json={"queue_global_depth": None}, headers=api)
        assert cleared.status_code == 200
        assert "queue_global_depth" not in cleared.json()["overrides"]
        assert c.get("/admin/api/v1/settings").json()["overrides"] == {}


# --------------------------------------------------------------------------- users + pending (§10.1, §10.4)
def test_users_api_crud_and_last_admin_guard():
    _ensure_admin()
    username = f"p8user-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        admin_id = c.get("/admin/api/v1/me").json()["id"]

        created = c.post("/admin/api/v1/users", json={"username": username, "password": "passw0rd123"})
        assert created.status_code == 201
        uid = created.json()["id"]
        assert created.json()["is_admin"] is False

        assert any(u["id"] == uid for u in c.get("/admin/api/v1/users").json())

        assert c.patch(f"/admin/api/v1/users/{uid}", json={"is_admin": True}).json()["is_admin"] is True
        assert c.patch(f"/admin/api/v1/users/{uid}", json={"is_admin": False}).json()["is_admin"] is False
        assert c.patch(f"/admin/api/v1/users/{uid}", json={"is_active": False}).json()["is_active"] is False

        # Deleting a user who has request history must null the log ref, not hit an FK error.
        _seed_log(uid)
        assert c.delete(f"/admin/api/v1/users/{uid}").status_code == 204

        # The last remaining admin cannot be demoted or self-deleted.
        assert c.patch(f"/admin/api/v1/users/{admin_id}", json={"is_admin": False}).status_code == 409
        assert c.delete(f"/admin/api/v1/users/{admin_id}").status_code == 400


def test_the_users_page_toggle_is_the_other_half_of_the_last_admin_rule():
    """#684: the question was "I can't delete the last admin, but can I demote it?" — on the panel.

    `PATCH /users/{id}` refuses it (the test above), and the Users page has always refused it too,
    but nothing tested that route: it is the control an operator actually clicks, and it is a second
    implementation of the same rule. Two admins make the flip provable in both directions; the
    one-admin state is what makes the refusal the answer rather than a lockout.
    """
    _ensure_admin()
    username = f"p8demote-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        admin_id = c.get("/admin/api/v1/me").json()["id"]
        uid = c.post("/admin/api/v1/users",
                     json={"username": username, "password": "passw0rd123"}).json()["id"]
        assert c.patch(f"/admin/api/v1/users/{uid}", json={"is_admin": True}).json()["is_admin"] is True

        # A second admin exists, so demoting one is allowed and the page says so plainly.
        r = c.post(f"/users/{uid}/toggle-admin", data={"csrf_token": _csrf(c)}, follow_redirects=False)
        assert r.status_code == 303
        assert [t for cat, t in _flashes(c, r.headers["location"]) if cat == "success"], \
            "demoting a redundant admin reported nothing"
        assert c.get(f"/admin/api/v1/users/{uid}").json()["is_admin"] is False

        # One admin left: the same button refuses, names why, and changes nothing.
        r = c.post(f"/users/{admin_id}/toggle-admin", data={"csrf_token": _csrf(c)}, follow_redirects=False)
        assert r.status_code == 303
        assert "last admin" in _error_flash(c, r.headers["location"]).lower()
        assert c.get(f"/admin/api/v1/users/{admin_id}").json()["is_admin"] is True

        c.delete(f"/admin/api/v1/users/{uid}")


def test_pending_signup_approve_flow():
    _ensure_admin()
    username = f"p8pend-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        # A visitor submits signup with no invite code → pending request.
        c.get("/signup")
        r = c.post(
            "/signup",
            data={"username": username, "password": "passw0rd123", "code": "",
                  "email": f"{username}@example.com", "csrf_token": _csrf(c)},
            follow_redirects=False,
        )
        assert r.status_code == 303

        pending = c.get("/admin/api/v1/users/pending").json()
        pid = next(p["id"] for p in pending if p["username"] == username)
        approved = c.post(f"/admin/api/v1/users/pending/{pid}/approve")
        assert approved.status_code == 200
        new_id = approved.json()["id"]

        # Approved account can log in (separate client, so the admin session stays intact).
        with TestClient(app) as u:
            u.get("/login")
            login = u.post(
                "/login",
                data={"username": username, "password": "passw0rd123", "csrf_token": u.cookies.get("lr_csrf")},
                follow_redirects=False,
            )
            assert login.status_code == 303

        assert c.delete(f"/admin/api/v1/users/{new_id}").status_code == 204


# --------------------------------------------------------------------------- virtual profiles (§6.5)
def test_virtual_profiles_api():
    _ensure_admin()
    name = f"vp-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        created = c.post(
            "/admin/api/v1/virtual",
            json={"name": name, "strategy": "fastest", "entries": ["m1", "m2", "m3"]},
        )
        assert created.status_code == 201
        pid = created.json()["id"]
        assert created.json()["entries"] == ["m1", "m2", "m3"]
        # Profiles are namespaced per owner: the public id is `username/name`.
        assert created.json()["owner"] == ADMIN_USER
        assert created.json()["public_id"] == f"{ADMIN_USER}/{name}"
        assert created.json()["share_scope"] == "owner"

        patched = c.patch(f"/admin/api/v1/virtual/{pid}", json={"strategy": "preferred_order", "entries": ["m3", "m1"]})
        assert patched.status_code == 200
        assert patched.json()["strategy"] == "preferred_order"
        assert patched.json()["entries"] == ["m3", "m1"]

        assert c.delete(f"/admin/api/v1/virtual/{pid}").status_code == 204


def test_virtual_profiles_are_per_user():
    """Virtual models are no longer admin-only: every user owns and shares their own profiles."""
    _ensure_admin()
    plain = f"plain-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        c.post("/admin/api/v1/users", json={"username": plain, "password": "passw0rd123"})
        admin_only = c.post(
            "/admin/api/v1/virtual",
            json={"name": f"adminonly-{uuid.uuid4().hex[:8]}", "entries": ["m1"]},
        ).json()

    with TestClient(app) as u:
        u.get("/login")
        u.post(
            "/login",
            data={"username": plain, "password": "passw0rd123", "csrf_token": u.cookies.get("lr_csrf")},
            follow_redirects=False,
        )
        # A non-admin may list and create their own profiles.
        assert u.get("/admin/api/v1/virtual").status_code == 200
        created = u.post("/admin/api/v1/virtual", json={"name": f"own-{uuid.uuid4().hex[:8]}", "entries": ["m1"]})
        assert created.status_code == 201
        assert created.json()["owner"] == plain
        own_id = created.json()["id"]

        # ...but cannot read, edit, or delete the admin's private (owner-scope) profile.
        assert u.get(f"/admin/api/v1/virtual/{admin_only['id']}").status_code == 404
        assert u.patch(f"/admin/api/v1/virtual/{admin_only['id']}", json={"strategy": "preferred_order"}).status_code == 403
        assert u.delete(f"/admin/api/v1/virtual/{admin_only['id']}").status_code == 403

        # Their own profile is editable, and the per-user page is reachable.
        assert u.patch(f"/admin/api/v1/virtual/{own_id}", json={"strategy": "preferred_order"}).status_code == 200
        assert u.get("/virtual").status_code == 200
        # Client keys remain self-service for non-admins.
        assert u.get("/keys").status_code == 200


# --------------------------------------------------------------------------- model costs (§6.5)
def test_model_costs_api():
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        srv = c.post(
            "/admin/api/v1/servers",
            json={"name": f"cost-{uuid.uuid4().hex[:8]}", "connect_mode": "direct",
                  "engine_url": "http://127.0.0.1:9/"},
        )
        assert srv.status_code == 201
        server_id = srv.json()["id"]
        row_id = _seed_model(server_id, f"cost-model-{uuid.uuid4().hex[:8]}")

        listed = c.get("/admin/api/v1/models").json()
        assert any(r["id"] == row_id for r in listed)

        updated = c.patch(f"/admin/api/v1/models/{row_id}",
                          json={"cost_in_per_mtok": 1.5, "cost_cached_in_per_mtok": 0.15,
                                "cost_out_per_mtok": 3.0})
        assert updated.status_code == 200
        assert updated.json()["cost_in_per_mtok"] == 1.5
        assert updated.json()["cost_cached_in_per_mtok"] == 0.15  # #162

        # Omitting a key leaves it untouched — the new field follows the same
        # "None means no change" rule the existing two already honour.
        partial = c.patch(f"/admin/api/v1/models/{row_id}", json={"cost_in_per_mtok": 2.0})
        assert partial.json()["cost_cached_in_per_mtok"] == 0.15

        # Deleting the server cascades the model row away.
        assert c.delete(f"/admin/api/v1/servers/{server_id}").status_code == 204
        assert not any(r["id"] == row_id for r in c.get("/admin/api/v1/models").json())


# --------------------------------------------------------------------------- analytics (§10.2)
def test_analytics_api_endpoints():
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        summary = c.get("/admin/api/v1/analytics/summary?window=24h")
        assert summary.status_code == 200
        assert "total" in summary.json() and "error_rate" in summary.json()
        assert c.get("/admin/api/v1/analytics/timeseries").status_code == 200
        assert c.get("/admin/api/v1/analytics/servers").status_code == 200
        assert c.get("/admin/api/v1/analytics/models").status_code == 200
        assert c.get("/admin/api/v1/analytics/live").status_code == 200


# --------------------------------------------------------------------------- config import/export (§10.2)
def test_config_export_import_json_and_yaml():
    _ensure_admin()
    profile = f"cfgvp-{uuid.uuid4().hex[:8]}"
    server = f"cfgsrv-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        c.post("/admin/api/v1/virtual", json={"name": profile, "strategy": "any", "entries": ["a", "b"]})
        c.post("/admin/api/v1/servers", json={"name": server, "connect_mode": "direct",
                                              "engine_url": "http://127.0.0.1:9/"})
        c.put("/admin/api/v1/settings", json={"queue_per_key_depth": 11})

        exported = c.get("/admin/api/v1/config?format=json")
        assert exported.status_code == 200
        doc = exported.json()
        assert doc["version"] == 2, "#253: a price now carries its server, which the version field says"
        assert doc["settings"].get("queue_per_key_depth") == 11
        assert any(s["name"] == server for s in doc["servers"])
        assert any(p["name"] == profile for p in doc["virtual_profiles"])
        # Secrets are never exported.
        assert "tunnel_token" not in str(doc) and "key_hash" not in str(doc)

        as_yaml = c.get("/admin/api/v1/config?format=yaml")
        assert as_yaml.status_code == 200
        assert "application/x-yaml" in as_yaml.headers["content-type"]
        assert yaml.safe_load(as_yaml.text)["version"] == 2

        # Import a YAML document that adds a profile and updates a setting.
        new_profile = f"cfgvp2-{uuid.uuid4().hex[:8]}"
        payload = yaml.safe_dump({
            "settings": {"queue_per_key_depth": 12},
            "virtual_profiles": [{"name": new_profile, "strategy": "preferred_order", "entries": ["x"]}],
        })
        imported = c.post("/admin/api/v1/config?format=yaml",
                          content=payload, headers={"content-type": "application/x-yaml"})
        assert imported.status_code == 200
        result = imported.json()
        assert result["profiles_created"] >= 1
        assert result["settings"] >= 1
        assert get_settings().queue_per_key_depth == 12
        assert any(p["name"] == new_profile for p in c.get("/admin/api/v1/virtual").json())

        # Cleanup: remove created config and reset settings so later tests are unaffected.
        for p in c.get("/admin/api/v1/virtual").json():
            if p["name"] in (profile, new_profile):
                c.delete(f"/admin/api/v1/virtual/{p['id']}")
        for s in c.get("/admin/api/v1/servers").json():
            if s["name"] == server:
                c.delete(f"/admin/api/v1/servers/{s['id']}")
        c.post("/settings/reset", data={"csrf_token": _csrf(c)}, follow_redirects=False)


# --------------------------------------------------------------------------- first-boot seed (§10.2)
def test_config_yaml_seed_settings():
    _ensure_admin()
    from buncha_ai.admin.config_io import seed_config_from_yaml
    from buncha_ai.settings_runtime import reset_runtime_settings

    cfg_file = get_settings().config_yaml_path  # data_dir/config.yaml (a computed property)
    wrote = not cfg_file.exists()
    cfg_file.write_text("settings:\n  queue_per_key_depth: 13\n", encoding="utf-8")

    async def _reset():
        await reset_runtime_settings()

    try:
        asyncio.run(_reset())  # guarantee the first-boot (empty-table) guard passes
        result = asyncio.run(seed_config_from_yaml())
        assert result["settings"] >= 1
        assert get_settings().queue_per_key_depth == 13
        asyncio.run(_reset())  # leave no overrides for later tests
    finally:
        if wrote:
            cfg_file.unlink(missing_ok=True)  # never leave a seed file for later startups


# --------------------------------------------------------------------------- SSR pages + actions
def test_ssr_admin_pages_render():
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        for path in ("/keys", "/users", "/virtual", "/model-costs", "/settings"):
            page = c.get(path)
            assert page.status_code == 200, path


def test_ssr_key_create_and_revoke():
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        created = c.post("/keys", data={"name": "ssr-key", "priority": "high",
                                        "csrf_token": _csrf(c)})
        assert created.status_code == 200
        assert "sk-lr-" in created.text

        key_id = next(k["id"] for k in c.get("/admin/api/v1/keys").json() if k["name"] == "ssr-key")
        revoked = c.post(f"/keys/{key_id}/revoke", data={"csrf_token": _csrf(c)}, follow_redirects=False)
        assert revoked.status_code == 303
        keys = c.get("/admin/api/v1/keys").json()
        assert next(k for k in keys if k["id"] == key_id)["revoked_at"] is not None


# --------------------------------------------------------------------------- key last-used (§10.1)
def _record_key_request(key_id: int) -> datetime:
    """Insert two request-log rows for a key (5h-old + recent) and return the recent ts."""
    recent = models.utcnow()
    older = recent - timedelta(hours=5)

    async def _go() -> None:
        async with get_session_factory()() as session:
            session.add(models.RequestLog(key_id=key_id, model_requested="lu-model", status=200, ts=older))
            session.add(models.RequestLog(key_id=key_id, model_requested="lu-model", status=200, ts=recent))
            await session.commit()

    asyncio.run(_go())
    return recent


def test_key_last_used_derived_from_request_log():
    """Key views show the newest request-log ts; a never-used key shows none."""
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        used = c.post("/admin/api/v1/keys", json={"name": f"lu-{uuid.uuid4().hex[:8]}"}).json()
        unused = c.post("/admin/api/v1/keys", json={"name": f"lu-unused-{uuid.uuid4().hex[:8]}"}).json()
        key_id = used["id"]
        # A brand-new key has no usage yet.
        assert used["last_used_at"] is None
        assert unused["last_used_at"] is None

        recent = _record_key_request(key_id)
        listed = next(k for k in c.get("/admin/api/v1/keys").json() if k["id"] == key_id)
        assert listed["last_used_at"] is not None
        parsed = datetime.fromisoformat(listed["last_used_at"])
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        # The newest ts wins over the 5h-old row.
        assert abs((parsed - recent).total_seconds()) < 2

        # The web page renders the derived column: used key shows a date, unused shows "never".
        page = c.get("/keys")
        assert page.status_code == 200
        assert "never" in page.text

        for kid in (key_id, unused["id"]):
            c.post(f"/keys/{kid}/revoke", data={"csrf_token": _csrf(c)})

        # #161: the create-key form is collapsed by default (details pattern from #140),
        # and an SSR create still flashes the new key (the flash lives outside the
        # details) while leaving the details open so the shown-once value is copyable.
        created = c.post("/keys", data={"csrf_token": _csrf(c), "name": "p8-collapse"},
                         follow_redirects=True)
        assert "New key created" in created.text
        assert '<details class="admin-create" open>' in created.text


def test_the_generated_key_block_offers_a_copy_button():
    """#740: the shown-once key value is one click from the clipboard, and holds one copy of itself.

    The ticket asked for a copy-to-clipboard icon on the generated key. The value is the reason this
    test exists rather than a lint: it is printed once at creation, stored only as a SHA-256 hash
    (#247), and cannot be read back — so a select-and-copy gesture that grabs 50 of a key's 51
    characters produces a credential that authenticates nothing and cannot be recovered from the page
    that showed it.

    Three things are pinned, in the order they can break:

    * the button exists, is a `<button type="button">` (not a submit inside the create form, which
      would mint a second key on every click), and carries the label;
    * it copies **by id** — `data-copy-target`, not `data-copy` — so the secret is written into the
      DOM exactly once. A `data-copy="{{ new_key }}"` would put a second, attribute-visible copy of
      the credential on the one page whose job is not to leave credentials lying about, and the
      browser's devtools and any HTML-paste destination read attributes;
    * the id it names is the id the block actually carries, which is the pair that fails silently —
      a button pointing at a missing id copies `null` and does nothing, with no error anywhere.

    The script side is #281's existing delegation (`static/ui.js`, `.copy-btn`), asserted there in
    `test_the_copy_button_has_one_implementation_for_two_shapes`; this is the markup half.
    """
    _ensure_admin()
    name = f"p740-copy-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        created = c.post("/keys", data={"csrf_token": _csrf(c), "name": name}, follow_redirects=True)
        assert created.status_code == 200
        assert "New key created" in created.text

        # The block and the button, both present.
        assert '<pre class="cmd" id="new-key">' in created.text
        assert 'class="link copy-btn"' in created.text
        assert "Copy key" in created.text

        # It is a button outside any form, so clicking it cannot submit the create form.
        btn = re.search(r'<button[^>]*class="link copy-btn"[^>]*>', created.text)
        assert btn is not None, "the copy button is gone"
        assert 'type="button"' in btn.group(0), (
            "a copy button without type=button defaults to submit, so a click would mint another key"
        )
        block_end = created.text.index("</pre>")
        assert btn.start() > block_end, (
            "the copy button must sit after the key block, not inside the create form above it"
        )

        # The copy is by id, and the id resolves — the pair that fails silently when out of step.
        target = re.search(r'data-copy-target="([^"]+)"', btn.group(0))
        assert target is not None, "the button does not name a block to copy"
        assert f'id="{target.group(1)}"' in created.text, (
            f"the button copies #{target.group(1)}, which no element carries"
        )
        assert "data-copy=" not in btn.group(0), (
            "the secret must not be duplicated into an attribute; copy the block by id instead"
        )

        # The icon is inline SVG: no third-party asset, no CDN, and it inherits the button's colour.
        assert "<svg" in created.text[btn.start():btn.start() + 600], (
            "the copy affordance has no icon"
        )
        assert "http" not in created.text[btn.start():btn.start() + 600].split("<svg")[1].split(">")[0], (
            "the icon must not reach out to a network asset"
        )

        # And the key itself is still printed — the button is an addition, not a replacement.
        assert "sk-lr-" in created.text
        # Reloaded without a create, the value is gone and so is the button: nothing leaked into a
        # page that can be re-read.
        again = c.get("/keys")
        assert "new-key" not in again.text or "sk-lr-" not in again.text


def test_new_servers_default_to_one_concurrent():
    """#145: every create path defaults a new server to max_concurrent=1.

    Self-hosted single-model engines misbehave with >1 request in flight, so 1 must be
    the accidental safe choice on the SSR form and REST ServerCreate alike — and the
    value must stay editable per server afterwards.
    """
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        # SSR registration form: no max_concurrent field is submitted at all, so this
        # catches the DB-model default that the form relies on. A successful registration
        # re-renders /servers with the create confirmation + connect command (200, not a redirect).
        ssr_name = f"ssrdef-{uuid.uuid4().hex[:8]}"
        r = c.post("/servers", data={"name": ssr_name, "connect_mode": "tunnel",
                                     "csrf_token": _csrf(c)}, follow_redirects=False)
        assert r.status_code == 200
        assert ssr_name in r.text
        ssr = next(s for s in c.get("/admin/api/v1/servers").json() if s["name"] == ssr_name)
        assert ssr["max_concurrent"] == 1

        # REST ServerCreate default.
        rest_name = f"restdef-{uuid.uuid4().hex[:8]}"
        created = c.post("/admin/api/v1/servers", json={"name": rest_name})
        assert created.status_code == 201
        assert created.json()["max_concurrent"] == 1

        # Still editable: the SSR settings form sets it explicitly.
        u = c.post(
            f"/servers/{ssr['id']}",
            data={"name": ssr_name, "engine_url": "http://127.0.0.1:9/", "max_concurrent": 4,
                  "node_type": "auto", "share_scope": "owner", "csrf_token": _csrf(c)},
            follow_redirects=False,
        )
        assert u.status_code == 303
        again = next(s for s in c.get("/admin/api/v1/servers").json() if s["id"] == ssr["id"])
        assert again["max_concurrent"] == 4


def test_ssr_server_update_and_tombstone_delete():
    _ensure_admin()
    name = f"ssrsrv-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        srv = c.post("/admin/api/v1/servers", json={"name": name, "connect_mode": "direct",
                                                    "engine_url": "http://127.0.0.1:9/"})
        server_id = srv.json()["id"]
        _seed_model(server_id, f"ssrmodel-{uuid.uuid4().hex[:8]}")

        page = c.get("/servers")
        assert page.status_code == 200
        assert name in page.text

        updated = c.post(
            f"/servers/{server_id}",
            data={"name": name, "engine_url": "http://127.0.0.1:9/", "max_concurrent": 4,
                  "node_type": "fast", "share_scope": "all", "csrf_token": _csrf(c)},
            follow_redirects=False,
        )
        assert updated.status_code == 303
        listed = next(s for s in c.get("/admin/api/v1/servers").json() if s["id"] == server_id)
        assert listed["max_concurrent"] == 4
        assert listed["node_type"] == "fast"

        # Soft delete: the server is tombstoned (kept + badged), its dial target wiped.
        deleted = c.post(f"/servers/{server_id}/delete", data={"csrf_token": _csrf(c)},
                         follow_redirects=False)
        assert deleted.status_code == 303
        tomb = next(s for s in c.get("/admin/api/v1/servers").json() if s["id"] == server_id)
        assert tomb["deleted"] is True
        assert tomb["engine_url"] == ""
        # The active-only filter hides the tombstone; the friendly name is retained.
        assert server_id not in {s["id"] for s in c.get("/admin/api/v1/servers?deleted=active").json()}
        assert tomb["name"] == name
        # Operational model row is dropped (stats are not).
        assert not any(r["server_id"] == server_id for r in c.get("/admin/api/v1/models").json())
