"""itsdangerous serializers bound to the session secret (#247) (§10.1).

All three cookies — session, CSRF, flash — are signed with `session_secret`, never with
`engine_secret`: rotating the session secret signs browsers out and leaves stored engine
credentials untouched, which is the whole point of the split.
"""
from __future__ import annotations

from functools import lru_cache

from itsdangerous import URLSafeTimedSerializer

from ..config import get_settings

SESSION_SALT = "llm-router.session"
FLASH_SALT = "llm-router.flash"
CSRF_SALT = "llm-router.csrf"


@lru_cache
def session_serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_settings().session_secret, salt=SESSION_SALT)


@lru_cache
def flash_serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_settings().session_secret, salt=FLASH_SALT)


@lru_cache
def csrf_serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_settings().session_secret, salt=CSRF_SALT)
