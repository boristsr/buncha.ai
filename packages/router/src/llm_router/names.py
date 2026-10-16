"""Model-id namespacing + slug validation (§6.5).

Concrete models are presented to clients as ``<server-name>/<engine-model-id>`` and virtual
profiles as ``<username>/<profile-name>``. The prefix makes a public model id unambiguous
across servers and users, so two servers hosting the same engine model no longer collapse into
one entry in ``/v1/models``.

The prefix is a *router-facing* namespace only: when a request is proxied the router rewrites
the outgoing ``model`` field back to the engine's own bare id (see ``proxy.router``), so an
upstream engine never sees ``apoc/…``.

Server names, usernames, and profile names are the router-controlled prefixes, so they are
restricted to a slug charset that can never contain the ``/`` separator. The engine-reported
model id (the part after the first slash) keeps whatever the engine reports, including dots
and further slashes; we always split on the FIRST slash only.
"""
from __future__ import annotations

import re

# Letters, digits, dot, dash, underscore. No slash (the separator), no spaces, no other symbols.
SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
SLUG_HINT = "Letters, numbers, dot, dash, or underscore only — no spaces or slashes."


def is_slug(value: str) -> bool:
    """True when ``value`` is safe to use as a namespace prefix (server name / username / profile name)."""
    return bool(value) and SLUG_RE.match(value) is not None


# Deliberately permissive: reject only obviously-invalid values (no @, spaces, or missing TLD).
# We are not an email gateway — just enough to keep signup tidy without a heavyweight validator.
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
EMAIL_HINT = "Enter a valid email address (e.g. you@example.com)."


def is_email(value: str) -> bool:
    """True when ``value`` looks like a usable email address."""
    return bool(value) and EMAIL_RE.fullmatch(value.strip()) is not None


def public_id(prefix: str, rest: str) -> str:
    """Compose the public model id ``prefix/rest``."""
    return f"{prefix}/{rest}"


def split_prefixed(requested: str) -> tuple[str, str] | None:
    """Split a requested model id on the FIRST slash → ``(prefix, rest)``.

    Returns ``None`` when there is no slash (a bare model id). ``rest`` may itself contain
    slashes, so an engine id like ``meta-llama/Llama-3`` stays intact after a server prefix.
    """
    idx = requested.find("/")
    if idx == -1:
        return None
    return requested[:idx], requested[idx + 1:]
