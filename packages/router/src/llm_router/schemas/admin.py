"""Admin API schemas (§10.2)."""
from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field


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
