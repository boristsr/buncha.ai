"""Admin API schemas (§10.2)."""
from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field

from ..models import ConnectMode, KeyPriority, NodeType, ServerStatus, ShareScope


class MeOut(BaseModel):
    id: int
    username: str
    email: str | None = None
    is_admin: bool


class TokenCreate(BaseModel):
    name: str = Field(min_length=1, max_length=80)


class TokenOut(BaseModel):
    id: int
    name: str
    created_at: datetime
    last_used_at: datetime | None = None


class TokenCreated(TokenOut):
    token: str  # full secret, returned once


class InviteCreate(BaseModel):
    max_uses: int = Field(default=1, ge=1, le=1000)
    expires_in_days: int = Field(default=7, ge=1, le=365)


class InviteOut(BaseModel):
    code: str
    max_uses: int
    use_count: int
    expires_at: datetime
    created_at: datetime
    used_by: int | None = None


class ServerCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    connect_mode: ConnectMode = ConnectMode.tunnel
    engine_url: str = "http://127.0.0.1:8000"
    max_concurrent: int = Field(default=1, ge=1, le=64)
    node_type: NodeType = NodeType.auto
    share_scope: ShareScope = ShareScope.owner
    # Direct mode only: the upstream engine's API key, encrypted at rest (§11).
    upstream_api_key: str | None = None


class ServerOut(BaseModel):
    id: int
    name: str
    connect_mode: ConnectMode
    engine_url: str
    status: ServerStatus
    node_type: NodeType
    max_concurrent: int
    share_scope: ShareScope
    created_at: datetime
    last_seen_at: datetime | None = None
    online: bool = False  # live tunnel connection present (§4)


class ServerCreated(ServerOut):
    tunnel_token: str | None = None  # shown once
    docker_command: str | None = None  # shown once (tunnel mode)


class KeyCreate(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    priority: KeyPriority = KeyPriority.medium
    privacy_mode: bool = False


class KeyOut(BaseModel):
    id: int
    name: str
    key_prefix: str
    priority: KeyPriority
    privacy_mode: bool
    created_at: datetime
    revoked_at: datetime | None = None


class KeyCreated(KeyOut):
    key: str  # full secret, shown once
