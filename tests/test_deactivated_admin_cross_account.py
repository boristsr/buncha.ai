"""#944: a suspended administrator keeps its own objects and loses cross-account authority.

#292 decided what a deactivation means: identity keeps working (the account must still see why its
fleet stopped, revoke the tunnel token sitting on someone's agent, and delete itself — #294 needs that
reachable), writes that *make* things refuse, and routing goes dark. #292 also decided that
administrative authority is the router's rather than the account's, and `require_admin` enforces that.

What it did not reach is the much larger surface that authenticates with `require_user` and then reads
the raw flag:

```python
if server is None or (server.owner_id != user.id and not user.is_admin):   # admin/servers.py:_get_owned
```

so an offboarded administrator holding a still-valid session cookie or admin API token kept full
cross-tenant control while the operator believed the suspension had removed it — another account's
servers, keys, profiles, model rows, and fleet-wide analytics.

Pinned here, per route family, from the suspended account's own bearer token:

* **a foreign object is refused and unchanged** — 403 or 404 (the two are both correct: `404` where the
  owner-or-admin predicate hides the row's existence, `403` where a dependency refuses the caller), with
  the database state asserted afterwards so a route cannot answer an error while still writing;
* **listings become own-scope** — servers, keys, and analytics rows, so fleet-wide read access goes with
  the authority rather than staying;
* **own objects still work** — the same account can still edit, disable, revoke and delete what it owns.
  Without this the fix would be "a suspension makes the credential inert", which #292 refuses, and the
  account would lose the recourse the suspension exists to preserve;
* **an active administrator is unaffected** — the control that keeps this from being a global
  admin-disable.
"""
from __future__ import annotations

import asyncio
import html
import json
import os
import re
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlmodel import SQLModel, select

from buncha_ai.auth.account_state import DISABLED_ADMIN_REFUSAL
from buncha_ai.auth.tokens import generate_client_key, hash_token, key_prefix
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import (
    AdminApiToken,
    ClientKey,
    ConnectMode,
    KeyPriority,
    ModelBenchmark,
    ModelStatus,
    RequestLog,
    Server,
    ServerModel,
    ShareScope,
    User,
    VirtualProfile,
)
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
USER_PASS = "passw0rd123"
DEAD_ENGINE = "http://127.0.0.1:9/"


# --------------------------------------------------------------------------- fixtures
def _ensure_tables() -> None:
    async def _go() -> None:
        async with get_engine().begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
        async with get_session_factory()() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            if admin is None:
                session.add(User(username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS),
                                 is_admin=True))
                await session.commit()

    asyncio.run(_go())


def _add_user(username: str, *, admin: bool = False) -> int:
    async def _go() -> int:
        async with get_session_factory()() as session:
            user = User(username=username, password_hash=hash_password(USER_PASS), is_admin=admin)
            session.add(user)
            await session.commit()
            assert user.id is not None
            return user.id

    return asyncio.run(_go())


def _add_token(user_id: int) -> str:
    raw = f"lr-944-{uuid.uuid4().hex}"

    async def _go() -> None:
        async with get_session_factory()() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            assert admin is not None and admin.id is not None
            session.add(AdminApiToken(user_id=user_id, created_by=admin.id, name="944-authority",
                                      token_hash=hash_token(raw)))
            await session.commit()

    asyncio.run(_go())
    return raw


def _suspend(user_id: int) -> None:
    """The operator's act, through the door an operator actually has."""
    with TestClient(app) as c:
        c.get("/login")
        r = c.post("/login", data={"username": ADMIN_USER, "password": ADMIN_PASS,
                                   "csrf_token": c.cookies.get("lr_csrf")},
                   follow_redirects=False)
        assert r.status_code == 303
        assert c.patch(f"/admin/api/v1/users/{user_id}", json={"is_active": False}).status_code == 200


def _server(owner_id: int, *, prefix: str = "s944") -> int:
    name = f"{prefix}-{uuid.uuid4().hex[:10]}"

    async def _go() -> int:
        async with get_session_factory()() as session:
            srv = Server(owner_id=owner_id, name=name, connect_mode=ConnectMode.direct,
                         engine_url=DEAD_ENGINE, max_concurrent=3, share_scope=ShareScope.owner)
            session.add(srv)
            await session.commit()
            assert srv.id is not None
            return srv.id

    return asyncio.run(_go())


def _key_id(key_hash: str) -> int:
    async def _go() -> int:
        async with get_session_factory()() as session:
            row = (await session.exec(select(ClientKey).where(
                ClientKey.key_hash == key_hash))).first()
            assert row is not None and row.id is not None
            return row.id

    return asyncio.run(_go())


def _key(owner_id: int) -> int:
    raw = generate_client_key()

    async def _go() -> None:
        async with get_session_factory()() as session:
            session.add(ClientKey(user_id=owner_id, name=f"k944-{uuid.uuid4().hex[:8]}",
                                  key_hash=hash_token(raw), key_prefix=key_prefix(raw),
                                  priority=KeyPriority.high))
            await session.commit()

    asyncio.run(_go())
    return _key_id(hash_token(raw))


def _profile(owner_id: int) -> int:
    name = f"p944-{uuid.uuid4().hex[:10]}"

    async def _go() -> int:
        async with get_session_factory()() as session:
            profile = VirtualProfile(owner_id=owner_id, name=name, share_scope=ShareScope.owner,
                                     entries_json=json.dumps([]))
            session.add(profile)
            await session.commit()
            assert profile.id is not None
            return profile.id

    return asyncio.run(_go())


def _advertise(server_id: int, model_id: str) -> None:
    """Give the machine one advertised model, so a benchmark press is a real request and not a `422`
    for a name it does not serve — the refusal this test is looking for has to come from authority."""
    async def _go() -> None:
        async with get_session_factory()() as session:
            session.add(ServerModel(server_id=server_id, model_id=model_id,
                                    status=ModelStatus.ready))
            await session.commit()

    asyncio.run(_go())


def _benchmark_count(server_id: int) -> int:
    async def _go() -> int:
        async with get_session_factory()() as session:
            return len((await session.exec(
                select(ModelBenchmark).where(ModelBenchmark.server_id == server_id))).all())

    return asyncio.run(_go())


def _fields(table: str, row_id: int) -> dict:
    """The row as stored, for the "nothing was written" half of each refusal."""
    model = {"server": Server, "key": ClientKey, "profile": VirtualProfile}[table]

    async def _go() -> dict:
        async with get_session_factory()() as session:
            row = await session.get(model, row_id)
            assert row is not None
            return {
                "owner": row.owner_id if table == "server" else getattr(row, "user_id", None),
                "max_concurrent": getattr(row, "max_concurrent", None),
                "enabled": getattr(row, "enabled", None),
                "revoked_at": getattr(row, "revoked_at", None),
                "priority": getattr(row, "priority", None),
                "deleted_at": getattr(row, "deleted_at", None),
                "entries_json": getattr(row, "entries_json", None),
            }

    return asyncio.run(_go())


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# --------------------------------------------------------------------------- foreign servers
@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("get", "", None),
        ("patch", "", {"max_concurrent": 2}),
        ("delete", "", None),
        ("post", "/refresh", None),
        ("post", "/disable", None),
        ("post", "/enable", None),
        ("post", "/regenerate-token", None),
        ("post", "/revoke", None),
        ("post", "/regenerate-token", None),
        ("post", "/revoke", None),
        ("get", "/models", None),
        ("get", "/edits", None),
        ("get", "/connect-instructions", None),
    ],
)
def test_a_suspended_admin_cannot_touch_another_accounts_server(
    method: str, path: str, body: dict | None
) -> None:
    """The ticket's list, on the door each one actually uses.

    These routes authenticate with `require_user` (or `require_active_account`) and then decide with the
    raw `is_admin` flag, so a suspended administrator passed the dependency and the predicate in that
    order and got its way. The assertion is two-part on purpose: the answer must be a refusal, and the
    row must still be what it was — a route that writes and then errors is the failure this guards.

    The `patch` case lowers concurrency rather than raising it, so the refusal can only come from the
    authority rule: #243 lets an administrator reduce a machine they do not own, and a rise would have
    been refused by the foreign-edit guard on an active admin too — that answer would prove nothing
    about deactivation. The control test below makes the same edit as an active administrator and gets
    200.
    """
    _ensure_tables()
    owner = _add_user(f"own944-{uuid.uuid4().hex[:8]}")
    admin_id = _add_user(f"adm944-{uuid.uuid4().hex[:8]}", admin=True)
    sid = _server(owner)
    token = _add_token(admin_id)
    _suspend(admin_id)  # the operator suspends the administrator itself

    before = _fields("server", sid)
    kwargs = {} if body is None else {"json": body}  # httpx refuses `json=None` on GET/DELETE
    with TestClient(app) as c:
        r = getattr(c, method)(f"/admin/api/v1/servers/{sid}{path}",
                               headers=_bearer(token), **kwargs)
    assert r.status_code in (403, 404), f"{method.upper()} {path} answered {r.status_code}: {r.text}"
    assert _fields("server", sid) == before


def test_a_suspended_admin_gets_the_suspension_sentence_not_a_mystery() -> None:
    """Where a dependency refuses, it says which authority is gone and who can restore it (#292)."""
    _ensure_tables()
    owner = _add_user(f"own944b-{uuid.uuid4().hex[:8]}")
    admin_id = _add_user(f"adm944b-{uuid.uuid4().hex[:8]}", admin=True)
    sid = _server(owner)
    token = _add_token(admin_id)
    _suspend(admin_id)

    with TestClient(app) as c:
        r = c.get(f"/admin/api/v1/servers/{sid}", headers=_bearer(token))
        assert r.status_code == 404, r.text  # the row's existence is not confirmed to a suspended admin
        r2 = c.get("/admin/api/v1/settings", headers=_bearer(token))
        assert r2.status_code == 403
        assert DISABLED_ADMIN_REFUSAL in r2.json()["detail"]


# --------------------------------------------------------------------------- foreign keys and profiles
def test_a_suspended_admin_cannot_revoke_or_edit_another_accounts_key() -> None:
    _ensure_tables()
    owner = _add_user(f"own944k-{uuid.uuid4().hex[:8]}")
    admin_id = _add_user(f"adm944k-{uuid.uuid4().hex[:8]}", admin=True)
    kid = _key(owner)
    token = _add_token(admin_id)
    _suspend(admin_id)

    before = _fields("key", kid)
    with TestClient(app) as c:
        patch = c.patch(f"/admin/api/v1/keys/{kid}", json={"priority": "low"},
                        headers=_bearer(token))
        delete = c.delete(f"/admin/api/v1/keys/{kid}", headers=_bearer(token))
        snippets = c.get(f"/admin/api/v1/keys/{kid}/snippets", headers=_bearer(token))
    assert patch.status_code in (403, 404), patch.text
    assert delete.status_code != 204, "a foreign key was revoked by a suspended admin"
    assert snippets.status_code in (403, 404), snippets.text
    assert _fields("key", kid) == before


def test_a_suspended_admin_cannot_edit_or_delete_another_accounts_profile() -> None:
    _ensure_tables()
    owner = _add_user(f"own944p-{uuid.uuid4().hex[:8]}")
    admin_id = _add_user(f"adm944p-{uuid.uuid4().hex[:8]}", admin=True)
    pid = _profile(owner)
    token = _add_token(admin_id)
    _suspend(admin_id)

    before = _fields("profile", pid)
    with TestClient(app) as c:
        patch = c.patch(f"/admin/api/v1/virtual/{pid}", json={"share_scope": "all"},
                        headers=_bearer(token))
        delete = c.delete(f"/admin/api/v1/virtual/{pid}", headers=_bearer(token))
    assert patch.status_code in (403, 404), patch.text
    assert delete.status_code != 204, "a foreign profile was deleted by a suspended admin"
    assert _fields("profile", pid) == before


# --------------------------------------------------------------------------- a press costs someone's GPU
def test_a_suspended_admin_cannot_benchmark_another_accounts_machine() -> None:
    """The one route on that list that spends something rather than reading it (#413).

    A benchmark press takes the machine's only slot and burns one of its bound of presses per day, so
    "the answer was only a measurement" is not a harmless leak: an offboarded administrator could hold
    somebody else's machine busy and use up the budget its owner has for their own calibration. The
    engine here is deliberately dead — a press against nothing still stores its failed row, which is
    exactly what makes the second assertion the one that matters. Nothing was reached, so nothing was
    written.
    """
    _ensure_tables()
    owner = _add_user(f"own944b-{uuid.uuid4().hex[:8]}")
    admin_id = _add_user(f"adm944b-{uuid.uuid4().hex[:8]}", admin=True)
    sid = _server(owner, prefix="s944bm")
    model = f"bm944-{uuid.uuid4().hex[:8]}"
    _advertise(sid, model)
    token = _add_token(admin_id)
    _suspend(admin_id)

    with TestClient(app) as c:
        r = c.post(f"/admin/api/v1/servers/{sid}/benchmark", json={"model": model},
                   headers=_bearer(token))
    assert r.status_code in (403, 404), f"benchmark answered {r.status_code}: {r.text}"
    assert _benchmark_count(sid) == 0, "a press ran, and the machine's daily bound paid for it"


# --------------------------------------------------------------------------- own scope on reads
def test_a_suspended_admins_listings_and_analytics_are_its_own_rows() -> None:
    """Cross-tenant *reading* is authority too: fleet listings and the request ledger.

    A unique model name per row is what makes this countable in a shared test database: the suspended
    admin's answer must carry its own ledger row and not the other account's.
    """
    _ensure_tables()
    owner = _add_user(f"own944r-{uuid.uuid4().hex[:8]}")
    admin_id = _add_user(f"adm944r-{uuid.uuid4().hex[:8]}", admin=True)
    foreign_server = _server(owner, prefix="s944r")
    foreign_key = _key(owner)
    own_server = _server(admin_id, prefix="s944own")
    own_key = _key(admin_id)
    token = _add_token(admin_id)

    foreign_model = f"foreign-{uuid.uuid4().hex[:8]}"
    own_model = f"own-{uuid.uuid4().hex[:8]}"

    async def _write_logs() -> None:
        async with get_session_factory()() as session:
            session.add_all([
                RequestLog(user_id=owner, key_id=foreign_key, server_id=foreign_server,
                           model_requested=foreign_model, model_resolved=foreign_model, status=200),
                RequestLog(user_id=admin_id, key_id=own_key, server_id=own_server,
                           model_requested=own_model, model_resolved=own_model, status=200),
            ])
            await session.commit()

    asyncio.run(_write_logs())
    _suspend(admin_id)

    with TestClient(app) as c:
        servers = {s["id"] for s in c.get("/admin/api/v1/servers", headers=_bearer(token)).json()}
        keys = {k["id"] for k in c.get("/admin/api/v1/keys", headers=_bearer(token)).json()}
        rows = c.get("/admin/api/v1/analytics/requests?limit=500", headers=_bearer(token)).json()
    assert servers == {own_server}, servers
    assert keys == {own_key}, keys
    models = {r.get("model") for r in rows}  # the ledger row's key is `model`, not `model_requested`
    assert own_model in models and foreign_model not in models, models


# --------------------------------------------------------------------------- the two controls
def test_a_suspended_admin_still_manages_its_own_objects() -> None:
    """#292's promise: a suspension is a suspension, not an evaporation.

    The same token that cannot reach a foreign row must still edit, disable and delete its own. A fix
    that made the credential inert would look like a pass on every test above and would take away the
    recourse the door is deliberately left unlocked for.
    """
    _ensure_tables()
    admin_id = _add_user(f"adm944own-{uuid.uuid4().hex[:8]}", admin=True)
    sid = _server(admin_id, prefix="s944keep")
    token = _add_token(admin_id)
    _suspend(admin_id)

    with TestClient(app) as c:
        got = c.get(f"/admin/api/v1/servers/{sid}", headers=_bearer(token))
        assert got.status_code == 200, got.text
        patched = c.patch(f"/admin/api/v1/servers/{sid}", json={"max_concurrent": 7},
                          headers=_bearer(token))
        assert patched.status_code == 200, patched.text
        disabled = c.post(f"/admin/api/v1/servers/{sid}/disable", headers=_bearer(token))
        assert disabled.status_code == 200, disabled.text
        deleted = c.delete(f"/admin/api/v1/servers/{sid}", headers=_bearer(token))
        assert deleted.status_code == 204, deleted.text


def test_an_active_admin_still_has_cross_account_authority() -> None:
    """The control: the flag still means what it means while the account is live."""
    _ensure_tables()
    owner = _add_user(f"own944c-{uuid.uuid4().hex[:8]}")
    admin_id = _add_user(f"adm944c-{uuid.uuid4().hex[:8]}", admin=True)
    sid = _server(owner, prefix="s944c")
    token = _add_token(admin_id)

    with TestClient(app) as c:
        got = c.get(f"/admin/api/v1/servers/{sid}", headers=_bearer(token))
        assert got.status_code == 200, got.text
        patched = c.patch(f"/admin/api/v1/servers/{sid}", json={"max_concurrent": 2},
                          headers=_bearer(token))
        assert patched.status_code == 200, patched.text
        servers = {s["id"] for s in c.get("/admin/api/v1/servers", headers=_bearer(token)).json()}
    assert sid in servers
    assert _fields("server", sid)["max_concurrent"] == 2


# --------------------------------------------------------------------------- #944's amendment: the pages
WEB = Path(__file__).resolve().parents[1] / "packages/router/src/buncha_ai/admin/web.py"


def _web_slice(start: str, end: str) -> str:
    """One stretch of `admin/web.py` between two anchors, for the source-level half of this check."""
    src = WEB.read_text(encoding="utf-8")
    i = src.index(start)
    return src[i:src.index(end, i)]


def _page_login(client: TestClient, username: str, password: str) -> None:
    """A browser session for the account whose authority is being measured."""
    client.get("/login")
    r = client.post("/login", data={"username": username, "password": password,
                                    "csrf_token": client.cookies.get("lr_csrf")},
                    follow_redirects=False)
    assert r.status_code == 303, f"{username} could not sign in"


def _csrf(client: TestClient) -> str:
    return client.cookies.get("lr_csrf")


def _model_row(server_id: int, model_id: str) -> tuple[int, str]:
    """The row's id and its stored params as they are *before* the attempt."""
    async def _go() -> tuple[int, str]:
        async with get_session_factory()() as session:
            row = (await session.exec(
                select(ServerModel).where(ServerModel.server_id == server_id,
                                          ServerModel.model_id == model_id)
            )).first()
            assert row is not None and row.id is not None
            return row.id, row.params_json

    return asyncio.run(_go())


def _stored_params(row_id: int) -> str:
    async def _go() -> str:
        async with get_session_factory()() as session:
            row = await session.get(ServerModel, row_id)
            assert row is not None
            return row.params_json

    return asyncio.run(_go())


def _server_name(server_id: int) -> str:
    async def _go() -> str:
        async with get_session_factory()() as session:
            row = await session.get(Server, server_id)
            assert row is not None
            return row.name

    return asyncio.run(_go())


def _flash(client: TestClient, path: str) -> str:
    """The flashes on the page the refusal redirected to, as plain text."""
    page = client.get(path).text
    hits = [re.sub(r"<[^>]+>", " ", m.group(1))
            for m in re.finditer(r'class="flash flash-\w+"[^>]*>(.*?)</div>', page, re.S)]
    return html.unescape(" | ".join(hits))


def _suspend_admin_pair() -> tuple[str, int, int, int]:
    """A suspended administrator, its own machine, and a foreign one, each with a model.

    The administrator's own rows must stay visible — #292's whole point is that a suspension leaves
    the account able to see why its fleet stopped — so the assertion is *own scope*, not *nothing*.
    """
    _ensure_tables()
    name = f"susp944-{uuid.uuid4().hex[:8]}"
    uid = _add_user(name, admin=True)
    own = _server(uid, prefix="own944")
    _advertise(own, "own-model")
    other = _add_user(f"peer944-{uuid.uuid4().hex[:8]}")
    foreign = _server(other, prefix="for944")
    _advertise(foreign, "foreign-model")
    _suspend(uid)
    return name, uid, own, foreign


def test_the_model_costs_page_is_own_scope_for_a_suspended_admin() -> None:
    """`model_costs_page` decided with the raw flag, so a parked admin read every account's prices."""
    name, _uid, own, foreign = _suspend_admin_pair()
    with TestClient(app) as client:
        _page_login(client, name, USER_PASS)
        page = client.get("/model-costs")
        assert page.status_code == 200, page.text
        assert _server_name(own) in page.text
        assert _server_name(foreign) not in page.text, "the fleet's prices were still listed"


def test_the_model_params_page_is_own_scope_for_a_suspended_admin() -> None:
    """`_visible_model_rows` had the same raw flag, so the params listing was fleet-wide too."""
    name, _uid, own, foreign = _suspend_admin_pair()
    with TestClient(app) as client:
        _page_login(client, name, USER_PASS)
        page = client.get("/model-params")
        assert page.status_code == 200, page.text
        assert _server_name(own) in page.text
        assert _server_name(foreign) not in page.text


def test_a_suspended_admin_cannot_write_a_foreign_model_row_through_the_params_door() -> None:
    """`_visible_model_row` is the gate on `/model-params/{id}`, `/copy` and `/apply`.

    The refusal is the page's existing "not found" answer — a foreign row's existence is not this
    caller's to learn — and the row's stored params are asserted unchanged, so an error cannot answer
    while the write still lands.
    """
    name, _uid, _own, foreign = _suspend_admin_pair()
    row_id, before = _model_row(foreign, "foreign-model")
    with TestClient(app) as client:
        _page_login(client, name, USER_PASS)
        r = client.post(f"/model-params/{row_id}",
                        data={"f_temperature": "0.9", "csrf_token": _csrf(client)},
                        follow_redirects=False)
        assert r.status_code == 303
        assert "Model row not found." in _flash(client, "/model-params")
        assert _stored_params(row_id) == before, (
            "the foreign row was retuned by an account with no authority on it"
        )


def test_an_active_admin_still_reads_the_fleet_on_both_pages() -> None:
    """The control: this is a suspension rule, not a page-level admin disable."""
    _ensure_tables()
    admin = f"act944-{uuid.uuid4().hex[:8]}"
    _add_user(admin, admin=True)
    foreign = _server(_add_user(f"peer944b-{uuid.uuid4().hex[:8]}"), prefix="for944b")
    _advertise(foreign, "foreign-model-b")
    with TestClient(app) as client:
        _page_login(client, admin, USER_PASS)
        assert _server_name(foreign) in client.get("/model-costs").text
        assert _server_name(foreign) in client.get("/model-params").text


@pytest.mark.parametrize("start,end", [
    ("async def model_costs_page(", '@router.post("/model-costs/{row_id}")'),
    ("async def _visible_model_rows(", '@router.get("/model-params")'),
    ("async def _visible_model_row(", '@router.get("/model-params")'),
])
def test_the_three_page_scopes_ask_the_rule_and_not_the_flag(start: str, end: str) -> None:
    """The mechanism is the predicate, so no later edit can put the raw flag back here.

    The page tests above measure the behaviour. This one watches the source, for the same reason
    `tests/test_invite_single_use_race.py` watches which session method this repo may call: #944's
    rule is that *one* predicate answers "is this authority live", and a second spelling of it is how
    one door suspends an account and another does not.
    """
    stretch = _web_slice(start, end)
    assert "admin_authority_holds(user)" in stretch, f"{start} does not ask the rule"
    assert "user.is_admin" not in stretch, f"{start} still reads the raw flag"


def test_the_pool_page_builds_its_principal_from_the_rule_not_the_flag() -> None:
    """`/virtual`'s `KeyPrincipal(is_admin=…)` is the fourth raw-flag read.

    Nothing in the admission path reads `KeyPrincipal.is_admin` today:
    `proxy/eligibility.authorized_servers` widens a caller through share scope, grants and privacy
    mode, never through this field, so no page shows a difference for a parked account. The argument
    is still the authority a caller carries, and a consumer added later must not inherit a flag that
    outlives the account's suspension. Asserted at the source, because there is no behaviour to
    measure yet — and that is stated rather than implied.
    """
    stretch = _web_slice("@router.get(\"/virtual\")", "# Per-model offline highlight")
    assert "is_admin=admin_authority_holds(user)" in stretch
    assert "is_admin=user.is_admin" not in stretch
