"""#1177 stage 1: inviting a peer on the admin surface — handles, codes, and who may change what.

Three rules the routes hold, each tested against the case it exists for rather than against itself:

* **A handle is a claim on the shared prefix namespace** (#207): a peer named ``ed`` would sit in front
  of account ``ed``'s profile ids, because eligibility resolves a prefix as a server first, so a live
  server name, a live username and another live peer each refuse the invite. The check runs **both
  ways** (#1177): a server registration, a rename, an invented name and a new account each refuse a
  spelling a live peer already holds.
* **HTTPS only** (#1177, with #1178's NAT traversal not attempted), and the address is judged by the
  same SSRF guard a direct engine URL faces (#284) rather than by a friendlier rule.
* **An owner re-points, an administrator pauses** (#141, #822): minting a peering code or moving a base
  URL decides where this router's traffic and trust go.
"""
from __future__ import annotations

import asyncio
import json
import os
from base64 import b64encode
from datetime import timedelta

from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai.auth.tokens import hash_token
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import (
    ConnectMode,
    InstanceIdentity,
    Peer,
    PeerState,
    Server,
    ServerStatus,
    User,
    utcnow,
)
from buncha_ai.peering.identity import key_fingerprint
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
PEER_URL = "https://127.0.0.1:8443"
OTHER_USER = "peerowner"
OTHER_PASS = "peerowner-pass-1"


def _signed_in(username: str, password: str) -> TestClient:
    client = TestClient(app)
    client.get("/login")
    csrf = client.cookies.get("lr_csrf")
    response = client.post("/login", data={"username": username, "password": password,
                                           "csrf_token": csrf}, follow_redirects=False)
    assert response.status_code == 303, f"{username} could not sign in ({response.status_code})"
    return client


def _admin() -> TestClient:
    return _signed_in(ADMIN_USER, ADMIN_PASS)


def _account(username: str, password: str) -> int:
    """A second, ordinary account, created directly so the test is about the peer routes."""
    async def _go() -> int:
        async with get_session_factory()() as session:
            existing = (await session.exec(select(User).where(User.username == username))).first()
            if existing is not None:
                return existing.id
            row = User(username=username, password_hash=hash_password(password), is_admin=False)
            session.add(row)
            await session.commit()
            return row.id

    return asyncio.run(_go())


def _server(name: str, owner_id: int) -> int:
    async def _go() -> int:
        async with get_session_factory()() as session:
            row = Server(owner_id=owner_id, name=name, connect_mode=ConnectMode.direct,
                         engine_url="http://127.0.0.1:9/v1", status=ServerStatus.online)
            session.add(row)
            await session.commit()
            return row.id

    return asyncio.run(_go())


def _peer(handle: str) -> int:
    """An invited peer, created directly: these tests are about the name, not the handshake."""
    owner_id = _account(ADMIN_USER, ADMIN_PASS)

    async def _go() -> int:
        async with get_session_factory()() as session:
            row = Peer(owner_id=owner_id, handle=handle, base_url=PEER_URL,
                       state=PeerState.invited)
            session.add(row)
            await session.commit()
            return row.id

    return asyncio.run(_go())


def _server_names() -> list[str]:
    async def _go() -> list[str]:
        async with get_session_factory()() as session:
            return [row.name for row in (await session.exec(select(Server))).all()]

    return asyncio.run(_go())


def _rows() -> list[Peer]:
    async def _go() -> list[Peer]:
        async with get_session_factory()() as session:
            return list((await session.exec(select(Peer))).all())

    return asyncio.run(_go())


def _clear() -> None:
    async def _go() -> None:
        async with get_session_factory()() as session:
            # Servers before peers: a verified peer's catalog row points at the peer (#1177 part 3),
            # so the relationship cannot be dropped while something still references it.
            await session.exec(Server.__table__.delete())
            await session.exec(Peer.__table__.delete())
            await session.commit()

    asyncio.run(_go())


def _verify(peer_id: int) -> None:
    """Put a proof on the row the way the handshake would, so a test can ask about the state rule.

    The exchange itself is `tests/test_peering_handshake.py`. What the PATCH rules need is a peer with
    `remote_instance_id` and `verified_at` set — i.e. one whose key has been checked — without each
    test having to run a stub router to get one.
    """
    async def _go() -> None:
        async with get_session_factory()() as session:
            row = await session.get(Peer, peer_id)
            assert row is not None
            row.remote_instance_id = "peer-instance-1"
            row.remote_public_key = b64encode(b"\x00" * 32).decode("ascii")
            row.verified_at = utcnow()
            session.add(row)
            await session.commit()

    asyncio.run(_go())


# --------------------------------------------------------------------------- the invite
def test_an_invite_reserves_a_handle_and_shows_the_code_once():
    _clear()
    with _admin() as client:
        response = client.post("/admin/api/v1/peers", json={"handle": "Rival-Box", "base_url": PEER_URL})
        assert response.status_code == 201, response.text
        created = response.json()
        assert created["handle"] == "Rival-Box" and created["state"] == "invited"
        assert created["peering_code"].startswith("peer-")
        assert created["peering_code_present"] is True
        assert created["remote_instance_id"] is None, "nothing is verified until the handshake lands"

        listed = client.get("/admin/api/v1/peers").json()
        assert [row["handle"] for row in listed] == ["Rival-Box"]
        assert "peering_code" not in listed[0], "the list must not repeat a shown-once credential"
        single = client.get(f"/admin/api/v1/peers/{created['id']}").json()
        assert "peering_code" not in single

    rows = _rows()
    assert len(rows) == 1
    row = rows[0]
    assert row.peering_code_hash == hash_token(created["peering_code"])
    assert created["peering_code"] not in repr(row), "the code is stored only as its hash"
    assert row.base_url == PEER_URL
    assert row.peering_code_expires_at > utcnow() + timedelta(days=6)


def test_a_trailing_slash_is_not_part_of_the_address():
    _clear()
    with _admin() as client:
        created = client.post("/admin/api/v1/peers",
                              json={"handle": "slashed", "base_url": f"{PEER_URL}/"}).json()
        assert created["base_url"] == PEER_URL
    _clear()


# --------------------------------------------------------------------------- the namespace guard
def test_a_handle_that_would_shadow_a_server_or_an_account_is_refused():
    """#207: `<server>/<model>` and `<username>/<profile>` share one prefix, resolved server-first."""
    _clear()
    admin_id = _account(ADMIN_USER, ADMIN_PASS)
    _server("Box-A", admin_id)
    _account("edwards", "edwards-pass-1")
    with _admin() as client:
        shadow_server = client.post("/admin/api/v1/peers",
                                    json={"handle": "Box-A", "base_url": PEER_URL})
        assert shadow_server.status_code == 409
        assert "server" in shadow_server.json()["detail"].lower()

        shadow_account = client.post("/admin/api/v1/peers",
                                     json={"handle": "Edwards", "base_url": PEER_URL})
        assert shadow_account.status_code == 409, "the fold is #677's, so a case variant is refused too"
        assert "username" in shadow_account.json()["detail"].lower()

        duplicate_peer = client.post("/admin/api/v1/peers",
                                     json={"handle": "Rival", "base_url": PEER_URL})
        assert duplicate_peer.status_code == 201
        folded = client.post("/admin/api/v1/peers", json={"handle": "rival", "base_url": PEER_URL})
        assert folded.status_code == 409, "two live peers cannot hold one namespace root"


def test_a_handle_has_to_be_a_slug():
    _clear()
    with _admin() as client:
        response = client.post("/admin/api/v1/peers",
                               json={"handle": "bad/handle", "base_url": PEER_URL})
        assert response.status_code == 400
        assert "namespace prefix" in response.json()["detail"]


def test_a_live_peers_handle_blocks_a_server_and_an_account():
    """The guard runs the other way too (#1177): an invite reserves its handle at once.

    Before this, `name_checks` asked only the server and user tables, so a new machine or a new account
    could take a spelling a peer had already claimed — including in the window between inviting a peer
    and verifying it, when no server row holds the handle yet. `proxy.eligibility` resolves a prefix as a
    server first, so that collision was settled on the wire rather than at the door that created it.
    """
    _clear()
    _peer("reserved-name")
    admin_id = _account(ADMIN_USER, ADMIN_PASS)
    with _admin() as client:
        created = client.post("/admin/api/v1/servers",
                              json={"name": "reserved-name", "engine_url": "http://127.0.0.1:9/v1"})
        assert created.status_code == 409, created.text
        assert "peer" in created.json()["detail"].lower()

        folded = client.post("/admin/api/v1/servers",
                             json={"name": "RESERVED-NAME", "engine_url": "http://127.0.0.1:9/v1"})
        assert folded.status_code == 409, "the fold is #677's, so a case variant is refused too"

        machine = _server("ordinary-machine", admin_id)
        renamed = client.patch(f"/admin/api/v1/servers/{machine}", json={"name": "Reserved-Name"})
        assert renamed.status_code == 409, renamed.text

    assert not [name for name in _server_names() if name.lower() == "reserved-name"], (
        "a refused registration must not have written a row under any spelling of the handle")


def test_an_account_cannot_take_a_live_peers_handle():
    """A peer's handle is the third holder beside a server name and a username (#207, #1177 §4)."""
    _clear()
    _peer("account-shadow")
    with _admin() as client:
        response = client.post("/admin/api/v1/users",
                               json={"username": "account-shadow", "password": "shadow-pass-1"})
        assert response.status_code == 409, response.text
        assert "peer" in response.json()["detail"].lower()

        folded = client.post("/admin/api/v1/users",
                             json={"username": "ACCOUNT-SHADOW", "password": "shadow-pass-1"})
        assert folded.status_code == 409, "the fold is #677's, so a case variant is refused too"


def test_a_generated_server_name_walks_past_a_peers_handle():
    """`free_server_name` is the surface that invents names, so it must not hand out a peer's."""
    _clear()
    _peer("boxy-name")

    async def _go() -> str:
        from buncha_ai.admin.name_checks import free_server_name

        async with get_session_factory()() as session:
            return await free_server_name(session, base="boxy-name")

    name = asyncio.run(_go())
    assert name != "boxy-name"
    assert name.startswith("boxy-name-"), f"expected a countered name, got {name!r}"


# --------------------------------------------------------------------------- the address guard
def test_a_peer_address_has_to_be_https_and_pass_the_engine_guard():
    """HTTPS because #1177 peers directly; the guard because a peer URL is an outbound address (#284)."""
    _clear()
    with _admin() as client:
        plain = client.post("/admin/api/v1/peers",
                            json={"handle": "plain", "base_url": "http://127.0.0.1:8443"})
        assert plain.status_code == 400
        assert "https://" in plain.json()["detail"]

        metadata = client.post("/admin/api/v1/peers",
                               json={"handle": "meta", "base_url": "https://169.254.169.254"})
        assert metadata.status_code == 400, "the always-blocked tier is blocked for a peer too"

        credentials = client.post("/admin/api/v1/peers",
                                  json={"handle": "creds", "base_url": "https://u:p@127.0.0.1:8443"})
        assert credentials.status_code == 400, "#275: a URL does not carry a stored password"
    assert _rows() == []


# --------------------------------------------------------------------------- the code's lifetime
def test_rotating_the_code_invalidates_the_one_it_replaces():
    _clear()
    with _admin() as client:
        created = client.post("/admin/api/v1/peers",
                              json={"handle": "rotate", "base_url": PEER_URL}).json()
        old_code = created["peering_code"]
        rotated = client.post(f"/admin/api/v1/peers/{created['id']}/rotate-code", json={})
        assert rotated.status_code == 200
        new_code = rotated.json()["peering_code"]
        assert new_code != old_code
    row = _rows()[0]
    assert row.peering_code_hash == hash_token(new_code), "the superseded code cannot complete anything"


# --------------------------------------------------------------------------- who may change what
def test_pausing_is_narrowing_and_resuming_is_the_owner_s_alone():
    _clear()
    _account(OTHER_USER, OTHER_PASS)
    with _signed_in(OTHER_USER, OTHER_PASS) as owner:
        created = owner.post("/admin/api/v1/peers",
                             json={"handle": "mine", "base_url": PEER_URL}).json()
        assert created["state"] == "invited"

        paused = owner.patch(f"/admin/api/v1/peers/{created['id']}", json={"state": "paused"})
        assert paused.status_code == 200 and paused.json()["state"] == "paused"

    # A proof on the row, so this test is about who may resume rather than whether the peer was proved.
    _verify(created["id"])

    with _admin() as admin_client:
        # An administrator can see it and pause it (#141's narrowing), but cannot widen it back.
        assert admin_client.get(f"/admin/api/v1/peers/{created['id']}").status_code == 200
        repaused = admin_client.patch(f"/admin/api/v1/peers/{created['id']}", json={"state": "paused"})
        assert repaused.status_code == 200
        resumed = admin_client.patch(f"/admin/api/v1/peers/{created['id']}", json={"state": "active"})
        assert resumed.status_code == 403, "resuming someone else's federation widens it"
        repointed = admin_client.patch(f"/admin/api/v1/peers/{created['id']}",
                                       json={"base_url": "https://127.0.0.1:9443"})
        assert repointed.status_code == 403, "re-pointing decides where someone's traffic goes"

    with _signed_in(OTHER_USER, OTHER_PASS) as owner:
        assert owner.patch(f"/admin/api/v1/peers/{created['id']}",
                           json={"state": "invited"}).status_code == 400, (
            "the handshake owns those states, not an edit")
        back = owner.patch(f"/admin/api/v1/peers/{created['id']}", json={"state": "active"})
        assert back.status_code == 200 and back.json()["state"] == "active"


def test_a_peer_that_has_not_proved_itself_cannot_be_edited_into_active():
    """§3's invariant: `active` means the handshake verified a key, so a PATCH cannot invent that.

    This is the hole the review found — resuming an invite that never handshook put the row in the
    state part 3's catalog will trust with no identity behind it. The pause stays the operator's own
    undo; coming back out of it needs the proof, and the refusal leaves the row where it was.
    """
    _clear()
    with _admin() as client:
        created = client.post("/admin/api/v1/peers",
                              json={"handle": "unproved", "base_url": PEER_URL}).json()
        assert created["state"] == "invited"
        assert client.patch(f"/admin/api/v1/peers/{created['id']}",
                            json={"state": "paused"}).status_code == 200

        refused = client.patch(f"/admin/api/v1/peers/{created['id']}", json={"state": "active"})
        assert refused.status_code == 400, refused.text
        assert "handshake" in refused.json()["detail"]

    row = _rows()[0]
    assert row.state is PeerState.paused, "the refusal moved the row anyway"
    assert row.remote_instance_id is None and row.verified_at is None

    # And the resume the state means, once the proof exists.
    _verify(row.id)
    with _admin() as client:
        resumed = client.patch(f"/admin/api/v1/peers/{row.id}", json={"state": "active"})
        assert resumed.status_code == 200 and resumed.json()["state"] == "active"


def test_a_paused_invite_is_undone_by_returning_it_to_invited():
    """#1204: pausing an invite whose other side is down has to be reversible without deleting it.

    Measured before the fix, on an `invited` peer: `paused` was accepted, then both exits were refused —
    the handshake answered `409` because the row is paused, and the resume answered `400 NOT_VERIFIED`
    because `active` is the handshake's state (§3) and the pause blocks the handshake. `invited` is the
    state the pause took the row from, so returning it widens nothing that had been proved: it re-opens
    the handshake rather than completing one.
    """
    _clear()
    with _admin() as client:
        created = client.post("/admin/api/v1/peers",
                              json={"handle": "held", "base_url": PEER_URL}).json()
        peer_id = created["id"]
        assert client.patch(f"/admin/api/v1/peers/{peer_id}",
                            json={"state": "paused"}).status_code == 200
        assert client.patch(f"/admin/api/v1/peers/{peer_id}",
                            json={"state": "active"}).status_code == 400, (
            "§3 still holds: an unverified row cannot be edited into `active`")
        assert client.post(f"/admin/api/v1/peers/{peer_id}/handshake").status_code == 409, (
            "the pause is what the handshake refuses")

        back = client.patch(f"/admin/api/v1/peers/{peer_id}", json={"state": "invited"})
        assert back.status_code == 200, back.text
        assert back.json()["state"] == "invited"

    row = _rows()[0]
    assert row.state is PeerState.invited
    assert row.peering_code_hash is not None, "the undo destroyed the invite it exists to save"

    with _admin() as client:
        dial = client.post(f"/admin/api/v1/peers/{peer_id}/handshake")
        assert dial.status_code != 409, (
            f"the pause was undone but the handshake is still refused as paused: {dial.text}")


def test_a_verified_peer_cannot_be_dropped_back_to_invited():
    """§4.1: a proved peer has a catalog row routing under its key, and `invited` would orphan it.

    The undo exists for the state a pause created before any proof did. On a verified row the two
    states an operator moves between are `paused` and `active`, and the refusal leaves the row paused
    rather than routing under an identity the operator has just un-trusted.
    """
    _clear()
    with _admin() as client:
        created = client.post("/admin/api/v1/peers",
                              json={"handle": "proved", "base_url": PEER_URL}).json()
        _verify(created["id"])
        assert client.patch(f"/admin/api/v1/peers/{created['id']}",
                            json={"state": "paused"}).status_code == 200

        refused = client.patch(f"/admin/api/v1/peers/{created['id']}", json={"state": "invited"})
        assert refused.status_code == 400, refused.text
        assert "verified" in refused.json()["detail"]

    assert _rows()[0].state is PeerState.paused, "the refusal moved the row anyway"

    with _admin() as client:
        assert client.patch(f"/admin/api/v1/peers/{created['id']}",
                            json={"state": "active"}).status_code == 200


def test_undoing_a_pause_on_someone_elses_peer_is_refused():
    """#141's direction again: an administrator may narrow a foreign peer, never widen it back."""
    _clear()
    _account(OTHER_USER, OTHER_PASS)
    with _signed_in(OTHER_USER, OTHER_PASS) as owner:
        created = owner.post("/admin/api/v1/peers",
                             json={"handle": "theirs", "base_url": PEER_URL}).json()

    with _admin() as admin_client:
        assert admin_client.patch(f"/admin/api/v1/peers/{created['id']}",
                                  json={"state": "paused"}).status_code == 200
        widened = admin_client.patch(f"/admin/api/v1/peers/{created['id']}",
                                     json={"state": "invited"})
        assert widened.status_code == 403, widened.text
        assert "owner" in widened.json()["detail"]

    assert _rows()[0].state is PeerState.paused, "the refusal moved the row anyway"


def test_an_echoed_field_is_not_an_edit():
    """#243: a PATCH that carries the unchanged value leaves the row alone and says nothing."""
    _clear()
    with _admin() as client:
        created = client.post("/admin/api/v1/peers",
                              json={"handle": "echo", "base_url": PEER_URL,
                                    "display_name": "Their Box"}).json()
        same = client.patch(f"/admin/api/v1/peers/{created['id']}",
                            json={"display_name": "Their Box", "base_url": PEER_URL,
                                  "state": "invited"}).json()
        assert same["display_name"] == "Their Box" and same["state"] == "invited"


# --------------------------------------------------------------------------- the tombstone
def test_deleting_releases_the_handle_and_destroys_the_code():
    _clear()
    with _admin() as client:
        created = client.post("/admin/api/v1/peers",
                              json={"handle": "gone", "base_url": PEER_URL}).json()
        assert client.delete(f"/admin/api/v1/peers/{created['id']}").status_code == 204
        assert client.get(f"/admin/api/v1/peers/{created['id']}").status_code == 404
        # A tombstone is hidden, not idempotent (#1202's review): the second DELETE answers `404` like
        # a read of it, so a caller cannot mistake "already gone" for "I removed it just now".
        assert client.delete(f"/admin/api/v1/peers/{created['id']}").status_code == 404
        assert client.patch(f"/admin/api/v1/peers/{created['id']}",
                            json={"display_name": "ghost"}).status_code == 404
        again = client.post("/admin/api/v1/peers", json={"handle": "gone", "base_url": PEER_URL})
        assert again.status_code == 201, "a tombstoned handle is reusable, as a deleted server's is"

    rows = _rows()
    tombstoned = next(row for row in rows if row.id == created["id"])
    assert tombstoned.deleted_at is not None
    assert tombstoned.peering_code_hash is None, "a dead relationship must not still be dialable"


def test_a_trailing_slash_on_the_stored_address_is_an_echo_not_a_repoint():
    """#243's echoed-field rule, applied to the spelling an operator pastes (#1202's review).

    The stored address has no trailing slash — `create_peer` strips one — so a raw comparison made
    `https://box/` look like a *different* address. An administrator renaming a foreign peer while
    echoing its URL back was therefore refused `403` for a write that changed nothing, and the echo
    also stamped `updated_at` and re-ran the address guard. The two questions are different: an echo
    writes nothing, a re-point is the owner's alone.
    """
    _clear()
    _account(OTHER_USER, OTHER_PASS)
    with _signed_in(OTHER_USER, OTHER_PASS) as owner:
        created = owner.post("/admin/api/v1/peers",
                             json={"handle": "slash", "base_url": PEER_URL,
                                   "display_name": "Their Box"}).json()
        assert created["base_url"] == PEER_URL

    with _admin() as admin_client:
        renamed = admin_client.patch(f"/admin/api/v1/peers/{created['id']}",
                                     json={"display_name": "Renamed",
                                           "base_url": f"{PEER_URL}/"})
        assert renamed.status_code == 200, (
            f"an admin's rename was refused for echoing the address with a slash: {renamed.text}")
        assert renamed.json()["base_url"] == PEER_URL
        assert renamed.json()["display_name"] == "Renamed"

        # A different address is still a re-point even with the slash, and still the owner's alone.
        assert admin_client.patch(f"/admin/api/v1/peers/{created['id']}",
                                  json={"base_url": "https://127.0.0.1:9443/"}).status_code == 403

    with _signed_in(OTHER_USER, OTHER_PASS) as owner:
        moved = owner.patch(f"/admin/api/v1/peers/{created['id']}",
                            json={"base_url": "https://127.0.0.1:9443/"})
        assert moved.status_code == 200
        assert moved.json()["base_url"] == "https://127.0.0.1:9443"


def test_a_paused_peer_still_accepts_their_code():
    """The pause stops the dial, not the paste (#1202's review of the MCP descriptions).

    An operator holding an invite whose other side is down can still put their code in while the
    relationship is paused — that is exactly the window in which the paste happens. The refusal they
    meet is the handshake's `409` (§3), which names the undo. Refusing the paste too would strand the
    code outside the only state that can use it.
    """
    _clear()
    with _admin() as client:
        created = client.post("/admin/api/v1/peers",
                              json={"handle": "held", "base_url": PEER_URL}).json()
        assert client.patch(f"/admin/api/v1/peers/{created['id']}",
                            json={"state": "paused"}).status_code == 200

        stored = client.post(f"/admin/api/v1/peers/{created['id']}/remote-code",
                             json={"code": "pc_live_deadbeefdeadbeefdeadbeef"})
        assert stored.status_code == 200, stored.text
        assert stored.json()["remote_code_present"] is True
        assert stored.json()["state"] == "paused", "storing their code resumed the relationship"
        assert "pc_live_deadbeef" not in stored.text, "the pasted code is never echoed"

        dial = client.post(f"/admin/api/v1/peers/{created['id']}/handshake")
        assert dial.status_code == 409, "the pause is the handshake's refusal, not the paste's"


def test_an_anonymous_caller_gets_no_peer_list():
    _clear()
    with TestClient(app) as client:
        assert client.get("/admin/api/v1/peers").status_code == 401


# ------------------------------------------------------------------ this router's own identity (#1193)

def _identity_route(client: TestClient) -> dict:
    response = client.get("/admin/api/v1/peering/identity")
    assert response.status_code == 200, response.text
    return response.json()


def _stored_private_half() -> str:
    async def _go() -> str:
        async with get_session_factory()() as session:
            row = await session.get(InstanceIdentity, 1)
            assert row is not None
            return row.private_key_enc

    return asyncio.run(_go())


def test_the_operator_reads_the_identity_the_peer_sees():
    """§8's two-screen comparison is now possible: both screens answer the same three values.

    Before this route an operator had the peer's fingerprint and nothing of their own to set beside
    it, so the document's trust-on-first-use step had no first half. Asserting equality against the
    challenge reply is the ticket: it says the read describes the key that actually signed, rather
    than a shape that merely looks like an identity.
    """
    _clear()
    with _admin() as client:
        code = client.post("/admin/api/v1/peers",
                           json={"handle": "box-b", "base_url": PEER_URL}).json()["peering_code"]
        theirs = client.post("/peering/v1/challenge", json={"code": code}).json()
        ours = _identity_route(client)

    assert ours["instance_id"] == theirs["instance_id"]
    assert ours["public_key"] == theirs["public_key"]
    assert ours["fingerprint"] == theirs["fingerprint"]
    assert ours["fingerprint"] == key_fingerprint(ours["public_key"]), (
        "the fingerprint is derived from the key on every read, so it cannot disagree with it (§2)")


def test_the_identity_route_answers_no_secret():
    """The response has four fields and the stored envelope is not among them.

    The private half is absent from `InstanceIdentityOut`, which is the schema's answer rather than a
    docstring's, and this checks the serialized body rather than the model so a field added later that
    leaks it — even a derived one — is caught here.
    """
    _clear()
    with _admin() as client:
        body = _identity_route(client)

    assert set(body) == {"instance_id", "public_key", "fingerprint", "created_at"}
    assert _stored_private_half() not in json.dumps(body)


def test_any_signed_in_account_reads_the_same_box_identity():
    """One identity per box (§2), so this read is router-wide rather than owner-scoped.

    A normal account's peers see this key, and the values are already sent to any router that
    completes a handshake, which is why the gate is a sign-in rather than administrator-only.
    """
    _clear()
    _account(OTHER_USER, OTHER_PASS)
    with _admin() as admin_client, _signed_in(OTHER_USER, OTHER_PASS) as user_client:
        assert _identity_route(admin_client) == _identity_route(user_client)


def test_an_anonymous_caller_reads_no_identity():
    """Public to a peer's router is not public to a stranger: the read sits behind the sign-in."""
    _clear()
    with TestClient(app) as client:
        assert client.get("/admin/api/v1/peering/identity").status_code == 401

def test_the_peering_code_is_an_invite_secret_not_a_wire_credential():
    """§7's rule made mechanical: an invite secret cannot buy inference (#1198).

    The code is `peer-…`, and `/v1` resolves a bearer against `clientkey`, where a peer has no row.
    A federation credential is #1177 scope item 5 and is not built (#1199 rules which one it is),
    so this asserts the door stays shut rather than what it will answer. If a later change made the
    peering code usable at `/v1`, inference would be open to anyone holding a paste that expires in
    a week and is not scoped to a tenant account — which is why this is a guard, not a photograph.
    """
    _clear()
    with _admin() as client:
        code = client.post("/admin/api/v1/peers",
                           json={"handle": "inbound", "base_url": PEER_URL}).json()["peering_code"]
        assert code.startswith("peer-"), "the invite secret is its own token kind, not an `sk-lr-` key"

        listing = client.get("/v1/models", headers={"Authorization": f"Bearer {code}"})
        assert listing.status_code == 401
        assert listing.json()["error"]["code"] == "invalid_api_key"

        completion = client.post("/v1/chat/completions",
                                 headers={"Authorization": f"Bearer {code}"},
                                 json={"model": "inbound/any",
                                       "messages": [{"role": "user", "content": "hi"}]})
        assert completion.status_code == 401
