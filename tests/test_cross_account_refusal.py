"""#674 item 2: only an object's owner may reach the route that names that object.

The auth review (#107) checked owner-or-admin enforcement once. Since then the deactivation rules
(#292), the token-minting changes (#347), the sharing rework (#141's narrowing, #206's read mask) and
a dozen new `{id}` routes have landed, and the maintainer asked for the check again. This is that
check, made permanent as a sweep: `cross_account_sweep.py` lists every route that addresses an object
by id and is not admin-only, and each row is driven twice against the **same row** — once by its owner,
once by a signed-in stranger who owns nothing of the sort.

Driving both sides is the point. A stranger's `404` proves nothing if the owner cannot reach the route
either, and it proves nothing if the row the stranger tried to change was never going to change; so
every body in the table is one that *would* mutate the row, and the row is read back afterwards.

What the router answers is deliberate and is asserted as part of the shape, not just as "refused": a
stranger gets the same *"no such object"* answer an owner gets for a row that does not exist (#141's
reasoning — a foreign object must not be distinguishable from a missing one), except on the virtual
profiles, where the surface has always answered *"not yours"* (403). The pages answer with their own
redirect and an error flash, never a page of JSON (#229).
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta

from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai.auth.tokens import generate_client_key, hash_token
from buncha_ai.db import get_session_factory
from buncha_ai.engine_keys import encrypt_credential
from buncha_ai.main import app
from buncha_ai.models import (
    AdminApiToken,
    ClientKey,
    ConnectMode,
    InviteCode,
    KeyPriority,
    NotifyChannel,
    Peer,
    PeerState,
    PendingSignup,
    RequestLog,
    Server,
    ServerEdit,
    ServerModel,
    ServerStatus,
    User,
    UserBlacklist,
    VirtualProfile,
    VirtualStrategy,
    utcnow,
)
from buncha_ai.names import suggested_server_name
from buncha_ai.peering.identity import ensure_instance_identity
from buncha_ai.security import hash_password
from cross_account_sweep import SWEEP

OWNER_PASSWORD = "owner-pass-1"
STRANGER_PASSWORD = "stranger-pass-1"
ENGINE_URL = "http://127.0.0.1:9/v1"

# Path parameter → which fixture value fills it. `{key}` is a setting name, not a key row, so the
# longer `{key_id}` is substituted first.
PARAMS: dict[str, str] = {
    "{server_id}": "server",
    "{key_id}": "key",
    "{token_id}": "token",
    "{profile_id}": "profile",
    "{row_id}": "model",
    "{log_id}": "log",
    # Capacity is keyed by the **bare engine id**, not by a row id, and counts only servers that can
    # back concurrency now — so the sweep drives the model on the fixture's live `direct` row. The
    # tunnel row's agent never connects in a test, and its owner would get the stranger's 404.
    "{model_id:path}": "gamma_name",
    "{user_id}": "stranger",
    "{pending_id}": "pending",
    "{code}": "invite",
    "{key}": "setting_key",
    "{entry_id}": "blacklist_entry",
    "{channel_id}": "channel",
    "{peer_id}": "peer",
}


# --------------------------------------------------------------------------- the fixture
def _ensure_accounts() -> tuple[int, int]:
    """The owner and the stranger. Both are ordinary accounts: neither has a grant of any kind."""
    async def _go() -> tuple[int, int]:
        async with get_session_factory()() as s:
            owner = (await s.exec(select(User).where(User.username == "owner.one"))).first()
            if owner is None:
                owner = User(username="owner.one", password_hash=hash_password(OWNER_PASSWORD))
                s.add(owner)
            stranger = (await s.exec(select(User).where(User.username == "stranger.one"))).first()
            if stranger is None:
                stranger = User(username="stranger.one", password_hash=hash_password(STRANGER_PASSWORD))
                s.add(stranger)
            await s.commit()
            return owner.id, stranger.id  # type: ignore[return-value]

    return asyncio.run(_go())


def _fixture() -> dict[str, object]:
    """One account's whole object set, freshly named so a test's mutations cannot reach the next.

    The server is a **tunnel** row: it is the one whose reads carry a secret (the connect
    instructions print the tunnel token), so it is the row worth proving a stranger cannot read.
    """
    owner_id, stranger_id = _ensure_accounts()
    # A booted router has an instance identity (#1177 stage 1), so the sweep drives that fact too:
    # without it the owner's handshake row answers 503 "not minted yet", which is a statement about our
    # boot state rather than about who may dial. Minting it here keeps that row's answer the one the
    # route gives a real invite — "paste the code their router minted first".
    asyncio.run(ensure_instance_identity())
    tag = uuid.uuid4().hex[:8]

    async def _go() -> dict[str, object]:
        async with get_session_factory()() as s:
            name = f"box{tag}"
            doomed = f"doomed{tag}"
            s.add(Server(owner_id=owner_id, name=name, connect_mode=ConnectMode.tunnel,
                         engine_url=ENGINE_URL, status=ServerStatus.online,
                         tunnel_token_hash=hash_token(f"tunnel-token-{tag}")))
            s.add(Server(owner_id=owner_id, name=doomed, connect_mode=ConnectMode.tunnel,
                         engine_url=ENGINE_URL, status=ServerStatus.online,
                         tunnel_token_hash=hash_token(f"doomed-token-{tag}")))
            await s.commit()
            server = (await s.exec(select(Server).where(Server.name == name))).first()
            doomed_row = (await s.exec(select(Server).where(Server.name == doomed))).first()
            s.add(Server(owner_id=owner_id, name=f"live{tag}", connect_mode=ConnectMode.direct,
                         engine_url=ENGINE_URL, status=ServerStatus.online))
            # The page block runs after the REST block, whose last rows delete. It gets its own
            # server set so an owner's 303 on the page half is not the flash for a row the REST half
            # already removed — and its name is a generated one, because the page's Roll-name button
            # (#220) refuses a name the operator chose, which would read as a refusal here.
            page_name = suggested_server_name()
            s.add(Server(owner_id=owner_id, name=page_name, connect_mode=ConnectMode.tunnel,
                         engine_url=ENGINE_URL, status=ServerStatus.online,
                         tunnel_token_hash=hash_token(f"page-token-{tag}")))
            s.add(Server(owner_id=owner_id, name=f"pagedoom{tag}", connect_mode=ConnectMode.tunnel,
                         engine_url=ENGINE_URL, status=ServerStatus.online,
                         tunnel_token_hash=hash_token(f"pagedoom-token-{tag}")))
            await s.commit()
            live = (await s.exec(select(Server).where(Server.name == f"live{tag}"))).first()
            page = (await s.exec(select(Server).where(Server.name == page_name))).first()
            for model in ("alpha", "beta"):
                s.add(ServerModel(server_id=server.id, model_id=model, status="ready"))
            for model in ("delta", "epsilon"):
                s.add(ServerModel(server_id=page.id, model_id=model, status="ready"))
            s.add(ServerModel(server_id=live.id, model_id="gamma", status="ready"))
            await s.commit()
            models = {x.model_id: x for x in (await s.exec(
                select(ServerModel).where(ServerModel.server_id == server.id))).all()}
            page_models = {x.model_id: x for x in (await s.exec(
                select(ServerModel).where(ServerModel.server_id == page.id))).all()}
            raw = generate_client_key()
            s.add(ClientKey(user_id=owner_id, key_hash=hash_token(raw), name=f"key{tag}",
                            key_prefix=raw[:12], priority=KeyPriority.high))
            s.add(AdminApiToken(user_id=owner_id, token_hash=hash_token(f"bearer-{tag}"),
                                name=f"token{tag}"))
            s.add(ClientKey(user_id=owner_id, key_hash=hash_token(generate_client_key()),
                            name=f"pkey{tag}", key_prefix="sk-lr-pkey", priority=KeyPriority.medium))
            s.add(AdminApiToken(user_id=owner_id, token_hash=hash_token(f"pbearer-{tag}"),
                                name=f"ptoken{tag}"))
            s.add(VirtualProfile(owner_id=owner_id, name=f"pool{tag}", strategy=VirtualStrategy.any,
                                 entries_json='[{"model": "alpha"}]'))
            s.add(VirtualProfile(owner_id=owner_id, name=f"ppool{tag}", strategy=VirtualStrategy.any,
                                 entries_json='[{"model": "delta"}]'))
            s.add(RequestLog(server_id=server.id, model_requested=f"{name}/alpha",
                             model_resolved=f"{name}/alpha", user_id=owner_id, status=200,
                             duration_ms=10, prompt_tokens=3, completion_tokens=4))
            s.add(PendingSignup(email=f"pending{tag}@example.com", username=f"pending{tag}",
                                 password_hash=hash_password("pending-pass-1"),
                                 requested_at=utcnow()))
            s.add(InviteCode(code=f"invite{tag}", created_by=owner_id,
                                 expires_at=utcnow() + timedelta(days=1), created_at=utcnow()))
            # #691's routing blacklist: one entry owned by the fixture account. The sweep's
            # owner deletes it (204), the stranger sees 404 — private state, no different from
            # a missing row.
            s.add(UserBlacklist(user_id=owner_id, server_id=server.id))
            # #683's notification channels: one owned by the fixture account, its target loopback so a
            # test-send is refused by the kernel rather than reaching the internet. Private targets are
            # allowed on purpose (the common Gotify is a LAN container); what the guard refuses is the
            # always-blocked tier, which the channel's own tests cover.
            s.add(NotifyChannel(user_id=owner_id, provider="gotify", label="fixture",
                                target_enc=encrypt_credential("http://127.0.0.1:9"),
                                token_enc=encrypt_credential("fixture-app-token")))
            # #1177 stage 1's peer invite. Its peering code is a shown-once credential, so the stranger
            # must not read the row nor mint a replacement (#822), and the handle is a claim on the
            # shared prefix namespace the stranger cannot take over.
            s.add(Peer(owner_id=owner_id, handle=f"peer{tag}", base_url="https://127.0.0.1:8443",
                       state=PeerState.invited, peering_code_hash=hash_token(f"peer-code-{tag}"),
                       peering_code_expires_at=utcnow() + timedelta(days=1)))
            # #1203's page rows get their own invite: the REST block above ends by tombstoning `peer{tag}`,
            # and a page driven on a row the earlier half deleted would answer the stranger's question for
            # the wrong reason (the same rule `page_server` and `page_key` exist for).
            s.add(Peer(owner_id=owner_id, handle=f"ppeer{tag}", base_url="https://127.0.0.1:8443",
                       state=PeerState.invited, peering_code_hash=hash_token(f"ppeer-code-{tag}"),
                       peering_code_expires_at=utcnow() + timedelta(days=1)))
            await s.commit()
            key = (await s.exec(select(ClientKey).where(ClientKey.name == f"key{tag}"))).first()
            token = (await s.exec(select(AdminApiToken).where(AdminApiToken.name == f"token{tag}"))).first()
            profile = (await s.exec(select(VirtualProfile).where(
                VirtualProfile.name == f"pool{tag}"))).first()
            page_profile = (await s.exec(select(VirtualProfile).where(
                VirtualProfile.name == f"ppool{tag}"))).first()
            page_key = (await s.exec(select(ClientKey).where(ClientKey.name == f"pkey{tag}"))).first()
            page_token = (await s.exec(select(AdminApiToken).where(
                AdminApiToken.name == f"ptoken{tag}"))).first()
            page_doomed = (await s.exec(select(Server).where(
                Server.name == f"pagedoom{tag}"))).first()
            log = (await s.exec(select(RequestLog).where(RequestLog.model_requested == f"{name}/alpha"))).first()
            pending = (await s.exec(select(PendingSignup))).first()
            invite = (await s.exec(select(InviteCode))).first()
            blacklist = (await s.exec(select(UserBlacklist).where(
                UserBlacklist.user_id == owner_id, UserBlacklist.server_id == server.id))).first()
            channel = (await s.exec(select(NotifyChannel).where(
                NotifyChannel.user_id == owner_id))).first()
            peer = (await s.exec(select(Peer).where(Peer.handle == f"peer{tag}"))).first()
            page_peer = (await s.exec(select(Peer).where(Peer.handle == f"ppeer{tag}"))).first()
            return {"server": server.id, "doomed": doomed_row.id, "server_name": name,
                    "engine_url": ENGINE_URL, "model": models["alpha"].id,
                    "copy_src": models["beta"].id, "gamma_name": "gamma",
                    "public_model": f"{name}/alpha", "key": key.id, "token": token.id,
                    "profile": profile.id, "profile_name": f"pool{tag}", "log": log.id,
                    "page_server": page.id, "page_server_name": page_name,
                    "page_doomed": page_doomed.id, "page_model": page_models["delta"].id,
                    "page_copy_src": page_models["epsilon"].id, "page_key": page_key.id,
                    "page_token": page_token.id, "page_profile": page_profile.id,
                    "page_profile_name": f"ppool{tag}",
                    "pending": pending.id, "invite": invite.code, "setting_key": "queue_wait_timeout_s",
                    "stranger": stranger_id, "owner": owner_id, "tag": tag,
                    "blacklist_entry": blacklist.id, "channel": channel.id, "peer": peer.id,
                    "page_peer": page_peer.id}

    return asyncio.run(_go())


# Every object the sweep drives, under the fixture key the sweep uses for it, with the columns a
# refused write must not have moved. `id` itself is compared too: a row that vanished is a change.
WATCHED: dict[str, tuple[str, ...]] = {
    "server": ("name", "display_name", "engine_url", "enabled", "status", "tunnel_token_hash",
               "deleted_at"),
    "doomed": ("deleted_at",),
    "key": ("revoked_at", "priority", "privacy_mode", "waiting_bound"),
    "token": (None,),  # a DELETE would remove the row, which the `None` comparison catches
    "profile": ("name", "strategy", "deleted_at"),
    "model": ("params_json", "cost_in_per_mtok", "cost_out_per_mtok", "capabilities_json",
              "declared_context_length"),
    "page_server": ("name", "display_name", "engine_url", "enabled", "status", "tunnel_token_hash",
                    "deleted_at"),
    "page_doomed": ("deleted_at",),
    # `priority` is watched from #823: the owner's row moves it, and the stranger's refusal must not.
    "page_key": ("revoked_at", "waiting_bound", "priority"),
    "page_token": (None,),
    "page_profile": ("name", "strategy", "deleted_at"),
    "page_model": ("params_json", "cost_in_per_mtok", "cost_out_per_mtok", "capabilities_json",
                   "declared_context_length"),
    # #691's routing blacklist: a stranger's refused delete must leave the row untouched, so its
    # presence and user_id are watched (None comparison catches a vanished row).
    "blacklist_entry": (None,),
    # #683's channel, watched the same way: a stranger's refused delete must leave the row standing.
    "channel": (None,),
    # #1177's peer invite. `peering_code_hash` is watched because minting a code for someone else's
    # peer is the failure #822 refuses: a stranger's rotated code would let their router finish the
    # handshake as this account's peer. `tenant_user_id` joins the watch with #1199's mint: a
    # stranger's refused mint must not have linked a tenant account to this peer's row.
    "peer": ("handle", "display_name", "base_url", "state", "peering_code_hash", "tenant_user_id",
             "deleted_at"),
    # #1203's page rows drive their own invite. `remote_code_enc` joins the watch here because the page
    # is the surface where an operator pastes the other router's code: a stranger's refused paste must
    # leave the stored envelope alone, not overwrite whose secret this row holds.
    "page_peer": ("handle", "display_name", "base_url", "state", "peering_code_hash",
                  "remote_code_enc", "deleted_at"),
}


def _read(ids: dict) -> dict:
    """The fixture's rows as they stand now — what a refused mutation must have left untouched.

    Rows are fetched by the id the sweep was given rather than by name, so the page block's generated
    server name needs no special handling here.
    """
    async def _go() -> dict:
        async with get_session_factory()() as s:
            rows: dict[str, object] = {}
            for key in WATCHED:
                row_id = ids.get(key)
                model = {"server": Server, "doomed": Server, "page_server": Server,
                         "page_doomed": Server, "key": ClientKey, "page_key": ClientKey,
                         "token": AdminApiToken, "page_token": AdminApiToken,
                         "profile": VirtualProfile, "page_profile": VirtualProfile,
                         "model": ServerModel, "page_model": ServerModel,
                         "blacklist_entry": UserBlacklist, "channel": NotifyChannel,
                         "peer": Peer, "page_peer": Peer}[key]
                rows[key] = await s.get(model, row_id) if row_id is not None else None
            rows["edits"] = list((await s.exec(
                select(ServerEdit).where(ServerEdit.server_id == ids["server"]))).all())
            return rows

    return asyncio.run(_go())


def _diff(before: dict, after: dict) -> list[str]:
    """Every watched field that moved between two reads, in one flat list."""
    changed: list[str] = []
    for key, fields in WATCHED.items():
        row_before, row_after = before[key], after[key]
        if (row_before is None) != (row_after is None):
            changed.append(f"{key} {'vanished' if row_after is None else 'reappeared'}")
            continue
        if row_before is None:
            continue
        for field in fields:
            if field is None:
                continue
            if getattr(row_before, field) != getattr(row_after, field):
                changed.append(f"{key}.{field}")
    if len(before["edits"]) != len(after["edits"]):
        changed.append(f"edit trail grew from {len(before['edits'])} to {len(after['edits'])}")
    return changed


def _signed_in(username: str, password: str) -> TestClient:
    """A logged-in client, with the CSRF cookie a mutating form needs."""
    client = TestClient(app)
    client.get("/login")
    response = client.post("/login", data={"username": username, "password": password,
                                           "csrf_token": client.cookies.get("lr_csrf")},
                           follow_redirects=False)
    assert response.status_code == 303, f"{username} could not sign in ({response.status_code})"
    assert "lr_session" in client.cookies, f"{username} got no session cookie"
    client.get("/servers")  # renders the page that issues the CSRF cookie
    return client


def _url(entry: dict, ids: dict) -> str | None:
    path = entry["path"]
    mapping = {**PARAMS, **entry.get("overrides", {})}
    for param, fixture_key in mapping.items():
        if param in path:
            value = ids[fixture_key]
            path = path.replace(param, str(value))
    return path if "{" not in path else None


def _body(entry: dict, ids: dict) -> dict | None:
    body = entry.get("body")
    if body is None:
        return None
    return {k: (v.format(**ids) if isinstance(v, str) else v) for k, v in body.items()}


def _unrevoke_page_key(ids: dict) -> None:
    """Clear `page_key`'s revocation so #823's priority row can measure a real write.

    The sweep drives one `page_key` through several rows in table order, and `POST /keys/{key_id}/revoke`
    comes before `POST /keys/{key_id}/priority` — so by the time the priority row runs, the row is
    revoked and #823's handler refuses it by design ("that key is revoked, so its priority ranks
    nothing"). The stranger's leg is unaffected: it is bounced at the record check, before revocation is
    read. Rather than reorder the table — where the revoke row would then meet a key some other row had
    re-activated — the driver restores the state this row needs, which is also what the watched columns
    assume: a refused write must leave `priority` where it was.
    """
    async def _go() -> None:
        async with get_session_factory()() as s:
            record = await s.get(ClientKey, ids["page_key"])
            if record is not None and record.revoked_at is not None:
                record.revoked_at = None
                s.add(record)
                await s.commit()

    asyncio.run(_go())


def _drive(client: TestClient, entry: dict, ids: dict) -> tuple[int, str, bool, str]:
    """(status, redirect target, error-flashed, text to search) for one sweep row.

    The pages answer a refusal with a 303 whose body is empty — the flash is written for the *next*
    render (#229), so the answer to "did this refusal say so" is on the page it bounced to. Following
    it is the only way to observe the flash, and the text returned is the page's.
    """
    url = _url(entry, ids)
    assert url is not None, f"{entry['path']} has a placeholder this fixture does not fill"
    if entry.get("needs_live_key"):
        _unrevoke_page_key(ids)
    if entry["kind"] == "rest":
        body = _body(entry, ids)
        response = (client.request(entry["method"], url, json=body) if body is not None
                    else client.request(entry["method"], url))
        return response.status_code, "", False, response.text
    payload = dict(_body(entry, ids) or {})
    payload["csrf_token"] = client.cookies.get("lr_csrf") or ""
    if entry["method"] == "GET":
        response = client.get(url, follow_redirects=False)
    else:
        response = client.post(url, data=payload, follow_redirects=False)
    location = response.headers.get("location", "")
    text = response.text
    if response.status_code == 303 and location:
        landed = client.get(location)
        # The refusal sentence itself lives in the flash; a GET's own body is what was read instead.
        text = landed.text if entry["method"] == "POST" else (response.text or landed.text)
    return (response.status_code, location, "flash-error" in text, text)


def _refuse(who: str, entry: dict, status: int, location: str, flashed: bool, text: str) -> None:
    """One row's refusal, including the reason it must carry."""
    expected, kind = entry["stranger"]
    label = f"{entry['method']} {entry['path']} as {who}"
    assert status == expected, f"{label} gave {status}, expected {expected}"
    if kind == "not_found":
        assert "not found" in text.lower(), (
            f"{label} refused without the router's own 'no such object' sentence")
    elif kind == "not_mine":
        assert "not your" in text.lower(), f"{label} refused without naming ownership"
    elif kind == "no_offers":
        assert "no live server offers" in text.lower(), (
            f"{label} refused without #83's 'nobody offers this to you' sentence")
    elif kind == "redirect":
        assert location, f"{label} answered {status} with no redirect to its own page"
        assert flashed, f"{label} bounced to its page without an error flash (#229's rule)"


# --------------------------------------------------------------------------- the sweep
def test_a_stranger_is_refused_every_route_that_names_another_account_s_object():
    ids = _fixture()
    client = _signed_in("stranger.one", STRANGER_PASSWORD)
    before = _read(ids)
    for entry in SWEEP:
        status, location, flashed, text = _drive(client, entry, ids)
        _refuse("stranger", entry, status, location, flashed, text)
    changed = _diff(before, _read(ids))
    assert not changed, f"a stranger changed something: {', '.join(changed)}"


def test_the_same_routes_work_for_the_object_s_owner():
    """Non-vacuity: the routes the stranger was refused are live for the account that owns the row."""
    ids = _fixture()
    client = _signed_in("owner.one", OWNER_PASSWORD)
    for entry in SWEEP:
        # The sweep's `{user_id}` rows are the admin-only pages, which an owner is refused by role;
        # everything else on this table is the owner's own object, so the owner must not get the
        # stranger's answer.
        status, _location, flashed, text = _drive(client, entry, ids)
        expected = entry["owner"]
        expected = expected if isinstance(expected, tuple) else (expected,)
        assert status in expected, (
            f"{entry['method']} {entry['path']} as owner gave {status}, expected one of {expected}")
        if entry.get("owner_role_refusal"):
            # The owner is an ordinary account here, so this row refuses it by role. That is the
            # correct answer and the one the census cannot see: it is a line of handler code.
            assert flashed, f"{entry['method']} {entry['path']} refused its owner without saying so"
            assert "admin access" in text.lower(), (
                f"{entry['method']} {entry['path']} refused its owner with something other than the "
                f"role sentence: {text[:120]}")
        elif entry["kind"] == "page" and status == 303 and not entry.get("owner_flash_ok"):
            assert not flashed, (
                f"{entry['method']} {entry['path']} flashed an error at its own owner; if this row "
                f"needs a live engine to succeed, mark it owner_flash_ok in the table")


def test_a_stranger_cannot_read_the_tunnel_instructions_or_re_mint_the_token():
    """The two reads that carry a credential: the connect instructions print the tunnel token."""
    ids = _fixture()
    client = _signed_in("stranger.one", STRANGER_PASSWORD)
    token_hash = _read(ids)["server"].tunnel_token_hash
    for path in (f"/admin/api/v1/servers/{ids['server']}/connect-instructions",
                 f"/admin/api/v1/servers/{ids['server']}/regenerate-token"):
        response = (client.get(path) if path.endswith("connect-instructions")
                    else client.post(path))
        assert response.status_code == 404, f"{path} gave {response.status_code}"
        assert "docker" not in response.text.lower(), f"{path} leaked a run command"
        assert "tunnel_token" not in response.text, f"{path} leaked a token field"
        assert str(ids["tag"]) not in response.text
    assert _read(ids)["server"].tunnel_token_hash == token_hash, "a stranger re-minted the token"


def test_a_stranger_cannot_take_another_account_s_machine_out_of_rotation():
    ids = _fixture()
    client = _signed_in("stranger.one", STRANGER_PASSWORD)
    for path in (f"/admin/api/v1/servers/{ids['server']}/disable",
                 f"/admin/api/v1/servers/{ids['server']}/revoke",
                 f"/servers/{ids['server']}/enabled"):
        payload = {"enabled": "off", "csrf_token": client.cookies.get("lr_csrf") or ""}
        response = (client.post(path, follow_redirects=False) if path.startswith("/admin")
                    else client.post(path, data=payload, follow_redirects=False))
        assert response.status_code == 404 if path.startswith("/admin") else 303, path
        assert response.json().get("detail", "").lower().startswith("server not found") \
            if path.startswith("/admin") else True
    server = _read(ids)["server"]
    assert server.enabled is True, "a stranger disabled someone else's machine"
    assert not _read(ids)["edits"], "a stranger's refused attempt wrote to the owner's edit trail"


def test_a_stranger_cannot_revoke_another_account_s_key_or_admin_token():
    ids = _fixture()
    client = _signed_in("stranger.one", STRANGER_PASSWORD)
    for method, path in (("DELETE", f"/admin/api/v1/keys/{ids['key']}"),
                         ("DELETE", f"/admin/api/v1/tokens/{ids['token']}"),
                         ("POST", f"/keys/{ids['key']}/revoke"),
                         ("POST", f"/tokens/{ids['token']}/revoke")):
        payload = {"csrf_token": client.cookies.get("lr_csrf") or ""}
        if path.startswith("/admin"):
            response = client.request(method, path)
        else:
            response = client.post(path, data=payload, follow_redirects=False)
        assert response.status_code in (404, 303), f"{method} {path} gave {response.status_code}"
    rows = _read(ids)
    assert rows["key"].revoked_at is None, "a stranger revoked someone else's inference key"
    assert rows["token"] is not None, "a stranger revoked someone else's admin token"


def test_a_stranger_s_bearer_attempt_does_not_borrow_the_owner_s_token():
    """The other direction of the same object: a stranger holding no token cannot use an id to act.

    The owner's bearer credential is a row the sweep deletes by id; this asserts that id alone buys
    nothing — no session, no bearer, no cookie — because the token value is never in the path.
    """
    ids = _fixture()
    client = _signed_in("stranger.one", STRANGER_PASSWORD)
    response = client.get("/admin/api/v1/me")
    assert response.status_code == 200
    assert response.json()["id"] == ids["stranger"], "a stranger was answered as somebody else"
    revoked = client.delete(f"/admin/api/v1/tokens/{ids['token']}")
    assert revoked.status_code == 404, revoked.status_code
    assert _read(ids)["token"] is not None


def test_a_stranger_cannot_read_another_account_s_request_row():
    """The request detail page: a row is a record of somebody's traffic, not a public artefact."""
    ids = _fixture()
    client = _signed_in("stranger.one", STRANGER_PASSWORD)
    response = client.get(f"/requests/{ids['log']}", follow_redirects=False)
    assert response.status_code == 303, response.status_code
    assert response.headers["location"] == "/requests"
    assert "flash-error" in _read_page(client, "/requests")
    owner = _signed_in("owner.one", OWNER_PASSWORD)
    mine = owner.get(f"/requests/{ids['log']}")
    assert mine.status_code == 200
    assert ids["server_name"] in mine.text, "the owner cannot read their own row either"


def _read_page(client: TestClient, path: str) -> str:
    """The page after a redirect, where the flash actually lands."""
    return client.get(path).text


def test_a_stranger_cannot_see_another_account_s_model_list_or_edit_trail():
    ids = _fixture()
    client = _signed_in("stranger.one", STRANGER_PASSWORD)
    for path in (f"/admin/api/v1/servers/{ids['server']}/models",
                 f"/admin/api/v1/servers/{ids['server']}/edits",
                 f"/servers/{ids['server']}/edits"):
        response = client.get(path, follow_redirects=False)
        assert response.status_code in (404, 303), f"{path} gave {response.status_code}"
        assert "alpha" not in response.text, f"{path} named the owner's model"


def test_a_stranger_cannot_price_or_re_parametrise_a_foreign_model_row():
    ids = _fixture()
    client = _signed_in("stranger.one", STRANGER_PASSWORD)
    before = _read(ids)["model"]
    for method, path, body in (
        ("PATCH", f"/admin/api/v1/models/{ids['model']}", {"cost_in_per_mtok": 9.0}),
        ("DELETE", f"/admin/api/v1/models/{ids['model']}/cost", None),
        ("PATCH", f"/admin/api/v1/model-params/{ids['model']}", {"params": {"temperature": 0.9}}),
        ("POST", f"/admin/api/v1/model-params/{ids['model']}/apply-to-server", {}),
        ("POST", f"/admin/api/v1/model-params/{ids['model']}/copy", {"copy_from": ids["copy_src"]}),
    ):
        response = client.request(method, path, json=body) if body is not None else client.request(method, path)
        assert response.status_code == 404, f"{method} {path} gave {response.status_code}"
    after = _read(ids)["model"]
    assert after.params_json == before.params_json
    assert after.cost_in_per_mtok == before.cost_in_per_mtok
    assert after.capabilities_json == before.capabilities_json


def test_a_stranger_cannot_read_capacity_for_a_model_on_a_machine_they_do_not_own():
    """#83's scoping, restated: capacity counts only the caller's own live servers.

    The model here sits on a `direct` row, because capacity counts only servers that can back
    concurrency right now — and a tunnel row whose agent has not connected is not one of them, so the
    sweep's tunnel server would answer 404 for its owner too and prove nothing.
    """
    ids = _fixture()
    owner = _signed_in("owner.one", OWNER_PASSWORD)
    theirs = owner.get("/admin/api/v1/model-capacity/gamma")
    assert theirs.status_code == 200, theirs.text
    assert theirs.json()["servers"], "the owner's own live server contributes no capacity row"
    stranger = _signed_in("stranger.one", STRANGER_PASSWORD)
    refused = stranger.get("/admin/api/v1/model-capacity/gamma")
    assert refused.status_code == 404, refused.status_code
    assert "No live server offers" in refused.text, (
        "the refusal says something other than 'nobody offers this to you'")
    # The refusal must not name the machine that does offer it, nor the account that owns it.
    assert ids["server_name"] not in refused.text and ids["page_server_name"] not in refused.text
    assert "owner.one" not in refused.text
