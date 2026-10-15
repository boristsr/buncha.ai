"""itsdangerous serializers bound to the app secret (§10.1)."""
from __future__ import annotations

from functools import lru_cache

from itsdangerous import URLSafeTimedSerializer

from ..config import get_settings

SESSION_SALT = "llm-router.session"
FLASH_SALT = "llm-router.flash"
CSRF_SALT = "llm-router.csrf"


@lru_cache
def session_serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_settings().secret_key, salt=SESSION_SALT)


@lru_cache
def flash_serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_settings().secret_key, salt=FLASH_SALT)


@lru_cache
def csrf_serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_settings().secret_key, salt=CSRF_SALT)
