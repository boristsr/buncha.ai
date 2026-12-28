"""Peer payloads on the admin surface (#1177 stage 1).

`PeerOut` deliberately answers *two* questions a operator reads together: what we asked for (the
handle, the address, the state we chose) and what the other side has proven (its instance id, its key,
the fingerprint to compare on two screens). A peer with no verified identity is not an error state — it
is an invite waiting — so both halves are always present and the second is simply empty.
"""
from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field

from ..models import PeerState
from ..names import MAX_NAME_LEN


class InstanceIdentityOut(BaseModel):
    """This router's own identity, read from this side (#1193).

    `docs/peering.md` §8 tells both operators to compare fingerprints on two screens before trusting a
    peer, and until this route existed only the peer's side of that pair was readable: the values below
    are what a peer receives from `POST /peering/v1/challenge`, so without them an operator has the other
    box's fingerprint and nothing of their own to set beside it.

    The **private half is not a field here**. It is not this route's answer to give, and leaving it out of
    the model is what makes that a fact of the schema rather than a promise in a docstring.
    """

    instance_id: str
    public_key: str
    # Derived from the key on every read, so it cannot disagree with the key it describes (§2's rule).
    fingerprint: str
    created_at: datetime


class PeerCreate(BaseModel):
    """Invite a peer. The handle is the namespace root, so it carries the same ceiling as every other
    typed prefix name (#957, #1014) and is slug-checked in the handler, where the refusal can say why."""

    handle: str = Field(min_length=1, max_length=MAX_NAME_LEN)
    display_name: str | None = Field(default=None, max_length=120)
    base_url: str


class PeerUpdate(BaseModel):
    """Label, address, or pause/resume. `None` leaves each field alone (#243: an echoed field is not an
    edit). `state` accepts `paused`, `active` — the latter only for a peer whose identity the handshake
    has already verified — and `invited` as the undo of a pause on a peer that has never handshook
    (#1204)."""

    display_name: str | None = Field(default=None, max_length=120)
    base_url: str | None = None
    state: PeerState | None = None


class PeerOut(BaseModel):
    id: int
    handle: str
    display_name: str | None = None
    base_url: str
    state: PeerState
    created_at: datetime
    updated_at: datetime | None = None
    deleted: bool = False
    # The code itself is never here: only whether one is live and when it stops being, which is what
    # an operator needs to decide whether to rotate it.
    peering_code_present: bool = False
    peering_code_expires_at: datetime | None = None
    # The same answer about the code *their* router minted for us: present or not, never the value.
    remote_code_present: bool = False
    remote_instance_id: str | None = None
    remote_public_key: str | None = None
    # Short public label for that key, derived rather than stored so it cannot drift from it.
    remote_key_fingerprint: str | None = None
    verified_at: datetime | None = None
    # Whether a challenge is outstanding, so "did their router call me back?" is answerable without
    # reading a log.
    challenge_pending: bool = False
    # Why the last handshake stopped. Absent until one has failed.
    last_error: str | None = None


class PeerCreated(PeerOut):
    """The invite's response, and a rotation's: the code, shown once.

    `peering_code_expires_at` is inherited rather than narrowed to a non-`None` type — a shown-once
    response always carries the window because the handler stamps it, and redeclaring the field to say
    so would make a subclass attribute that refuses writes the parent allows.
    """

    peering_code: str


class PeerRemoteCodeIn(BaseModel):
    """The peering code their router minted for us, pasted once.

    Bounded well above any real code so an oversized paste is a `422` naming the field rather than a
    value stored and never usable.
    """

    code: str = Field(min_length=8, max_length=128)


class ChallengeIn(BaseModel):
    """A peer's request for a nonce. The code is the only credential this door accepts."""

    code: str = Field(min_length=8, max_length=128)


class ChallengeOut(BaseModel):
    """What the challenger needs to answer: the nonce, and who it is answering to.

    The instance id and key are here because the challenger has no other way to learn them on first
    contact — trust is on first use, and the fingerprint is the value two operators read aloud to each
    other to confirm they are looking at the same router.
    """

    nonce: str
    instance_id: str
    public_key: str
    fingerprint: str
    expires_at: datetime


class HandshakeIn(BaseModel):
    """A peer's answer. Every field is checked before anything is written; see `accept_handshake`."""

    code: str = Field(min_length=8, max_length=128)
    instance_id: str = Field(min_length=8, max_length=64)
    public_key: str = Field(min_length=16, max_length=128)
    nonce: str = Field(min_length=8, max_length=128)
    signature: str = Field(min_length=16, max_length=128)


class HandshakeReply(BaseModel):
    """Our proof for the same nonce, so they verify us in the round trip that we verify them."""

    instance_id: str
    public_key: str
    fingerprint: str
    signature: str
    verified: bool = True
