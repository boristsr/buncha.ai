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


class PeerCreate(BaseModel):
    """Invite a peer. The handle is the namespace root, so it carries the same ceiling as every other
    typed prefix name (#957, #1014) and is slug-checked in the handler, where the refusal can say why."""

    handle: str = Field(min_length=1, max_length=MAX_NAME_LEN)
    display_name: str | None = Field(default=None, max_length=120)
    base_url: str


class PeerUpdate(BaseModel):
    """Label, address, or pause/resume. `None` leaves each field alone (#243: an echoed field is not an
    edit), and only the two operator-chosen states are accepted."""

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
    remote_instance_id: str | None = None
    remote_public_key: str | None = None
    # Short public label for that key, derived rather than stored so it cannot drift from it.
    remote_key_fingerprint: str | None = None
    verified_at: datetime | None = None


class PeerCreated(PeerOut):
    """The invite's response, and a rotation's: the code, shown once.

    `peering_code_expires_at` is inherited rather than narrowed to a non-`None` type — a shown-once
    response always carries the window because the handler stamps it, and redeclaring the field to say
    so would make a subclass attribute that refuses writes the parent allows.
    """

    peering_code: str
