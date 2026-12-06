"""structlog JSON logging with sensitive-header redaction (§11)."""
from __future__ import annotations

import logging
import sys
from urllib.parse import urlsplit, urlunsplit

import structlog

# Header names whose values must never be logged.
REDACTED_HEADERS = {
    "authorization",
    "x-api-key",
    "proxy-authorization",
    "cookie",
    "set-cookie",
    "x-tunnel-token",
    # The Gotify app token travels as a header, not a query parameter (#274). It used to ride in
    # the URL as `?token=`, which no header mask could catch; naming it here is what keeps a
    # future header-logging call from leaking the credential that writes to the admins' alerts.
    "x-gotify-key",
}

REDACTED = "***"


def redact_headers(headers: dict[str, str] | None) -> dict[str, str]:
    if not headers:
        return {}
    return {
        k: (REDACTED if k.lower() in REDACTED_HEADERS else v)
        for k, v in headers.items()
    }


def redact_url(url: str) -> str:
    """A URL that is safe to log: credentials and query string removed (#274).

    A URL is a credential carrier in two places — ``user:password@host`` userinfo, and a query
    parameter that names a token — and neither is reachable by `redact_headers`, which is why
    secrets kept escaping the log through URLs. Both are dropped here while everything an operator
    actually reads is kept: scheme, host, port and path. The netloc is cut at the last ``@`` rather
    than rebuilt from `hostname`/`port`, so an IPv6 literal keeps its brackets.

    Callers pass a URL with a scheme, which is the shape the engine-URL guard accepts; a bare
    ``host:port`` string is parsed as if the host were the scheme, and comes back as text rather
    than raising.
    """
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc.rsplit("@", 1)[-1], parts.path, "", ""))


def _drop_color_and_timestamper(_, __, event_dict):
    # JSON output: keep ISO timestamp, drop console-only keys.
    event_dict.pop("_color", None)
    return event_dict


def configure_logging(level: str = "INFO") -> None:
    logging.basicConfig(
        format="%(message)s",
        stream=sys.stdout,
        level=getattr(logging, level.upper(), logging.INFO),
    )

    # Third-party request lines are not a log stream the router can police (#274). httpx logs
    # every request at INFO through its own logger, and the line prints the *whole* URL — query
    # string and userinfo included. Gotify's app token used to ride in that query string, so a
    # configured notification channel printed the credential to stdout on every event, healthy or
    # not. Structlog's redactors cannot help: the URL is a message string, not a header map.
    # Held at WARNING so transport failures still surface while per-request chatter does not.
    # Runs after uvicorn's own dictConfig (this is called from the lifespan), and uvicorn's config
    # names only `uvicorn*` loggers, so nothing resets these two.
    for name in ("httpx", "httpx._client"):
        logging.getLogger(name).setLevel(logging.WARNING)

    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            _drop_color_and_timestamper,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(
            getattr(logging, level.upper(), logging.INFO)
        ),
        cache_logger_on_first_use=True,
    )


def get_logger(name: str | None = None):
    return structlog.get_logger(name)
