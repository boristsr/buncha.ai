"""structlog JSON logging with sensitive-header redaction (§11)."""
from __future__ import annotations

import logging
import sys

import structlog

# Header names whose values must never be logged.
REDACTED_HEADERS = {
    "authorization",
    "x-api-key",
    "proxy-authorization",
    "cookie",
    "set-cookie",
    "x-tunnel-token",
}

REDACTED = "***"


def redact_headers(headers: dict[str, str] | None) -> dict[str, str]:
    if not headers:
        return {}
    return {
        k: (REDACTED if k.lower() in REDACTED_HEADERS else v)
        for k, v in headers.items()
    }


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
