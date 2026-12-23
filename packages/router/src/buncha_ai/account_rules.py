"""One rule for account credentials: slug username, both minimums (#246).

#237 put the two minimums into single constants (`names.MIN_USERNAME_LEN`,
`security.MIN_PASSWORD_LEN`) so the number could not drift, but the *check* was still written
four times — signup, the admin's create-user form, the REST `UserCreate` schema, and not at all in
first-boot bootstrap (#246's gap: a hand-written `data/config.yaml` could produce an admin named
`ops/beta`, whose profiles then address as public model ids no client can resolve, or an admin with
a one-character password).

Every account-creating path calls `validate_username_password()` and nothing else, so raising a
minimum later is a one-line change plus a test sweep, and a new create path cannot skip the rule
without failing the parity test.

Nothing here touches the database: uniqueness (`admin/name_checks.py`) is a separate question from
syntax, and signup's email rules live in `email_validation.py`.
"""
from __future__ import annotations

from .names import MAX_NAME_LEN, MIN_USERNAME_LEN, SLUG_HINT, is_slug
from .security import MIN_PASSWORD_LEN

# Wording is the signup form's existing wording (#237): users already read these, and closing a
# gap in another path is not a reason to rephrase the messages people know.
USERNAME_TOO_SHORT = f"Username must be at least {MIN_USERNAME_LEN} characters."
USERNAME_TOO_LONG = f"Username must be at most {MAX_NAME_LEN} characters."
PASSWORD_TOO_SHORT = f"Password must be at least {MIN_PASSWORD_LEN} characters."


def username_error(username: str) -> str | None:
    """Why this username is not acceptable, or None when it is.

    Callers pass the value they have already stripped; nothing here rewrites it, so a validator
    cannot silently rename the account someone asked for (#246's rejected "normalise and warn").
    """
    if not username or len(username) < MIN_USERNAME_LEN:
        return USERNAME_TOO_SHORT
    if len(username) > MAX_NAME_LEN:
        return USERNAME_TOO_LONG
    if not is_slug(username):
        return SLUG_HINT
    return None


def password_error(password: str) -> str | None:
    """Why this password is too weak to store, or None when it passes the minimum."""
    if len(password) < MIN_PASSWORD_LEN:
        return PASSWORD_TOO_SHORT
    return None


def validate_username_password(username: str, password: str) -> dict[str, str]:
    """Field → message for an account that breaks the rules; empty when it is acceptable.

    Field-keyed so the signup form keeps its inline per-field hints, and so a caller that only
    wants yes/no can test the dict for emptiness.
    """
    errors: dict[str, str] = {}
    username_problem = username_error(username)
    if username_problem is not None:
        errors["username"] = username_problem
    password_problem = password_error(password)
    if password_problem is not None:
        errors["password"] = password_problem
    return errors
