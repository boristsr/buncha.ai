"""itsdangerous serializers bound to the session secret (#247) (§10.1).

Two cookies are signed with `session_secret`, never with `engine_secret`: rotating the session secret
signs browsers out and leaves stored engine credentials untouched, which is the whole point of the split.
The session cookie (`auth/sessions.py`) carries the user id, the epoch (#247) and an issue stamp (#276);
the flash cookie (`auth/flash.py`) carries `{category, text}`.

There is no serializer for the CSRF cookie, on purpose (#804). `auth/csrf.py` issues an opaque random
token and validates it by comparing the cookie with the submitted form field, so a signature over it
would cover a comparison that never consults one: whoever can forge the cookie value can also supply the
matching field. What makes double-submit work is the cookie's `HttpOnly` and `SameSite=Lax` flags — a
cross-site page can neither read the token nor know it — plus the fact that every write behind such a
form also needs a session cookie or a bearer credential, which is the thing that cannot be forged.

The two salts above are part of what each signature covers, so changing one invalidates every cookie a
browser is holding exactly like rotating the secret does. #580 renamed them with the product
(`llm-router.session` → `buncha-ai.session`), and that was ruled on #586 as a deliberate one-time
sign-out on the deploy that lands it: sessions end, open forms need a reload, and a flash message queued
across the restart is dropped. Client keys, admin API tokens and stored engine credentials are
unaffected — none of them is signed with these salts. They are not going back, so do not read a mass
sign-out after that deploy as a bug.
"""
from __future__ import annotations

from functools import lru_cache

from itsdangerous import URLSafeTimedSerializer

from ..config import get_settings

SESSION_SALT = "buncha-ai.session"
FLASH_SALT = "buncha-ai.flash"


@lru_cache
def session_serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_settings().session_secret, salt=SESSION_SALT)


@lru_cache
def flash_serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_settings().session_secret, salt=FLASH_SALT)
