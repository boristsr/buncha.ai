"""#1177 stage 1, part 2: the handshake that turns an invite into a verified peer.

Both directions are here, because a handshake is one exchange and testing only half of it would let the
two halves disagree about the message they sign.

* **The door we answer** (`/peering/v1`): a code buys a nonce, an answer over that nonce makes the peer
  `active`, and everything is checked before anything is written. #129 §2.1 is the reason the check
  exists — an instance UUID is a claim until a key signs it.
* **The dial we make** (`POST /admin/api/v1/peers/{id}/handshake`): driven through `httpx.MockTransport`,
  so the assertions are about the bytes we send and what we accept back, not about a socket. A stub peer
  that verifies our signature is the proof our side is correct, and it also catches a changed
  `challenge_message` — a stub written against the current wording fails the moment that wording moves.

What is deliberately *not* here: a TLS path, and a peer whose address is only reachable through a tunnel.
Both are #1178's. Nor is anything routed here: what a verified peer's catalog row is, and who may
reach it, is `tests/test_peering_catalog.py`.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
from base64 import b64encode
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai.config import get_settings
from buncha_ai.db import get_session_factory
from buncha_ai.engine_key_migration import key_usage, pending_count, reencrypt_stored_keys
from buncha_ai.engine_keys import decrypt_credential, stored_key_id
from buncha_ai.main import app
from buncha_ai.models import Peer, PeerState, Server, User, utcnow
from buncha_ai.peering import handshake
from buncha_ai.peering.identity import (
    PeerIdentityError,
    challenge_message,
    ensure_instance_identity,
    key_fingerprint,
    verify_challenge,
)
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
PEER_URL = "https://127.0.0.1:8443"
OTHER_USER = "handshakeowner"
OTHER_PASS = "handshakeowner-pass-1"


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


def _clear() -> None:
    """Drop this module's peers, and the pseudo-server a verified one owns (#1177 part 3).

    Servers first: a peer's catalog row points at the peer, so deleting the relationship while that
    row lives is a foreign-key failure rather than a clean slate.
    """
    async def _go() -> None:
        async with get_session_factory()() as session:
            await session.exec(Server.__table__.delete())
            await session.exec(Peer.__table__.delete())
            await session.commit()

    asyncio.run(_go())


@contextlib.contextmanager
def _settings(**values):
    """Temporarily set Settings fields, restoring them after the block (the #325 precedent)."""
    settings = get_settings()
    old = {key: getattr(settings, key) for key in values}
    for key, value in values.items():
        setattr(settings, key, value)
    try:
        yield
    finally:
        for key, value in old.items():
            setattr(settings, key, value)


def _peer_row(peer_id: int) -> Peer:
    async def _go() -> Peer:
        async with get_session_factory()() as session:
            row = await session.get(Peer, peer_id)
            assert row is not None
            return row

    return asyncio.run(_go())


def _set_fields(peer_id: int, **values) -> None:
    """Move a column the test needs to age, the way a clock would have."""
    async def _go() -> None:
        async with get_session_factory()() as session:
            row = await session.get(Peer, peer_id)
            assert row is not None
            for name, value in values.items():
                setattr(row, name, value)
            session.add(row)
            await session.commit()

    asyncio.run(_go())


class _RemoteRouter:
    """A peer's side of the exchange: its own identity, and the answers its router gives.

    It verifies the signature our dial carries, so a test passes only when our side signs what the
    protocol says. That is the check a stub written against a stale message would fail.
    """

    def __init__(self, *, refuse_challenge: int | None = None,
                 refuse_handshake: int | None = None, challenge_html: bool = False,
                 sign_back: bool = True) -> None:
        self.instance_id = str(uuid4())
        self.private = Ed25519PrivateKey.generate()
        self.public_key = b64encode(
            self.private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)).decode("ascii")
        self.refuse_challenge = refuse_challenge
        self.refuse_handshake = refuse_handshake
        # The two shapes a real answer goes wrong in: a proxy in front of their router returning an HTML
        # error page with a 200 on it, and a router that accepts our proof but publishes nothing back.
        self.challenge_html = challenge_html
        self.sign_back = sign_back
        self.we_verified: bool | None = None
        self.nonce: str | None = None

    def sign_for(self, instance_id: str, nonce: str) -> str:
        return b6encode(self.private.sign(challenge_message(instance_id, nonce).encode("utf-8")))

    def handler(self) -> httpx.MockTransport:
        async def _answer(request: httpx.Request) -> httpx.Response:
            payload = _json(request.content)
            if request.url.path.endswith("/challenge"):
                if self.challenge_html:
                    return httpx.Response(200, text="<html>502 Bad Gateway</html>",
                                          headers={"content-type": "text/html"})
                if self.refuse_challenge is not None:
                    return httpx.Response(self.refuse_challenge, json={"detail": "no code like that here"})
                self.nonce = "nonce-" + uuid4().hex[:12]
                return httpx.Response(200, json={
                    "nonce": self.nonce,
                    "instance_id": self.instance_id,
                    "public_key": self.public_key,
                    "fingerprint": key_fingerprint(self.public_key),
                    "expires_at": "2026-12-28T12:00:00Z",
                })
            if self.refuse_handshake is not None:
                return httpx.Response(self.refuse_handshake, json={"detail": "we do not accept that proof"})
            try:
                verify_challenge(payload["public_key"],
                                 challenge_message(payload["instance_id"], payload["nonce"]),
                                 payload["signature"])
                self.we_verified = True
            except PeerIdentityError:
                self.we_verified = False
            if not self.sign_back:
                return httpx.Response(200, json={
                    "instance_id": self.instance_id,
                    "verified": True,
                })
            return httpx.Response(200, json={
                "instance_id": self.instance_id,
                "public_key": self.public_key,
                "fingerprint": key_fingerprint(self.public_key),
                "signature": self.sign_for(self.instance_id, payload["nonce"]),
                "verified": True,
            })

        return httpx.MockTransport(_answer)


def b6encode(raw: bytes) -> str:
    return b64encode(raw).decode("ascii")


def _json(content: bytes) -> dict:
    import json

    return json.loads(content or b"{}")


def _stub_transport(remote: _RemoteRouter) -> SimpleNamespace:
    """A stand-in for the `httpx` name inside `handshake`, so the dial talks to the stub.

    Patching the module reference rather than `httpx.AsyncClient` itself keeps the swap inside this test:
    every other caller of httpx in the suite — including the proxy's own clients — is untouched.
    """
    shim = SimpleNamespace(
        AsyncClient=lambda **kwargs: httpx.AsyncClient(
            transport=remote.handler(), **{k: v for k, v in kwargs.items() if k != "transport"}),
        HTTPError=httpx.HTTPError,
    )
    return shim


def _invite(client: TestClient, handle: str = "partner") -> tuple[int, str]:
    response = client.post("/admin/api/v1/peers",
                           json={"handle": handle, "base_url": PEER_URL})
    assert response.status_code == 201, response.text
    body = response.json()
    return int(body["id"]), body["peering_code"]


def _challenge(client: TestClient, code: str) -> dict:
    response = client.post("/peering/v1/challenge", json={"code": code})
    assert response.status_code == 200, response.text
    return response.json()


def _handshake_in(code: str, remote: _RemoteRouter, nonce: str) -> dict:
    instance_id = remote.instance_id
    return {
        "code": code,
        "instance_id": instance_id,
        "public_key": remote.public_key,
        "nonce": nonce,
        "signature": remote.sign_for(instance_id, nonce),
    }


# --------------------------------------------------------------------------- the door we answer
def test_a_challenge_moves_the_peer_to_pending_and_names_who_is_answering():
    """A code is enough to get a nonce, and the answer says which router is issuing it."""
    _clear()
    with _admin() as client:
        peer_id, code = _invite(client)
        answer = _challenge(client, code)

        assert answer["nonce"]
        assert answer["instance_id"]
        assert answer["public_key"]
        assert answer["fingerprint"] == key_fingerprint(answer["public_key"])
        assert _peer_row(peer_id).state is PeerState.pending
        assert _peer_row(peer_id).challenge_nonce == answer["nonce"]
        read = client.get(f"/admin/api/v1/peers/{peer_id}").json()
        assert read["challenge_pending"] is True
        assert read["state"] == "pending"


def test_a_verified_answer_makes_the_peer_active_and_spends_the_nonce():
    """The whole point of part 2: a signature over the nonce is what turns a claim into a record."""
    _clear()
    remote = _RemoteRouter()
    with _admin() as client:
        peer_id, code = _invite(client)
        answer = _challenge(client, code)
        response = client.post("/peering/v1/handshake",
                               json=_handshake_in(code, remote, answer["nonce"]))
        assert response.status_code == 200, response.text

        row = _peer_row(peer_id)
        assert row.state is PeerState.active
        assert row.remote_instance_id == remote.instance_id
        assert row.remote_public_key == remote.public_key
        assert row.verified_at is not None
        assert row.last_error is None
        # Spent: the same nonce cannot answer twice, so a re-handshake has to start from a fresh challenge.
        again = client.post("/peering/v1/handshake",
                            json=_handshake_in(code, remote, answer["nonce"]))
        assert again.status_code == 403
        assert "nonce" in again.json()["detail"]


def test_the_reply_proves_this_router_for_the_same_nonce():
    """The round trip verifies both directions, so neither side has to call twice to be trusted."""
    _clear()
    remote = _RemoteRouter()
    with _admin() as client:
        _, code = _invite(client)
        answer = _challenge(client, code)
        reply = client.post("/peering/v1/handshake",
                            json=_handshake_in(code, remote, answer["nonce"])).json()

        assert reply["instance_id"] == answer["instance_id"]
        assert reply["public_key"] == answer["public_key"]
        assert reply["verified"] is True
        # The peer's own verifier: our key, our signature, the nonce it issued.
        verify_challenge(reply["public_key"],
                         challenge_message(reply["instance_id"], answer["nonce"]),
                         reply["signature"])


def test_a_bad_signature_leaves_the_state_and_says_why():
    """A peer that cannot sign gets no record and no promotion, and the row keeps the reason."""
    _clear()
    honest = _RemoteRouter()
    liar = _RemoteRouter()
    with _admin() as client:
        peer_id, code = _invite(client)
        answer = _challenge(client, code)
        # A signature from a different key over the same message: the claim, without the proof.
        body = _handshake_in(code, honest, answer["nonce"])
        body["public_key"] = liar.public_key
        response = client.post("/peering/v1/handshake", json=body)
        assert response.status_code == 403

        row = _peer_row(peer_id)
        assert row.state is PeerState.pending
        assert row.remote_instance_id is None
        assert row.remote_public_key is None
        assert row.verified_at is None
        assert row.last_error
        assert row.last_error == response.json()["detail"]


def test_an_unknown_code_and_an_expired_one_are_both_refused():
    """The door says a code is not usable, without mapping which codes were ever issued."""
    _clear()
    with _admin() as client:
        peer_id, code = _invite(client)
        assert client.post("/peering/v1/challenge", json={"code": "peer-never-issued"}).status_code == 401
        assert client.post("/peering/v1/handshake",
                           json={"code": "peer-never-issued", "instance_id": str(uuid4()),
                                 "public_key": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
                                 "nonce": "nonce-never-issued", "signature": "AAAAAAAAAAAAAAAA"}).status_code == 401

        _set_fields(peer_id, peering_code_expires_at=utcnow() - timedelta(seconds=1))
        refused = client.post("/peering/v1/challenge", json={"code": code})
        assert refused.status_code == 401
        assert "expired" in refused.json()["detail"].lower()


def test_a_paused_peer_refuses_the_handshake():
    """An operator who paused the relationship has to undo that before a handshake can land."""
    _clear()
    remote = _RemoteRouter()
    with _admin() as client:
        peer_id, code = _invite(client)
        assert client.patch(f"/admin/api/v1/peers/{peer_id}",
                            json={"state": "paused"}).status_code == 200
        refused = client.post("/peering/v1/challenge", json={"code": code})
        assert refused.status_code == 409
        assert client.post("/peering/v1/handshake",
                           json=_handshake_in(code, remote, "nonce-not-ours")).status_code == 409


def test_an_answer_to_an_aged_challenge_is_refused():
    """The nonce is worth 15 minutes, not until someone gets round to it."""
    _clear()
    remote = _RemoteRouter()
    with _admin() as client:
        peer_id, code = _invite(client)
        answer = _challenge(client, code)
        _set_fields(peer_id, challenge_issued_at=utcnow() - handshake.CHALLENGE_TTL - timedelta(seconds=1))
        refused = client.post("/peering/v1/handshake",
                              json=_handshake_in(code, remote, answer["nonce"]))
        assert refused.status_code == 403
        assert "expired" in refused.json()["detail"].lower()
        assert _peer_row(peer_id).state is PeerState.pending


def test_two_live_peers_cannot_claim_one_verified_instance():
    """#129 §2.1's "one box is one peer", as a refusal rather than as an index error."""
    _clear()
    remote = _RemoteRouter()
    with _admin() as client:
        _, first_code = _invite(client, "partner")
        second, second_code = _invite(client, "duplicate")
        answer = _challenge(client, first_code)
        assert client.post("/peering/v1/handshake",
                           json=_handshake_in(first_code, remote, answer["nonce"])).status_code == 200

        other_answer = _challenge(client, second_code)
        refused = client.post("/peering/v1/handshake",
                              json=_handshake_in(second_code, remote, other_answer["nonce"]))
        assert refused.status_code == 409
        assert "partner" in refused.json()["detail"]
        assert _peer_row(second).state is PeerState.pending


# --------------------------------------------------------------------------- the dial we make
def test_dialing_a_peer_records_what_it_proved_and_it_verifies_us(monkeypatch):
    """Our side of the exchange, end to end against a stub peer that checks our signature."""
    _clear()
    remote = _RemoteRouter()
    with _admin() as client:
        peer_id, _ = _invite(client)
        assert client.post(f"/admin/api/v1/peers/{peer_id}/remote-code",
                           json={"code": "peer-theirs-minted-for-us"}).status_code == 200
        monkeypatch.setattr(handshake, "httpx", _stub_transport(remote))
        response = client.post(f"/admin/api/v1/peers/{peer_id}/handshake")
        assert response.status_code == 200, response.text

        assert remote.we_verified is True, "our dial did not prove this router to the peer"
        body = response.json()
        assert body["state"] == "active"
        assert body["remote_instance_id"] == remote.instance_id
        assert body["remote_key_fingerprint"] == key_fingerprint(remote.public_key)
        row = _peer_row(peer_id)
        assert row.remote_code_enc is not None  # stored, never echoed
        assert "peer-theirs-minted-for-us" not in str(row.remote_code_enc)


def test_a_peer_that_refuses_our_proof_leaves_the_row_and_says_why(monkeypatch):
    """An unreachable or refusing peer costs a sentence, not a half-verified row."""
    _clear()
    remote = _RemoteRouter(refuse_handshake=403)
    with _admin() as client:
        peer_id, _ = _invite(client)
        client.post(f"/admin/api/v1/peers/{peer_id}/remote-code",
                    json={"code": "peer-theirs-minted-for-us"})
        monkeypatch.setattr(handshake, "httpx", _stub_transport(remote))
        response = client.post(f"/admin/api/v1/peers/{peer_id}/handshake")
        assert response.status_code == 502, response.text
        assert "refused our proof" in response.json()["detail"]

        row = _peer_row(peer_id)
        assert row.state is PeerState.invited
        assert row.remote_instance_id is None
        assert row.last_error is not None


def test_a_dial_without_a_pasted_code_is_refused_before_any_socket(monkeypatch):
    """Nothing is dialed with no credential, and the refusal says what the operator has to do."""
    _clear()
    remote = _RemoteRouter()
    with _admin() as client:
        peer_id, _ = _invite(client)
        monkeypatch.setattr(handshake, "httpx", _stub_transport(remote))
        response = client.post(f"/admin/api/v1/peers/{peer_id}/handshake")
        assert response.status_code == 400
        assert "code" in response.json()["detail"].lower()
        assert remote.nonce is None, "nothing was dialled"


def test_a_refusing_address_is_refused_at_the_dial_too(monkeypatch):
    """#284 runs on the dial as well as on the write: a DNS answer may have changed since the invite."""
    _clear()
    remote = _RemoteRouter()
    with _admin() as client:
        peer_id, _ = _invite(client)
        client.post(f"/admin/api/v1/peers/{peer_id}/remote-code",
                    json={"code": "peer-theirs-minted-for-us"})
        _set_fields(peer_id, base_url="https://169.254.169.254")
        monkeypatch.setattr(handshake, "httpx", _stub_transport(remote))
        response = client.post(f"/admin/api/v1/peers/{peer_id}/handshake")
        assert response.status_code == 400
        assert remote.nonce is None


def test_an_administrator_cannot_store_their_code_or_start_their_handshake():
    """#141's narrowing and #822: who this router trusts, and what it shows them, is the owner's call."""
    _clear()
    owner_id = _account(OTHER_USER, OTHER_PASS)
    owner = _signed_in(OTHER_USER, OTHER_PASS)
    with owner as client:
        peer_id, _ = _invite(client)
    with _admin() as stranger:
        assert stranger.post(f"/admin/api/v1/peers/{peer_id}/remote-code",
                             json={"code": "peer-not-mine-to-store"}).status_code == 403
        assert stranger.post(f"/admin/api/v1/peers/{peer_id}/handshake").status_code == 403
    assert owner_id


def test_the_pasted_code_is_never_echoed_back():
    """A credential we must be able to use is still a credential: present, not readable."""
    _clear()
    with _admin() as client:
        peer_id, _ = _invite(client)
        response = client.post(f"/admin/api/v1/peers/{peer_id}/remote-code",
                               json={"code": "peer-secret-value-123"})
        assert response.status_code == 200
        assert response.json()["remote_code_present"] is True
        assert "peer-secret-value-123" not in response.text
        read = client.get(f"/admin/api/v1/peers/{peer_id}")
        assert "peer-secret-value-123" not in read.text


# --------------------------------------------------------------------------- the rotation census
def test_a_peer_s_code_joins_the_rotation_census_and_the_drain():
    """The fourth stored credential this router holds (#325's argument applied again).

    `key_usage` is what an operator reads before dropping a retired engine secret. A peer's code rides the
    same envelope and goes out on every dial, so a census that skipped it would say "nothing left on that
    id" while a handshake keeps dialling with the retired secret.
    """
    _clear()
    asyncio.run(ensure_instance_identity())
    code = "peer-code-minted-by-their-router"
    with _admin() as client:
        peer_id, _ = _invite(client)
        assert client.post(f"/admin/api/v1/peers/{peer_id}/remote-code",
                           json={"code": code}).status_code == 200

    original = get_settings().engine_secret
    moved = "the-next-engine-secret"
    before = _peer_row(peer_id)
    assert before.remote_code_enc is not None
    with _settings(engine_secret=moved, engine_secret_previous=[original]):
        on_retired = [row for row in asyncio.run(key_usage()) if not row["active"] and row["accepted"]]
        assert on_retired and on_retired[0]["rows"] >= 1, (
            "a stored peer code has to appear on the retired key, or retiring that secret leaves a dial "
            "carrying a credential the page said was gone"
        )
        assert asyncio.run(pending_count()) >= 1
        report = asyncio.run(reencrypt_stored_keys())
        assert report["remaining"] == 0, report

        # Read back while both keys are still accepted: the moved value has to be usable, which is the
        # whole difference between encrypting this credential and hashing our own. Restoring the
        # settings afterwards would make the new envelope unreadable on purpose.
        after = _peer_row(peer_id)
        assert after.remote_code_enc != before.remote_code_enc
        assert stored_key_id(after.remote_code_enc) != stored_key_id(before.remote_code_enc)
        assert decrypt_credential(after.remote_code_enc,
                                  subject=handshake.REMOTE_CODE_SUBJECT) == code

    # Put every row back on the key the session keeps accepting. The test database outlives the module,
    # so a credential left on a key nobody restores is #247's "unreadable" sentence to whichever module
    # next signs with it — and the dial path is the first reader of the identity outside its own file.
    with _settings(engine_secret=original, engine_secret_previous=[moved]):
        asyncio.run(reencrypt_stored_keys())


def test_the_drain_moves_the_live_row_when_a_handle_is_reused():
    """A handle is reusable after a tombstone (§4), so the drain has to write back to the row it read.

    The census selects live rows; the rewrite used to find them again by handle. One tombstoned row and
    one live row sharing a handle makes that lookup ambiguous, and it picks the older row: the live
    peer's code written onto a dead one, and the live peer still dialing with the retired secret. That
    is worse than not moving it — the Settings page then reports nothing left on the retired key while
    a handshake keeps using it.
    """
    _clear()
    asyncio.run(ensure_instance_identity())
    code = "peer-code-minted-by-their-router"
    with _admin() as client:
        gone_id, _ = _invite(client, "reused")
        assert client.delete(f"/admin/api/v1/peers/{gone_id}").status_code == 204
        live_id, _ = _invite(client, "reused")
        assert client.post(f"/admin/api/v1/peers/{live_id}/remote-code",
                           json={"code": code}).status_code == 200

    original = get_settings().engine_secret
    moved = "the-other-engine-secret"
    before = _peer_row(live_id)
    with _settings(engine_secret=moved, engine_secret_previous=[original]):
        report = asyncio.run(reencrypt_stored_keys())
        assert report["remaining"] == 0, report

        after = _peer_row(live_id)
        assert after.remote_code_enc != before.remote_code_enc, (
            "the live peer's code stayed on the retired secret the operator is about to drop"
        )
        assert decrypt_credential(after.remote_code_enc,
                                  subject=handshake.REMOTE_CODE_SUBJECT) == code
        assert _peer_row(gone_id).remote_code_enc is None, (
            "the drain wrote a live peer's code onto the tombstone that used to hold the handle"
        )

    with _settings(engine_secret=original, engine_secret_previous=[moved]):
        asyncio.run(reencrypt_stored_keys())


def test_deleting_a_peer_destroys_both_codes_and_the_outstanding_nonce():
    """A tombstone must not stay dialable in either direction (#325's rule, applied outbound too)."""
    _clear()
    with _admin() as client:
        peer_id, code = _invite(client)
        _challenge(client, code)
        assert client.post(f"/admin/api/v1/peers/{peer_id}/remote-code",
                           json={"code": "peer-theirs-minted-for-us"}).status_code == 200
        assert client.delete(f"/admin/api/v1/peers/{peer_id}").status_code == 204

        row = _peer_row(peer_id)
        assert row.deleted_at is not None
        assert row.peering_code_hash is None
        assert row.remote_code_enc is None
        assert row.challenge_nonce is None
        assert row.challenge_issued_at is None
        # The door a dead relationship used: the same sentence as an unknown code, not a special one.
        assert client.post("/peering/v1/challenge", json={"code": code}).status_code == 401


def test_a_peer_answering_in_html_is_refused_as_malformed(monkeypatch):
    """A proxy returning an HTML error page with a `200` on it is not an identity (#1177 §8)."""
    _clear()
    remote = _RemoteRouter(challenge_html=True)
    with _admin() as client:
        peer_id, _ = _invite(client)
        client.post(f"/admin/api/v1/peers/{peer_id}/remote-code",
                    json={"code": "peer-theirs-minted-for-us"})
        monkeypatch.setattr(handshake, "httpx", _stub_transport(remote))
        response = client.post(f"/admin/api/v1/peers/{peer_id}/handshake")
        assert response.status_code == 502, response.text
        assert "without an identity" in response.json()["detail"]
        assert _peer_row(peer_id).state is PeerState.invited


def test_a_peer_that_signs_nothing_back_is_refused(monkeypatch):
    """An answer that accepts our proof but publishes no signature proves nothing either way."""
    _clear()
    remote = _RemoteRouter(sign_back=False)
    with _admin() as client:
        peer_id, _ = _invite(client)
        client.post(f"/admin/api/v1/peers/{peer_id}/remote-code",
                    json={"code": "peer-theirs-minted-for-us"})
        monkeypatch.setattr(handshake, "httpx", _stub_transport(remote))
        response = client.post(f"/admin/api/v1/peers/{peer_id}/handshake")
        assert response.status_code == 502, response.text
        assert "without signing anything back" in response.json()["detail"]
        row = _peer_row(peer_id)
        assert row.state is PeerState.invited
        assert row.remote_instance_id is None


def test_a_dial_with_an_unreadable_identity_secret_is_refused_as_ours(monkeypatch):
    """#247's named condition on *our* half: the remedy is here, so the status is not their fault."""
    _clear()
    asyncio.run(ensure_instance_identity())
    remote = _RemoteRouter()
    with _admin() as client:
        peer_id, _ = _invite(client)
        # The identity row is under the engine secret it was minted with; the peer's code is stored
        # *inside* the block, under the new one, so the unreadable half this dial hits is ours.
        with _settings(engine_secret="a-different-engine-secret", engine_secret_previous=[]):
            client.post(f"/admin/api/v1/peers/{peer_id}/remote-code",
                        json={"code": "peer-theirs-minted-for-us"})
            monkeypatch.setattr(handshake, "httpx", _stub_transport(remote))
            response = client.post(f"/admin/api/v1/peers/{peer_id}/handshake")
        assert response.status_code == 409, response.text
        assert "identity key" in response.json()["detail"]
        # Their challenge door was still reached — that leg needs no key of ours — but the proof was
        # never sent, because this router could not read its own private half.
        assert remote.nonce is not None
        assert remote.we_verified is None, "our proof left a router that could not sign it"
        assert _peer_row(peer_id).state is PeerState.invited
        assert _peer_row(peer_id).last_error is not None
