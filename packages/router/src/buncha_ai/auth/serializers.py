"""itsdangerous serializers bound to the session secret (#247) (§10.1).

All three cookies — session, CSRF, flash — are signed with `session_secret`, never with
`engine_secret`: rotating the session secret signs browsers out and leaves stored engine
credentials untouched, which is the whole point of the split.

The three salts below are part of what a signature covers, so changing one invalidates every cookie
a browser is holding exactly like rotating the secret does. #580 renamed them with the product
(`llm-router.session` → `buncha-ai.session`), and that was ruled on #586 as a deliberate one-time
sign-out on the deploy that lands it: sessions end, open forms need a reload, and a flash message
queued across the restart is dropped. Client keys, admin API tokens and stored engine credentials
are unaffected — none of them is signed with these salts. They are not going back, so do not read a
mass sign-out after that deploy as a bug.
"""
from __future__ import annotations

from functools import lru_cache

from itsdangerous import URLSafeTimedSerializer

from ..config import get_settings

SESSION_SALT = "buncha-ai.session"
FLASH_SALT = "buncha-ai.flash"
CSRF_SALT = "buncha-ai.csrf"


@lru_cache
def session_serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_settings().session_secret, salt=SESSION_SALT)


@lru_cache
def flash_serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_settings().session_secret, salt=FLASH_SALT)


@lru_cache
def csrf_serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_settings().session_secret, salt=CSRF_SALT)
