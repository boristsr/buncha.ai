"""Email validation for signup (§10.4).

Syntax is always checked (via the `email-validator` library). Optionally — and by
default — the domain's deliverability is verified by resolving its MX records, which is
the `check_deliverability` bool that library exposes (it uses dnspython under the hood).

The library's deliverability check already implements the right policy:
  * MX present (non-null) → deliverable.
  * No MX → RFC 5321 §5 fallback to a globally-routable A / AAAA record.
  * Null MX (RFC 7505), NXDOMAIN, or no MX/A/AAAA → NOT deliverable (reject).
  * DNS timeout or all-nameservers-failed → treated as UNKNOWN, i.e. fail *open*, so a
    transient resolver outage never blocks a genuine signup.

The MX lookup is a blocking DNS call, so it runs in a worker thread to keep the event
loop free; the resolver lifetime bounds its latency.
"""
from __future__ import annotations

import logging

import anyio
from email_validator import EmailSyntaxError, EmailUndeliverableError, validate_email

log = logging.getLogger(__name__)

# DNS lifetime for the MX lookup (seconds). The library fails open on timeout, so this
# only bounds latency — a slow lookup never turns into a rejection.
DNS_TIMEOUT_S = 5

EMAIL_HINT = "Enter a valid email address (e.g. you@example.com)."
UNDELIVERABLE_HINT = "That email domain can't receive mail (no mail servers found)."

# Verdicts returned by check_email_deliverability().
DELIVERABLE = "deliverable"
UNDELIVERABLE = "undeliverable"
UNKNOWN = "unknown"  # DNS could not decide (timeout / no nameservers) → accepted, fail open


def normalize_email(value: str) -> str | None:
    """Return the normalized (lowercased) email, or None if the syntax is invalid.

    Syntax-only — no network. Rejects special-use / reserved domains (localhost, .local,
    .invalid, .onion, .arpa, bare .test) that can never carry a real mailbox.
    """
    value = (value or "").strip()
    if not value:
        return None
    try:
        info = validate_email(value, check_deliverability=False)
    except EmailSyntaxError:
        return None
    return info.normalized.lower()


def _deliverability_verdict(email: str) -> str:
    """Blocking MX deliverability check. Returns DELIVERABLE / UNDELIVERABLE / UNKNOWN."""
    try:
        info = validate_email(email, check_deliverability=True, timeout=DNS_TIMEOUT_S)
    except EmailUndeliverableError:
        return UNDELIVERABLE
    except EmailSyntaxError:  # already syntax-checked upstream; be defensive
        return UNDELIVERABLE
    # A genuinely reachable domain sets .mx (a real MX, or the A/AAAA fallback). The
    # fail-open cases (timeout / no nameservers) leave .mx unset — report UNKNOWN so the
    # caller accepts the signup rather than punishing a DNS outage.
    if getattr(info, "mx", None):
        return DELIVERABLE
    log.warning(
        "email deliverability indeterminate (DNS timeout / no nameservers)",
        extra={"domain": getattr(info, "ascii_domain", None)},
    )
    return UNKNOWN


async def check_email_deliverability(email: str) -> str:
    """Run the MX check off the event loop. Returns DELIVERABLE / UNDELIVERABLE / UNKNOWN."""
    return await anyio.to_thread.run_sync(_deliverability_verdict, email)
