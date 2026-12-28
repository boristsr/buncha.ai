"""#1203: the Peers page — what a card prints, and what it offers.

The page is a second door onto the same rows, so its rules are the REST door's rules rendered honestly,
not new ones:

* **A secret prints once, on the one response that minted it** (§7). Codes are minted by
  `admin/peering.py`'s `invite_peer` and `rotate_code`, shared with the REST door; the value may appear
  on exactly that render and on no other — including never for the code somebody *pasted*, which the
  door encrypts (#247) and the page must not echo.
* **A card cannot offer a write its own route refuses** (#141, #822). Minting, re-pointing, pasting and
  dialling decide where this router's traffic and trust go, so they are the owner's; an administrator
  holds pause and delete only. A Resume button on a foreign card would advertise a 403.
* **A failed dial says the peer's sentence and changes nothing** (§8). The operator cannot see the other
  machine, so the reason belongs on the card as well as in the flash, and the chip must not move.
* **The handle is freed when the relationship goes** (§4), which is what makes *Remove peer* the whole
  undo of an invite.
"""
from __future__ import annotations

import asyncio
import html as _html
import os
import re
from base64 import b64encode
from datetime import timedelta

from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai.admin.peering import HTTPS_HINT
from buncha_ai.auth.tokens import hash_token
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ConnectMode, Peer, PeerState, Server, ServerStatus, User, utcnow
from buncha_ai.peering.catalog import ensure_peer_server
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
USER_PASS = "passw0rd123"
# Nothing listens here, so a dial at it fails on the socket — the real failure a peer's router that has
# not started yet produces, and the same address `tests/test_peering_admin.py` uses for it.
PEER_URL = "https://127.0.0.1:8443"
REMOTE_CODE = "peer-" + "a" * 32


def _login(client: TestClient, username: str = ADMIN_USER, password: str = ADMIN_PASS) -> None:
    client.get("/login")
    r = client.post(
        "/login",
        data={"username": username, "password": password,
              "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    )
    assert r.status_code == 303, f"sign-in failed for {username}: {r.status_code}"


def _csrf(client: TestClient) -> str:
    client.get("/peers")
    return client.cookies.get("lr_csrf")


def _account(username: str, *, active: bool = True) -> int:
    """A second, ordinary account, created directly so the test is about the card and not the Users page."""
    async def _go() -> int:
        async with get_session_factory()() as session:
            existing = (await session.exec(select(User).where(User.username == username))).first()
            if existing is not None:
                return existing.id
            session.add(User(username=username, password_hash=hash_password(USER_PASS),
                             is_admin=False, is_active=active))
            await session.commit()
            return (await session.exec(select(User).where(User.username == username))).first().id

    return asyncio.run(_go())


def _admin_id() -> int:
    async def _go() -> int:
        async with get_session_factory()() as session:
            row = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            assert row is not None
            return row.id

    return asyncio.run(_go())


def _seed_peer(handle: str, *, owner_id: int | None = None, verified: bool = False,
               state: PeerState = PeerState.invited, label: str | None = None) -> int:
    """A peer row as the door would leave it, so a test can ask about one card without dialling anyone.

    `verified` writes what a handshake records — instance id and key — and with it the catalog row the
    peer owns (#1177 §4.1), so the identity block, the Pause control and the queue switch all have
    something real behind them. Running a stub router per test would re-test
    `tests/test_peering_handshake.py` instead of the page.
    """
    owner_id = owner_id if owner_id is not None else _admin_id()

    async def _go() -> int:
        async with get_session_factory()() as session:
            row = Peer(owner_id=owner_id, handle=handle, display_name=label, base_url=PEER_URL,
                       state=state, peering_code_hash=hash_token(f"{handle}-invite-code"),
                       peering_code_expires_at=utcnow() + timedelta(days=7), created_at=utcnow())
            if verified:
                row.remote_instance_id = f"{handle}-instance"
                row.remote_public_key = b64encode(bytes(range(32))).decode("ascii")
                row.verified_at = utcnow()
                # `active` is what a handshake leaves behind; `paused` is the same proof with the
                # operator's switch off, which is the state the Resume control exists for.
                row.state = PeerState.paused if state is PeerState.paused else PeerState.active
            session.add(row)
            await session.commit()
            await session.refresh(row)
            if verified:
                await ensure_peer_server(session, row, enabled=row.state is not PeerState.paused)
                await session.commit()
            return row.id

    return asyncio.run(_go())


def _peer_row(peer_id: int) -> Peer:
    async def _go() -> Peer:
        async with get_session_factory()() as session:
            return await session.get(Peer, peer_id)

    return asyncio.run(_go())


def _catalog_row(peer_id: int) -> Server | None:
    async def _go() -> Server | None:
        async with get_session_factory()() as session:
            return (await session.exec(
                select(Server).where(Server.peer_id == peer_id, Server.deleted_at.is_(None))
            )).first()

    return asyncio.run(_go())


def _peer_handles() -> list[str]:
    async def _go() -> list[str]:
        async with get_session_factory()() as session:
            return [row.handle for row in (await session.exec(select(Peer))).all()]

    return asyncio.run(_go())


def _clear() -> None:
    async def _go() -> None:
        async with get_session_factory()() as session:
            # Servers before peers: a verified peer's catalog row points at the peer, so the
            # relationship cannot be dropped while something still references it.
            await session.exec(Server.__table__.delete())
            await session.exec(Peer.__table__.delete())
            await session.commit()

    asyncio.run(_go())


def _flashes(markup: str) -> list[tuple[str, str]]:
    """Every flash on a render, as `(category, text)` with the tags stripped."""
    out = []
    for match in re.finditer(r'class="flash flash-(\w+)"[^>]*>(.*?)</div>', markup, re.S):
        text = _html.unescape(re.sub(r"<[^>]+>", " ", match.group(2)))
        out.append((match.group(1), re.sub(r"\s+", " ", text).strip()))
    return out


def _own_identity_block(markup: str) -> str:
    """The block above the federation list: this router's own instance id and fingerprint (#1206).

    Cut between its own heading and the next one, because an assertion about *our* identity must not be
    satisfied by the same string printed on a peer's card. Unescaped first — Jinja writes the heading's
    apostrophe as `&#39;`.
    """
    heading = "This router's identity"
    start = _html.unescape(markup).find(heading)
    assert start != -1, "the page has no identity block for this router"
    end = _html.unescape(markup).find("<h2>", start + len(heading))
    text = _html.unescape(markup)[start:end if end != -1 else len(markup)]
    return text


def _card(markup: str, peer_id: int) -> str:
    """One peer's card, from its `<div class="card">` to the next.

    The page lists several, and an ownership rule is a rule about *this* card: searching the whole page
    would let the reader's own card satisfy an assertion about somebody else's.
    """
    marker = f'<span class="id-tag">#{peer_id}</span>'
    at = markup.find(marker)
    assert at != -1, f"peer #{peer_id} rendered no card"
    start = markup.rfind('<div class="card">', 0, at)
    nxt = markup.find('<div class="card">', at + len(marker))
    return markup[start:nxt if nxt != -1 else len(markup)]


def _chip(card: str) -> str:
    """The state chip's own words, which is where #533's 4a puts the translated status."""
    match = re.search(r'<span class="status[^"]*">\s*(.*?)\s*</span>', card, re.S)
    assert match is not None, "the card rendered no state chip"
    return match.group(1)


# --------------------------------------------------------------------------- the page and its nav
def test_the_page_is_behind_the_session_and_named_in_the_nav():
    """An anonymous visitor gets the sign-in page; a signed-in operator finds Peers beside Servers."""
    with TestClient(app) as client:
        anon = client.get("/peers", follow_redirects=False)
        assert anon.status_code == 303 and anon.headers["location"] == "/login"
        assert 'href="/peers"' not in client.get("/login").text

    with TestClient(app) as client:
        _login(client)
        page = client.get("/peers")
        assert page.status_code == 200
        assert "<h1>Peers</h1>" in page.text
        assert 'href="/peers"' in page.text, "the nav does not offer the page it is on"


def test_an_empty_page_says_there_is_nothing_to_federate_and_still_offers_the_form():
    _clear()
    with TestClient(app) as client:
        _login(client)
        page = client.get("/peers")
        assert "No peers yet. Invite one above." in page.text
        assert 'action="/peers"' in page.text


# --------------------------------------------------------------------------- a secret, printed once
def test_the_invite_prints_its_code_once_and_no_later_render_carries_it():
    """§7: the value is on the response that minted it and on no other page, ever."""
    _clear()
    with TestClient(app) as client:
        _login(client)
        created = client.post("/peers", data={"handle": "once-only", "base_url": PEER_URL,
                                              "csrf_token": _csrf(client)})
        assert created.status_code == 200, created.text
        block = re.search(r'<pre class="cmd" id="new-peer-code">([^<]+)</pre>', created.text)
        assert block is not None, "the shown-once box did not render"
        code = block.group(1)
        assert code.startswith("peer-"), code
        assert created.text.count(code) == 1, "the code appears more than once in the document"
        # The box names the peer it opens: two invites in one session would otherwise leave the
        # operator sending the wrong string to the wrong router.
        assert "Peering code for once-only" in _html.unescape(created.text)

        later = client.get("/peers").text
        assert code not in later, "a later render repeated a shown-once credential"
        assert 'id="new-peer-code"' not in later
        card = _card(later, _peer_ids()[0])
        assert "issued" in card, "the card stopped saying a code exists"

    row = _peer_row(_peer_ids()[0])
    assert row.peering_code_hash == hash_token(code)
    assert code not in repr(row), "the code is stored in readable form"


def _peer_ids() -> list[int]:
    async def _go() -> list[int]:
        async with get_session_factory()() as session:
            return [row.id for row in (await session.exec(select(Peer))).all()]

    return asyncio.run(_go())


def test_the_shown_once_box_carries_the_copy_affordance_and_no_second_copy_of_the_value():
    """#740's shape: the button points at the block by id, so the secret sits in one place in the DOM."""
    _clear()
    with TestClient(app) as client:
        _login(client)
        page = client.post("/peers", data={"handle": "copyable", "base_url": PEER_URL,
                                           "csrf_token": _csrf(client)})
        assert 'data-copy-target="new-peer-code"' in page.text
        assert "data-copy=" not in page.text, "the value was duplicated into a copy attribute"


def test_a_new_code_is_printed_once_and_the_code_already_sent_stops_working():
    """Rotating replaces the hash, so the string the operator already emailed cannot finish a handshake."""
    _clear()
    peer_id = _seed_peer("rotate-me")
    with TestClient(app) as client:
        _login(client)
        before = _peer_row(peer_id).peering_code_hash
        rotated = client.post(f"/peers/{peer_id}/rotate-code", data={"csrf_token": _csrf(client)})
        assert rotated.status_code == 200, rotated.text
        block = re.search(r'<pre class="cmd" id="new-peer-code">([^<]+)</pre>', rotated.text)
        assert block is not None
        after = _peer_row(peer_id)
        assert after.peering_code_hash != before
        assert hash_token(block.group(1)) == after.peering_code_hash
        assert block.group(1) not in client.get("/peers").text


def test_a_pasted_peer_code_is_never_printed_back():
    """The other router's secret is stored encrypted (#247); the page confirms it without repeating it."""
    _clear()
    peer_id = _seed_peer("paste-me")
    with TestClient(app) as client:
        _login(client)
        stored = client.post(f"/peers/{peer_id}/remote-code",
                             data={"code": REMOTE_CODE, "csrf_token": _csrf(client)},
                             follow_redirects=True)
        assert "Stored the code for peer paste-me" in _html.unescape(stored.text)
        assert REMOTE_CODE not in stored.text, "the pasted peering code was echoed into the page"

        again = client.get("/peers").text
        assert REMOTE_CODE not in again
        card = _card(again, peer_id)
        assert "stored" in card and "not pasted yet" not in card

    assert _peer_row(peer_id).remote_code_enc is not None


# --------------------------------------------------------------------------- what a card says
def test_an_unverified_card_says_its_models_are_not_here_yet():
    _clear()
    peer_id = _seed_peer("waiting")
    with TestClient(app) as client:
        _login(client)
        card = _card(client.get("/peers").text, peer_id)
        assert "Not verified yet — its models are not on this router." in card
        assert "Their instance" not in card, "an identity block on a peer that proved nothing"
        assert "not pasted yet" in card
        assert _chip(card) == "invited"


def test_a_verified_card_prints_the_identity_the_handshake_proved():
    """§8's trust-on-first-use is two operators reading one string, so that string is on the card."""
    _clear()
    peer_id = _seed_peer("proven", verified=True)
    with TestClient(app) as client:
        _login(client)
        card = _card(client.get("/peers").text, peer_id)
        assert "proven-instance" in card
        assert re.search(r"[0-9a-f]{2}(?::[0-9a-f]{2}){7}", card), "no key fingerprint on the card"
        assert re.search(r'<time class="ts" datetime="\d{4}-\d{2}-\d{2}T[^"]*\+00:00"', card), \
            "the verified stamp is not #40's machine-readable form"
        assert _chip(card) == "active"


def test_the_page_prints_this_routers_own_identity_and_the_door_says_the_same():
    """#1206: §8's check needs both fingerprints, and the page's half is the route's half.

    Asserted against the API's body rather than recomputed from the key: the point of sharing
    `admin/peering.py::own_identity` is that the console and the door print one string for one identity,
    which a test that derived the fingerprint itself could never catch.
    """
    _clear()
    with TestClient(app) as client:
        _login(client)
        api = client.get("/admin/api/v1/peering/identity")
        assert api.status_code == 200, api.text
        body = api.json()
        block = _own_identity_block(client.get("/peers").text)
        assert body["instance_id"] in block
        assert body["fingerprint"] in block, "the page shows a fingerprint the door does not answer"
        assert re.search(r'<time class="ts" datetime="\d{4}-\d{2}-\d{2}T[^"]*\+00:00"', block), \
            "the minted stamp is not #40's machine-readable form"
        assert "This key is fixed" in block


def test_the_page_holds_both_halves_of_the_fingerprint_check_and_they_differ():
    """The two strings an operator reads aloud are on one page: theirs on the card, ours above it."""
    _clear()
    peer_id = _seed_peer("proved", verified=True)
    with TestClient(app) as client:
        _login(client)
        page = client.get("/peers").text
        theirs = _card(page, peer_id)
        ours = _own_identity_block(page)
        mine = re.search(r"[0-9a-f]{2}(?::[0-9a-f]{2}){7}", ours)
        theirs_fp = re.search(r"[0-9a-f]{2}(?::[0-9a-f]{2}){7}", theirs)
        assert mine and theirs_fp, "one of the two fingerprints is not on the page"
        assert mine.group(0) != theirs_fp.group(0), "both blocks print the same key"


def test_an_ordinary_account_reads_the_same_identity_as_an_administrator():
    """§2 rules one identity per box, so the block is router-wide on the same gate as the route (#1193).

    A second account is not shown somebody else's peers, but it is shown the key its own peers see — the
    three values are already sent to any router that completes a handshake here, so nothing new is
    disclosed. A reader with no session gets the redirect, as every other page does.
    """
    _clear()
    _account("plainreader")
    with TestClient(app) as client:
        anonymous = client.get("/peers", follow_redirects=False)
        assert anonymous.status_code == 303 and anonymous.headers["location"] == "/login"

        _login(client, "plainreader", USER_PASS)
        api = client.get("/admin/api/v1/peering/identity")
        assert api.status_code == 200, api.text
        block = _own_identity_block(client.get("/peers").text)
        assert api.json()["fingerprint"] in block


def test_the_identity_block_is_read_only_while_rotation_is_unbuilt():
    """A control beside a credential that does nothing is worse than no control (#1195).

    Rotating the identity key is the *planned* undo for a fingerprint confirmed wrongly (§2.2), and no
    route or page does it yet. The block therefore says it is fixed and offers nothing to press: a
    rotate button here would tell an operator a wrong trust had been undone while the key, and every
    peer's record of it, was unchanged.
    """
    _clear()
    _seed_peer("proved", verified=True)
    with TestClient(app) as client:
        _login(client)
        block = _own_identity_block(client.get("/peers").text)
        assert "<form" not in block and "<button" not in block, "the identity block gained a control"
        assert "no way to rotate" in block, \
            "the block offers, or promises, a rotation that does not exist"


def test_the_chip_is_the_readers_word_while_the_door_keeps_the_wire_value():
    """#533's decision 4a: a status word is translated, and the wire spelling stays `active`/`paused`.

    `peer_state_label` is the display half. Both halves are asserted here, because a filter that moved
    the *value* would break the form the chip sits beside and the REST door that answers it.
    """
    _clear()
    async def _choose_pirate() -> None:
        async with get_session_factory()() as session:
            row = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            row.locale = "pir"
            session.add(row)
            await session.commit()

    asyncio.run(_choose_pirate())
    try:
        peer_id = _seed_peer("chip", verified=True)
        with TestClient(app) as client:
            _login(client)
            card = _card(client.get("/peers").text, peer_id)
            assert _chip(card) == "afloat", "the chip answered the wire value instead of the catalog"
            assert 'name="state" value="paused"' in card, "the form's wire value was translated"
    finally:
        async def _reset() -> None:
            async with get_session_factory()() as session:
                row = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
                row.locale = None
                session.add(row)
                await session.commit()

        asyncio.run(_reset())


# --------------------------------------------------------------------------- pause, resume, remove
def test_pausing_a_federation_takes_its_catalog_out_of_rotation_and_resuming_returns_it():
    """#406 through the page: the peer stops routing, its row switches off, and the flash says both."""
    _clear()
    peer_id = _seed_peer("parked", verified=True)
    with TestClient(app) as client:
        _login(client)
        paused = client.post(f"/peers/{peer_id}/state", data={"state": "paused",
                                                             "csrf_token": _csrf(client)},
                             follow_redirects=True)
        text = _html.unescape(paused.text)
        assert any(category == "success" and "Peer parked paused" in message
                   for category, message in _flashes(text)), _flashes(text)
        assert "out of rotation" in text
        assert _peer_row(peer_id).state is PeerState.paused
        assert _catalog_row(peer_id).enabled is False

        resumed = client.post(f"/peers/{peer_id}/state", data={"state": "active",
                                                              "csrf_token": _csrf(client)},
                              follow_redirects=True)
        assert _peer_row(peer_id).state is PeerState.active
        assert _catalog_row(peer_id).enabled is True
        assert "parked/…" in _html.unescape(resumed.text), \
            "the resume flash did not say how its models are addressed (#1186)"


def test_a_paused_card_offers_resume_and_an_active_one_offers_pause():
    _clear()
    live = _seed_peer("live", verified=True)
    dark = _seed_peer("dark", verified=True, state=PeerState.paused)
    with TestClient(app) as client:
        _login(client)
        page = client.get("/peers").text
        assert 'value="paused"' in _card(page, live) and 'value="active"' not in _card(page, live)
        assert 'value="active"' in _card(page, dark) and 'value="paused"' not in _card(page, dark)
        assert _chip(_card(page, dark)) == "paused"


def test_a_paused_invite_offers_the_undo_rather_than_a_resume_it_cannot_answer():
    """#1204: a peer that never handshook comes back out of a pause as `invited`, not `active`.

    Before this the card offered nothing once an invite was paused. The route would accept only
    `invited` as the undo, and the button the page had — `active` — answers `400 NOT_VERIFIED` for a row
    with no proof, so pausing an invite left `DELETE` as the only exit.
    """
    _clear()
    peer_id = _seed_peer("held")
    with TestClient(app) as client:
        _login(client)
        csrf = _csrf(client)

        paused = client.post(f"/peers/{peer_id}/state", data={"state": "paused", "csrf_token": csrf},
                             follow_redirects=True)
        held = _html.unescape(paused.text)
        card = _card(held, peer_id)
        assert 'value="invited"' in card, "a paused invite with no way back on the page"
        assert 'value="active"' not in card, "a Resume button whose route answers 400 for this row"

        back = client.post(f"/peers/{peer_id}/state", data={"state": "invited", "csrf_token": csrf},
                           follow_redirects=True)
        text = _html.unescape(back.text)
        assert "Peer held is back to invited" in text
        assert _chip(_card(text, peer_id)) == "invited"
        row = _peer_row(peer_id)
        assert row.state is PeerState.invited
        assert row.peering_code_hash is not None, "the undo destroyed the invite it exists to save"
        assert f'action="/peers/{peer_id}/handshake"' in _card(text, peer_id), (
            "the undo did not re-open the handshake it exists to re-open")


def test_removing_a_peer_destroys_both_codes_and_frees_the_handle():
    """§4 and §16.8: *Remove peer* is the whole undo of an invite, and the namespace opens again."""
    _clear()
    peer_id = _seed_peer("freed", verified=True)
    with TestClient(app) as client:
        _login(client)
        gone = client.post(f"/peers/{peer_id}/delete", data={"csrf_token": _csrf(client)},
                           follow_redirects=True)
        text = _html.unescape(gone.text)
        assert "Peer freed removed" in text
        assert "freed is free to invite again" in text
        assert f'<span class="id-tag">#{peer_id}</span>' not in text

        row = _peer_row(peer_id)
        assert row.deleted_at is not None
        assert row.peering_code_hash is None and row.remote_code_enc is None
        assert _catalog_row(peer_id) is None, "the catalog row outlived the federation"

        again = client.post("/peers", data={"handle": "freed", "base_url": PEER_URL,
                                            "csrf_token": _csrf(client)})
        assert again.status_code == 200, again.text
        assert "already exists" not in _html.unescape(again.text)


# --------------------------------------------------------------------------- who may press what
def test_a_foreign_card_names_its_owner_and_offers_only_pause_and_remove():
    """#141 and #822 rendered: an administrator narrows, never widens.

    Every control the reader may *not* use on another account's peer is asserted absent — Resume,
    re-point, New peering code, paste, Start handshake — because a button whose route answers 403 is
    exactly the failure this page exists to avoid.
    """
    _clear()
    other = _account("peerowner")
    peer_id = _seed_peer("foreign", owner_id=other, verified=True)
    own = _seed_peer("own", verified=True)
    with TestClient(app) as client:
        _login(client)
        page = client.get("/peers").text
        card = _card(page, peer_id)
        assert "· invited by peerowner" in card
        assert 'value="paused"' in card, "an administrator lost the narrowing half"
        assert 'value="active"' not in card
        assert f'action="/peers/{peer_id}/rotate-code"' not in card
        assert f'action="/peers/{peer_id}/remote-code"' not in card
        assert f'action="/peers/{peer_id}/handshake"' not in card
        assert 'name="base_url"' not in card, "a re-point field on a card its owner does not hold"
        assert f'action="/peers/{peer_id}"' in card and 'name="display_name"' in card
        # The reader's own card keeps everything, so the absence above is the ownership rule and not a
        # page that rendered no controls at all.
        assert 'name="base_url"' in _card(page, own)


def test_an_administrator_may_pause_a_foreign_federation_and_may_not_resume_it():
    """The asymmetry is enforced as well as rendered: pause narrows, resume widens (#141)."""
    _clear()
    other = _account("otherowner")
    peer_id = _seed_peer("admin-pause", owner_id=other, verified=True)
    with TestClient(app) as client:
        _login(client)
        paused = client.post(f"/peers/{peer_id}/state", data={"state": "paused",
                                                             "csrf_token": _csrf(client)},
                             follow_redirects=True)
        assert any(category == "success" for category, _ in _flashes(paused.text)), \
            _flashes(paused.text)
        assert _peer_row(peer_id).state is PeerState.paused
        assert _catalog_row(peer_id).enabled is False

        refused = client.post(f"/peers/{peer_id}/state", data={"state": "active",
                                                              "csrf_token": _csrf(client)},
                              follow_redirects=True)
        assert _peer_row(peer_id).state is PeerState.paused
        errors = [message for category, message in _flashes(refused.text) if category == "error"]
        assert errors and "owner" in errors[0].lower(), errors


def test_a_foreign_paused_invite_offers_nobody_the_undo_but_its_owner():
    """#1204 renders #141 the same way the pause does: the undo is a widening, so it is absent.

    The card still says the peer is paused and still offers *Remove peer*, because those are the two
    acts an administrator holds on somebody else's row. What must not appear is a button whose route
    answers `403` — here the *Return to invited* control, and the Resume one the row could not answer
    either way.
    """
    _clear()
    other = _account("inviteowner")
    peer_id = _seed_peer("foreignheld", owner_id=other, state=PeerState.paused)
    with TestClient(app) as client:
        _login(client)
        card = _card(client.get("/peers").text, peer_id)
        assert 'value="invited"' not in card and 'value="active"' not in card, (
            "an administrator was offered a widening on a peer that is not theirs")
        assert f'action="/peers/{peer_id}/delete"' in card

        refused = client.post(f"/peers/{peer_id}/state",
                              data={"state": "invited", "csrf_token": _csrf(client)},
                              follow_redirects=True)
        errors = [message for category, message in _flashes(refused.text) if category == "error"]
        assert errors and "owner" in errors[0].lower(), errors
        assert _peer_row(peer_id).state is PeerState.paused, "the refusal moved the row anyway"


def test_a_deactivated_account_is_refused_every_write_on_this_page():
    """The page and the door refuse the same account in the same words (#292, #1203).

    `admin/peering.py` gates all seven peer routes with `require_active_account`; a page that let a
    parked account pause, paste or delete from a card would be a second door with looser rules.
    """
    _clear()
    other = _account("parked-owner")
    peer_id = _seed_peer("parked-peer", owner_id=other)
    async def _park() -> None:
        async with get_session_factory()() as session:
            row = (await session.exec(select(User).where(User.username == "parked-owner"))).first()
            row.is_active = False
            session.add(row)
            await session.commit()

    asyncio.run(_park())
    with TestClient(app) as client:
        _login(client, "parked-owner", USER_PASS)
        for path, fields in (
            ("/peers", {"handle": "newone", "base_url": PEER_URL}),
            (f"/peers/{peer_id}", {"display_name": "renamed by a parked account"}),
            (f"/peers/{peer_id}/state", {"state": "paused"}),
            (f"/peers/{peer_id}/rotate-code", {}),
            (f"/peers/{peer_id}/remote-code", {"code": REMOTE_CODE}),
            (f"/peers/{peer_id}/handshake", {}),
            (f"/peers/{peer_id}/delete", {}),
        ):
            r = client.post(path, data={**fields, "csrf_token": _csrf(client)},
                            follow_redirects=True)
            assert "Your account is deactivated" in _html.unescape(r.text), path
        assert _peer_row(peer_id).deleted_at is None
        assert _peer_row(peer_id).display_name is None
        assert "newone" not in _peer_handles()


# --------------------------------------------------------------------------- refusals the door owns
def test_a_plain_http_address_is_refused_in_the_doors_own_sentence():
    """#1177 is HTTPS-only, and the page prints `HTTPS_HINT` rather than a wording of its own (#660)."""
    _clear()
    with TestClient(app) as client:
        _login(client)
        r = client.post("/peers", data={"handle": "insecure", "base_url": "http://router.example",
                                        "csrf_token": _csrf(client)}, follow_redirects=True)
        assert HTTPS_HINT in _html.unescape(r.text)
        assert _peer_handles() == []


def test_a_handle_that_a_live_server_holds_is_refused():
    """#207 through the page: `<server>/<model>` and `<peer>/<model>` share one prefix, server first."""
    _clear()
    owner = _admin_id()

    async def _seed_server() -> None:
        async with get_session_factory()() as session:
            session.add(Server(owner_id=owner, name="rival-box",
                               connect_mode=ConnectMode.direct, engine_url="http://127.0.0.1:9/v1",
                               status=ServerStatus.online))
            await session.commit()

    asyncio.run(_seed_server())
    with TestClient(app) as client:
        _login(client)
        r = client.post("/peers", data={"handle": "rival-box", "base_url": PEER_URL,
                                        "csrf_token": _csrf(client)}, follow_redirects=True)
        assert "A server named 'rival-box' already exists" in _html.unescape(r.text)
        assert _peer_handles() == []


def test_a_cleared_required_field_is_the_pages_sentence_not_a_page_of_json():
    """#755: a blank box is refused by the handler with the field's name, on the page."""
    _clear()
    with TestClient(app) as client:
        _login(client)
        r = client.post("/peers", data={"handle": "", "base_url": PEER_URL,
                                        "csrf_token": _csrf(client)}, follow_redirects=True)
        assert "Handle: Field required" in _html.unescape(r.text)
        assert "<h1>Peers</h1>" in r.text, "the page was replaced by the framework's error body"
        assert _peer_handles() == []


def test_an_edit_that_changed_nothing_says_so_instead_of_flashing_success():
    """#243: an echoed field is not an edit, so a Save that moved nothing must not read as one."""
    _clear()
    peer_id = _seed_peer("echoed", label="same label")
    with TestClient(app) as client:
        _login(client)
        r = client.post(f"/peers/{peer_id}", data={"display_name": "same label",
                                                   "csrf_token": _csrf(client)},
                        follow_redirects=True)
        assert any(category == "success" for category, _ in _flashes(r.text)), _flashes(r.text)
        empty = client.post(f"/peers/{peer_id}", data={"csrf_token": _csrf(client)},
                            follow_redirects=True)
        errors = [message for category, message in _flashes(empty.text) if category == "error"]
        assert errors and "Nothing to change" in errors[0], errors


def test_a_failed_dial_prints_the_peers_sentence_and_leaves_the_chip_where_it_was():
    """§8: an unreachable peer stays invited, and the reason is on the card as well as in the flash.

    Nothing listens at `PEER_URL`, so this is the failure an operator meets against a router that has
    not started yet rather than a stubbed exception.
    """
    _clear()
    peer_id = _seed_peer("silent")
    with TestClient(app) as client:
        _login(client)
        client.post(f"/peers/{peer_id}/remote-code", data={"code": REMOTE_CODE,
                                                           "csrf_token": _csrf(client)},
                    follow_redirects=True)
        dialed = client.post(f"/peers/{peer_id}/handshake", data={"csrf_token": _csrf(client)},
                             follow_redirects=True)
        text = _html.unescape(dialed.text)
        errors = [message for category, message in _flashes(text) if category == "error"]
        assert errors and "did not answer" in errors[0], errors

        row = _peer_row(peer_id)
        assert row.state is PeerState.invited, "a failed dial moved the state"
        assert row.remote_instance_id is None and row.verified_at is None
        assert row.last_error and "did not answer" in row.last_error
        assert row.last_error in client.get("/peers").text, "the reason is not on the card"
        assert _chip(_card(client.get("/peers").text, peer_id)) == "invited"
