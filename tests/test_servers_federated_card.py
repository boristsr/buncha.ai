"""#1205: a peer's catalog row on `/servers` says what it is, and offers nothing that refuses.

`docs/peering.md` §4.1 gives a verified peer a `Server` row — the catalog its federated models live
in. That row appeared on `/servers` as an ordinary machine: the same card, the same Name box, the same
Engine URL box, the same Delete button, and three guards that refused all of them with a `409` only
after the operator pressed. #1203 rules that a card cannot offer a write its own route refuses, and
`/servers` is precisely where an operator goes to stop a machine — so the boundary has to be on the
card, not behind it.

What this pins, in the order a reader meets it:

* **Provenance is on the card.** A row with `Server.peer_id` set carries the **federated peer** chip,
  which is a link to `/peers`: the page that owns the relationship is elsewhere, and the chip is the
  way there. An ordinary machine's card has no such chip.
* **The three refused controls are absent.** Name, Engine URL and Delete. The values are still printed,
  disabled — #671's rule that a reader of the fleet gets to see how a row is wired — each with the
  sentence naming who owns it.
* **The door is still the enforcement.** Hiding a control is presentation; a hand-crafted POST must be
  refused as before. `POST /servers/{id}` keeps the handle when the card posts no name at all, and
  refuses one that names a different slug; `POST /servers/{id}/roll-name` refuses a peer's row, which
  is the hole the card used to open: a handle can look generated (`run-otter`), and that button renamed
  it.
* **The writes that do apply stay live** — the label and the availability switch — or the card would
  have been made read-only rather than honest.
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

from buncha_ai.auth.tokens import hash_token
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import Peer, PeerState, Server, User, utcnow
from buncha_ai.peering.catalog import ensure_peer_server
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
USER_PASS = "passw0rd123"
# Nothing listens here. A peer's address is only ever read on this page, never dialled: every test
# here is about what the card renders and what the handlers accept.
PEER_URL = "https://peer-1205.invalid"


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
    client.get("/servers")
    return client.cookies.get("lr_csrf")


def _admin_id() -> int:
    async def _go() -> int:
        async with get_session_factory()() as session:
            row = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            assert row is not None
            return row.id

    return asyncio.run(_go())


def _account(username: str) -> int:
    """A second, ordinary account, created directly so the test is about the card and not the Users page."""
    async def _go() -> int:
        async with get_session_factory()() as session:
            existing = (await session.exec(select(User).where(User.username == username))).first()
            if existing is not None:
                return existing.id
            session.add(User(username=username, password_hash=hash_password(USER_PASS),
                             is_admin=False, is_active=True))
            await session.commit()
            return (await session.exec(select(User).where(User.username == username))).first().id

    return asyncio.run(_go())


def _machine(name: str, owner_id: int | None = None) -> int:
    """An ordinary direct server: the comparison every absence assertion on this page needs."""
    owner_id = owner_id if owner_id is not None else _admin_id()

    async def _go() -> int:
        async with get_session_factory()() as session:
            row = Server(owner_id=owner_id, name=name, engine_url="http://127.0.0.1:59999",
                         enabled=True)
            session.add(row)
            await session.commit()
            return (await session.exec(select(Server).where(Server.name == name))).first().id

    return asyncio.run(_go())


def _verified_peer(handle: str, owner_id: int | None = None) -> tuple[int, int]:
    """A verified peer and the catalog row its handshake would have created, as `(server_id, peer_id)`.

    The row comes from `ensure_peer_server`, the same call the handshake makes, so the card is being
    asked about the shape a real verification leaves behind — including `peer_id`, the one column every
    difference on the card reads. The **server** id leads because every assertion here is about a card.
    """
    owner_id = owner_id if owner_id is not None else _admin_id()

    async def _go() -> tuple[int, int]:
        async with get_session_factory()() as session:
            peer = Peer(owner_id=owner_id, handle=handle, display_name=None, base_url=PEER_URL,
                        state=PeerState.active,
                        peering_code_hash=hash_token(f"{handle}-invite-code"),
                        peering_code_expires_at=utcnow() + timedelta(days=7), created_at=utcnow(),
                        remote_instance_id=f"{handle}-instance",
                        remote_public_key=b64encode(bytes(range(32))).decode("ascii"),
                        verified_at=utcnow())
            session.add(peer)
            await session.commit()
            await session.refresh(peer)
            server = await ensure_peer_server(session, peer)
            await session.commit()
            await session.refresh(server)
            return server.id or 0, peer.id or 0

    return asyncio.run(_go())


def _server_row(server_id: int) -> Server:
    async def _go() -> Server:
        async with get_session_factory()() as session:
            row = await session.get(Server, server_id)
            assert row is not None
            return row

    return asyncio.run(_go())


def _card(markup: str, server_id: int) -> str:
    """One card, from its opening `<div>` to the next card of either kind.

    The shared test database keeps other servers on the page, so an assertion about *this* row has to
    be bounded by it: a needle found on a neighbouring card proves nothing. A card is identified by the
    `#<id>` the head prints beside its name.
    """
    opener = '<div class="card server-card server-row"'
    marker = f"#{server_id}<"
    start = markup.find(opener)
    while start != -1:
        ends = [end for end in (
            markup.find(opener, start + len(opener)),
            markup.find('class="card server-card server-deleted"', start + len(opener)),
        ) if end != -1]
        window = markup[start:min(ends)] if ends else markup[start:]
        if marker in window:
            return window
        start = markup.find(opener, start + len(opener))
    raise AssertionError(f"no card rendered for server {server_id}")


def _flash(markup: str) -> str:
    """The page's flash lines, unescaped: Jinja writes an apostrophe as `&#39;`, and these sentences
    are the guards' evidence that a refusal reached the operator rather than only the log."""
    return " ".join(_html.unescape(one) for one in re.findall(r'class="flash[^"]*"[^>]*>(.*?)<', markup))


# --------------------------------------------------------------------------- what the card says
def test_a_peers_row_is_marked_federated_and_an_ordinary_machine_is_not():
    """Provenance is the fact an operator was missing, and it has to be readable without expanding a card."""
    sid, _ = _verified_peer("proven-box")
    plain = _machine("plain-box")
    with TestClient(app) as client:
        _login(client)
        page = client.get("/servers").text
        peer_card = _card(page, sid)
        assert 'class="tag tag-federated"' in peer_card
        assert "federated peer" in peer_card
        assert 'href="/peers"' in peer_card, "the chip does not lead to the page that owns the row"
        assert "not a machine on this box" in peer_card

        assert "tag-federated" not in _card(page, plain), "an ordinary machine marked as a federation"


def test_the_chip_names_the_handle_the_card_is_about():
    """Two federations on one page must not be interchangeable, or the chip says only "odd row"."""
    first, _ = _verified_peer("first-box")
    second, _ = _verified_peer("second-box")
    with TestClient(app) as client:
        _login(client)
        page = client.get("/servers").text
        assert "first-box" in _card(page, first)
        assert "second-box" in _card(page, second)
        assert "second-box" not in _card(page, first)


# --------------------------------------------------------------------------- what the card does not offer
def test_a_peers_card_has_no_rename_no_address_and_no_delete():
    sid, _ = _verified_peer("refused-box")
    with TestClient(app) as client:
        _login(client)
        card = _card(client.get("/servers").text, sid)
        assert 'name="name"' not in card, "a Name box the guard refuses on save"
        assert 'name="engine_url"' not in card, "an Engine URL box that would re-point a federation"
        assert f"/servers/{sid}/delete" not in card, "a Delete button on the row that cannot be deleted"
        assert f"/servers/{sid}/roll-name" not in card, "the no-JavaScript rename, on a row with no name to rename"
        assert f'data-target="server-name-{sid}"' not in card, "a dice that would roll a peer's namespace root"
        assert f'data-target="server-display-name-{sid}"' in card, "the label's dice went with the name's"
        assert "The Peers page owns it" in card
        assert "Re-point the federation on the Peers page" in card
        assert "tombstones this row with the peer" in card


def test_the_refused_values_are_still_readable():
    """Greyed rather than absent (#671): an operator reading the fleet has to see where a row dials."""
    sid, _ = _verified_peer("readable-box")
    with TestClient(app) as client:
        _login(client)
        card = _card(client.get("/servers").text, sid)
        assert '<input value="readable-box" disabled>' in card
        assert PEER_URL in card
        assert card.count("disabled") >= 2, "one of the two read-only values became an editable box"


def test_an_ordinary_card_keeps_all_three_controls():
    """The absence must be about `peer_id`, not about the page having lost its controls."""
    plain = _machine("ordinary-box")
    with TestClient(app) as client:
        _login(client)
        card = _card(client.get("/servers").text, plain)
        assert 'name="name"' in card and 'name="engine_url"' in card
        assert f"/servers/{plain}/delete" in card


def test_a_generated_looking_handle_offers_no_rename_and_a_chosen_one_neither():
    """The old gate was `is_generated_name`, and a handle can match it — `run-otter` is both."""
    rolled, _ = _verified_peer("run-otter")
    typed, _ = _verified_peer("Lab-Router")
    with TestClient(app) as client:
        _login(client)
        page = client.get("/servers").text
        for sid in (rolled, typed):
            card = _card(page, sid)
            assert f"/servers/{sid}/roll-name" not in card
            assert f'data-target="server-name-{sid}"' not in card
            assert f"/servers/{sid}/delete" not in card


# --------------------------------------------------------------------------- the door still refuses
def test_saving_a_peers_card_that_posts_no_name_keeps_the_handle():
    """The card no longer renders the box, so an omitted name is inert — not a missing-field refusal."""
    sid, _ = _verified_peer("inert-box")
    with TestClient(app) as client:
        _login(client)
        r = client.post(f"/servers/{sid}", data={
            "display_name": "Labelled by hand",
            "max_concurrent": "0",
            "node_type": _server_row(sid).node_type.value,
            "share_scope": "owner",
            "csrf_token": _csrf(client),
        }, follow_redirects=False)
        assert r.status_code == 303, r.text
        row = _server_row(sid)
        assert row.name == "inert-box", "an omitted name wrote something into the namespace root"
        assert row.display_name == "Labelled by hand"
        # The Engine URL box is gone from this card too, and #243 A's rule already makes an absent
        # `engine_url` inert (`engine_url.strip() or server.engine_url`). Asserted here rather than
        # trusted: the two fields the card stopped rendering are the two a save must not move.
        assert row.engine_url == PEER_URL, "a save with no address box rewrote where the peer dials"


def test_a_crafted_rename_of_a_peers_row_is_still_refused():
    sid, _ = _verified_peer("crafted-box")
    with TestClient(app) as client:
        _login(client)
        r = client.post(f"/servers/{sid}", data={
            "name": "renamed-by-force",
            "max_concurrent": "0",
            "node_type": _server_row(sid).node_type.value,
            "share_scope": "owner",
            "csrf_token": _csrf(client),
        }, follow_redirects=False)
        assert r.status_code == 303
        assert "named after the peer's handle" in _flash(client.get("/servers").text)
        assert _server_row(sid).name == "crafted-box"


def test_a_crafted_repoint_of_a_peers_row_is_still_refused():
    sid, _ = _verified_peer("moved-box")
    with TestClient(app) as client:
        _login(client)
        r = client.post(f"/servers/{sid}", data={
            "name": "moved-box",
            "engine_url": "https://somewhere-else.invalid",
            "full_settings": "1",
            "max_concurrent": "0",
            "node_type": _server_row(sid).node_type.value,
            "share_scope": "owner",
            "csrf_token": _csrf(client),
        }, follow_redirects=False)
        assert r.status_code == 303
        assert "peer's own address" in _flash(client.get("/servers").text)
        assert _server_row(sid).engine_url == PEER_URL


def test_the_no_javascript_rename_refuses_a_peers_row():
    """The hole the card used to open: this handler renamed anything of generated shape, handles included."""
    sid, _ = _verified_peer("roll-otter")
    with TestClient(app) as client:
        _login(client)
        r = client.post(f"/servers/{sid}/roll-name", data={
            "csrf_token": _csrf(client),
        }, follow_redirects=False)
        assert r.status_code == 303
        assert "named after the peer's handle" in _flash(client.get("/servers").text)
        assert _server_row(sid).name == "roll-otter", "a federation's namespace root moved"


def test_deleting_a_peers_row_from_the_page_is_still_refused():
    sid, _ = _verified_peer("delete-box")
    with TestClient(app) as client:
        _login(client)
        r = client.post(f"/servers/{sid}/delete", data={
            "csrf_token": _csrf(client),
        }, follow_redirects=False)
        assert r.status_code == 303
        assert "catalog of a federated peer" in _flash(client.get("/servers").text)
        assert _server_row(sid).deleted_at is None


# --------------------------------------------------------------------------- what stays editable
def test_the_availability_switch_still_works_on_a_peers_row():
    """§4.1: the card's switch is the operator's own lever, and pause and resume leave it alone."""
    sid, _ = _verified_peer("switch-box")
    with TestClient(app) as client:
        _login(client)
        r = client.post(f"/servers/{sid}/enabled", data={
            "enabled": "false",
            "csrf_token": _csrf(client),
        }, follow_redirects=False)
        assert r.status_code == 303, r.text
        assert _server_row(sid).enabled is False


def test_a_foreign_peers_card_offers_no_widening_control():
    """#141 and #1203 together: an administrator reads a foreign peer row and gets none of its levers."""
    other = _account("federation-owner")
    sid, _ = _verified_peer("foreign-box", owner_id=other)
    with TestClient(app) as client:
        _login(client)
        card = _card(client.get("/servers").text, sid)
        assert "tag-federated" in card, "an administrator cannot tell a foreign row is a federation"
        assert 'name="name"' not in card and 'name="engine_url"' not in card
        assert f"/servers/{sid}/delete" not in card


def test_a_grantee_sees_the_chip_and_nothing_else_about_the_federation():
    """#206 is a read rule: the row's kind is not the owner's operating detail."""
    owner = _account("grant-owner")
    sid, _ = _verified_peer("granted-box", owner_id=owner)
    reader = _account("grant-reader")

    async def _share() -> None:
        async with get_session_factory()() as session:
            row = await session.get(Server, sid)
            row.share_scope = "all"
            session.add(row)
            await session.commit()

    asyncio.run(_share())
    assert reader != owner
    with TestClient(app) as client:
        _login(client, "grant-reader", USER_PASS)
        card = _card(client.get("/servers").text, sid)
        assert "tag-federated" in card
        assert "<form" not in card, "a grantee got a settings form for someone else's federation"
