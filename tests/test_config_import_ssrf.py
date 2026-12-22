"""#945: a config-import update is validated by the **row's** mode, not the entry's.

`_apply_servers` reads the entry's `connect_mode` once, defaulting to `tunnel` when the entry says
nothing, and the update branch used that same value to decide whether to run the SSRF guard. An entry
naming a server that is really `direct` — which is what a partial document does, and what an
`engine_url`-only edit looks like — therefore skipped the guard entirely and assigned the URL. What
that let a caller store was everything `validate_engine_url` refuses: the always-blocked metadata set,
a private address under the hardened posture (#277), and credentials in the URL (#275). Discovery,
health and proxy traffic then dial whatever landed.

Reachable from both doors: `POST /admin/api/v1/config` (admin) and
`POST /admin/api/v1/config/account` (#336, any active account acting on its own rows), which is why
half of these tests use an ordinary operator's bearer token rather than an admin's session.

Pinned here:

* **an update entry cannot choose which validator applies** — omitting `connect_mode`, or saying
  `"tunnel"`, about a direct row still runs the guard, refuses the row, and leaves the stored URL
  exactly as it was;
* **the entry-level shape is unchanged** — the import skips (and logs) the refused field rather than
  failing the document, so an exported fleet stays re-importable;
* **a legitimate re-point still lands** from an entry that says nothing about the mode, which is the
  assertion that stops this fix from becoming a blanket refusal;
* **a tunnel row is still never validated as direct** — the router dials nothing at its URL; the
  agent dials it on the engine's own machine (#283), and the create branch has never validated it.

The switch-off half of the guard (`allow_private_engine_urls=false`, #277) is pinned in
`tests/test_engine_guard_revocation.py`; once this branch calls `validate_engine_url` at all, that
posture applies to imports through the same function.
"""
from __future__ import annotations

import asyncio
import os
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlmodel import SQLModel, select
from structlog.testing import capture_logs

from buncha_ai.auth.tokens import hash_token
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import AdminApiToken, ConnectMode, Server, User
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
USER_PASS = "passw0rd123"
STORED = "http://127.0.0.1:9/"
METADATA = "http://169.254.169.254/latest/meta-data/"
WITH_CREDENTIALS = "http://user:secret@127.0.0.1:9/"
# The half of the guard's sentence each refused URL produces, so the assertion says which rule it
# expected rather than just "something raised".
WHY = {METADATA: "blocked address", WITH_CREDENTIALS: "credentials"}
SCOPED_POST = "/admin/api/v1/config/account?format=json"
ADMIN_POST = "/admin/api/v1/config?format=json"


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


def _add_minted_token(user_id: int) -> str:
    raw = f"lr-945-{uuid.uuid4().hex}"

    async def _go() -> None:
        async with get_session_factory()() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            assert admin is not None and admin.id is not None
            session.add(AdminApiToken(user_id=user_id, created_by=admin.id, name="945-import-test",
                                      token_hash=hash_token(raw)))
            await session.commit()

    asyncio.run(_go())
    return raw


def _add_server(owner_id: int, *, prefix: str = "imp945", tunnel: bool = False) -> str:
    name = f"{prefix}-{uuid.uuid4().hex[:10]}"

    async def _go() -> str:
        async with get_session_factory()() as session:
            srv = Server(owner_id=owner_id, name=name,
                         connect_mode=ConnectMode.tunnel if tunnel else ConnectMode.direct,
                         engine_url=STORED, max_concurrent=2)
            session.add(srv)
            await session.commit()
            return srv.name

    asyncio.run(_go())
    return name


def _url(name: str) -> str:
    async def _go() -> str:
        async with get_session_factory()() as session:
            srv = (await session.exec(select(Server).where(Server.name == name))).first()
            assert srv is not None
            return srv.engine_url or ""

    return asyncio.run(_go())


# --------------------------------------------------------------------------- the update entry
@pytest.mark.parametrize("entry_mode", [None, "tunnel"], ids=["mode-omitted", "mode-says-tunnel"])
@pytest.mark.parametrize("target", [METADATA, WITH_CREDENTIALS],
                         ids=["metadata-address", "credentials-in-url"])
def test_an_update_entry_cannot_choose_which_validator_applies(
    entry_mode: str | None, target: str
) -> None:
    """The ticket's exploit, on the door an ordinary account holds.

    `engine_url` alone is a legal partial entry — a fleet document that only re-points one machine
    says nothing about how that machine is connected. Reading the mode off the entry made the guard's
    answer depend on what the caller typed rather than on what the row is, so the metadata address
    and a URL carrying a password both stored on a `direct` row and were then dialled.
    """
    _ensure_tables()
    owner = _add_user(f"imp945-owner-{uuid.uuid4().hex[:8]}")
    name = _add_server(owner)
    token = _add_minted_token(owner)
    entry: dict = {"name": name, "engine_url": target}
    if entry_mode is not None:
        entry["connect_mode"] = entry_mode

    with TestClient(app) as c:
        with capture_logs() as logs:
            r = c.post(SCOPED_POST, json={"servers": [entry]},
                       headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["servers_skipped"] >= 1 and body["servers_updated"] == 0, body
        refusals = [e for e in logs if e["event"] == "config_server_skipped"]
        assert refusals, [e["event"] for e in logs]
        assert WHY[target] in refusals[-1]["reason"], refusals[-1]["reason"]

    assert _url(name) == STORED, "the refused URL was assigned anyway"


def test_a_direct_row_can_still_be_repointed_by_an_entry_that_says_nothing_about_mode() -> None:
    """The guard runs on the row's mode; it does not refuse the entry for lacking one.

    Without this, "always validate a direct row" could be satisfied by rejecting every partial entry,
    which would break the declarative-fleet pattern the guide recommends. A permitted loopback URL
    from the same shape of entry still lands, and still counts as an update.
    """
    _ensure_tables()
    owner = _add_user(f"imp945-ok-{uuid.uuid4().hex[:8]}")
    name = _add_server(owner)
    token = _add_minted_token(owner)

    with TestClient(app) as c:
        r = c.post(SCOPED_POST, json={"servers": [{"name": name,
                                                  "engine_url": "http://127.0.0.1:8123/"}]},
                   headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200, r.text
        assert r.json()["servers_updated"] == 1, r.json()

    assert _url(name) == "http://127.0.0.1:8123/"


def test_a_tunnel_row_is_still_never_validated_as_direct() -> None:
    """The other direction: the fix must not start refusing rows it never dialled.

    A tunnel row's `engine_url` is dialed by the agent, on the engine's own machine (#283), so the
    create branch has always accepted any URL there and an import update has to keep doing that — the
    guard's answer follows the row's mode in both directions, not "validate everything now".
    """
    _ensure_tables()
    owner = _add_user(f"imp945-tun-{uuid.uuid4().hex[:8]}")
    name = _add_server(owner, prefix="imp945t", tunnel=True)
    token = _add_minted_token(owner)

    with TestClient(app) as c:
        r = c.post(SCOPED_POST, json={"servers": [{"name": name, "engine_url": METADATA}]},
                   headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200, r.text
        assert r.json()["servers_updated"] == 1, r.json()

    assert _url(name) == METADATA


def test_the_admin_door_refuses_the_same_entry_on_its_own_direct_row() -> None:
    """`POST /config` runs the same applier, so the same rule has to hold there.

    Not covered by the scoped case above: `split_import_changes` is a no-op for a row the actor owns,
    so both doors reach the assignment with `engine_url` allowed. The admin route is also where a
    grandfathered row an operator re-applies from a backup (#286) comes back through.
    """
    _ensure_tables()
    admin_id = _add_user(f"imp945-admin-{uuid.uuid4().hex[:8]}", admin=True)
    name = _add_server(admin_id, prefix="imp945a")
    token = _add_minted_token(admin_id)

    with TestClient(app) as c:
        r = c.post(ADMIN_POST, json={"servers": [{"name": name, "engine_url": METADATA}]},
                   headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200, r.text
        assert r.json()["servers_skipped"] >= 1, r.json()

    assert _url(name) == STORED
