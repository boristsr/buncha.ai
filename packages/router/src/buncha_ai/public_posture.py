"""Warn when a publicly-addressed install is running with lax production posture (#1034).

The maintainer ruled option A on 2026-12-23: defaults stay as they are so LAN and self-hosted
installs are untouched, but a box that advertises a public address gets one WARNING at startup and
a line on the Settings page's Security posture card naming the combinations that are lax for that
deployment. The startup line is the primary surface: an operator configuring through an agent sees
it in the agent's output/logs rather than only in a browser.

The four conditions are the ones the ruling names, evaluated only when `public_url` names a
non-private host:

* `cookie_secure` is off while `public_url` is `https://`;
* `engine_secret` is unset (upstream keys ride the session secret, and vanish with an ephemeral one);
* `session_secret` is unset (the router minted an ephemeral one; sessions die on restart);
* `allow_public_signup` is on **with `signup_auto_approve` on** — new accounts are created with no
  approval step at all. #1123: a gated signup (auto-approve off, every new account waits for an
  admin on the Users page) is not lax; it gets a calm informational line on the posture card
  instead, and never the startup WARNING. The first wording of this check called a gated signup
  "no invite gate", which was false for every box whose default posture the ruling keeps.
"""
from __future__ import annotations

import ipaddress
from dataclasses import dataclass
from urllib.parse import urlsplit

from .config import Settings


def _host_is_public(host: str) -> bool:
    """Whether a URL hostname looks like a public address rather than a LAN/loopback/dev target."""
    host = host.strip().lower().rstrip(".")
    if not host:
        return False
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal", ".lan",
                                             ".home.arpa")):
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        # A hostname with a dot is a public DNS name for this purpose; a bare label is a LAN name.
        return "." in host
    return not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
                or ip.is_multicast or ip.is_unspecified)


def _public_url_parts(settings: Settings) -> tuple[str | None, str | None]:
    """(host, scheme) for a public_url that names a public host, else (None, None)."""
    raw = (settings.public_url or "").strip()
    if not raw:
        return None, None
    try:
        parts = urlsplit(raw)
    except ValueError:
        return None, None
    if parts.scheme not in ("http", "https"):
        return None, None
    host = parts.hostname or ""
    if not _host_is_public(host):
        return None, None
    return host, parts.scheme


@dataclass(frozen=True)
class PublicPosture:
    """The public-address posture checks for one Settings snapshot."""

    host: str | None = None
    cookie_secure_off: bool = False
    engine_secret_unset: bool = False
    session_secret_unset: bool = False
    public_signup_open: bool = False
    signup_auto_approve: bool = False

    @property
    def signup_ungated(self) -> bool:
        """Signup open **and** auto-approved: a visitor becomes an account with no human step (#1123)."""
        return self.public_signup_open and self.signup_auto_approve

    @property
    def signup_gated(self) -> bool:
        """Signup open but held for admin approval — the gated case is informational, not lax (#1123)."""
        return self.public_signup_open and not self.signup_auto_approve

    @property
    def any(self) -> bool:
        return bool(self.cookie_secure_off or self.engine_secret_unset
                    or self.session_secret_unset or self.signup_ungated)

    def issues(self) -> list[str]:
        out: list[str] = []
        if self.cookie_secure_off:
            out.append("cookie_secure is false while public_url is https:// — set BUNCHA_AI_COOKIE_SECURE=true")
        if self.engine_secret_unset:
            out.append("engine_secret is unset — set BUNCHA_AI_ENGINE_SECRET so stored upstream keys do not ride the session secret")
        if self.session_secret_unset:
            out.append("session_secret is unset (ephemeral) — set BUNCHA_AI_SESSION_SECRET so sessions survive restarts")
        if self.signup_ungated:
            out.append("allow_public_signup is on with signup_auto_approve on — new accounts are created with no approval step; "
                       "turn auto-approve off so each new account waits for an admin on the Users page")
        return out


def inspect_public_posture(settings: Settings) -> PublicPosture:
    """Evaluate the #1034 public-address conditions; a private/blank public_url means no checks."""
    host, scheme = _public_url_parts(settings)
    if host is None:
        return PublicPosture()
    return PublicPosture(
        host=host,
        cookie_secure_off=scheme == "https" and not settings.cookie_secure,
        engine_secret_unset=not bool(settings.engine_secret),
        session_secret_unset=bool(settings.session_secret_is_ephemeral
                                  or not settings.session_secret),
        public_signup_open=bool(settings.allow_public_signup),
        signup_auto_approve=bool(settings.signup_auto_approve),
    )


def public_posture_warning(settings: Settings) -> str | None:
    """The operator-facing sentence for startup, or None when the box is private or hardened."""
    inspection = inspect_public_posture(settings)
    if not inspection.any:
        return None
    return (
        f"This router advertises a public address ({inspection.host}) with lax production posture: "
        + "; ".join(inspection.issues())
        + ". See docs/security.md §14."
    )


def log_public_posture(settings: Settings, log) -> None:
    """Emit one WARNING when a publicly-addressed box has a lax combination (#1034)."""
    warning = public_posture_warning(settings)
    if warning is not None:
        log.warning("public_posture_lax", note=warning)
