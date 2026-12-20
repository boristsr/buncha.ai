"""structlog JSON logging with sensitive-header redaction (§11)."""
from __future__ import annotations

import logging
import sys
from typing import Any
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


# Set by `monitor/otel.setup_opentelemetry()` to the OpenTelemetry log-export processor (#685), and
# cleared by `monitor.otel.shutdown()`. It lives here rather than inside `monitor/otel.py` because this
# function owns the processor chain: a processor installed once from there would be erased by the next
# `apply_log_level()` — which the Settings page calls at runtime — and the export would silently stop.
# Declared as `Any` so an unconfigured router imports nothing OpenTelemetry.
_otel_log_processor: Any = None


def _otel_export_processor(_, __, event_dict):
    """Hand the event to the OTel log pipeline when it clears the configured floor (#685).

    Placed last but one — after `format_exc_info`, so a traceback is already in the event, and before
    `JSONRenderer`, so the fields are still separate. It never renders and never mutates, and any failure
    inside it is swallowed after one loud warning: telemetry that cannot leave the process must not take a
    routing decision, or the request behind it, down with it.
    """
    processor = _otel_log_processor
    if processor is not None:
        try:
            processor(event_dict)
        except Exception:  # the export is the least important thing in this call
            if not getattr(_otel_export_processor, "_warned", False):
                _otel_export_processor._warned = True  # once per process, not once per line
                logging.getLogger("buncha_ai.otel").warning(
                    "otel_log_export_processor_failed", exc_info=True
                )
    return event_dict


LEVEL_NAMES = ("CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG")
# The level a `log_level` value that this module cannot name falls back to. Kept from the original
# `getattr(logging, name.upper(), logging.INFO)` on purpose: `apply_log_level` also runs against an
# environment value no write door validated, and a typo in `BUNCHA_AI_LOG_LEVEL` must not take a
# router's logging down at boot. The strict door is the write: `validate_log_level` refuses it (#781).
FALLBACK_LEVEL = "INFO"


def _valid_level(level: Any) -> str:
    """The level's canonical name, or "" when the word is not one Python recognises."""
    name = str(level or "").strip().upper()
    return name if name in LEVEL_NAMES else ""


def apply_log_level(level: str | None = None) -> str:
    """Move the whole logging stack to one level, now (#781).

    The Settings page has a `log_level` control and the settings reference promised a saved level
    "applies to newly written log lines"; neither half of that was true until now. Two separate
    defects hid it, and both had to go:

    * this used to be `logging.basicConfig(level=…)`, and `basicConfig` is a **no-op once any
      handler exists** — under uvicorn one always does, because uvicorn configures logging before
      the lifespan runs. The level argument was thrown away in every real deployment.
    * structlog's bound logger carries its **own** filter level, fixed when `structlog.configure`
      runs, and a write to the `log_level` setting never re-ran either call. So after
      `PUT {"log_level": "DEBUG"}` the settings API reported DEBUG and every DEBUG line still
      printed nothing.

    One `setLevel` on the root logger is enough for the routing and proxy code because structlog's
    `ProcessorFormatter` (which is what uvicorn's handler here uses) passes every record through, and
    uvicorn's own `uvicorn`/`uvicorn.error`/`uvicorn.access` loggers have no level of their own and
    inherit from the root.

    An unknown word falls back to `FALLBACK_LEVEL`, which is the same fallback the old
    `getattr(..., INFO)` had, kept deliberately because this path also runs at startup and at reset
    against an **environment** value that no write door validated. Writes are the strict door now:
    `_coerce` refuses an unknown level (#781), so the fallback here exists only to keep a bad
    `BUNCHA_AI_LOG_LEVEL` from taking the router's logging down at boot.

    Pass `None` to move to whatever level the root logger already holds: that re-applies structlog's
    filter after some other caller changed the root level, and lets this double as a cheap idempotent
    re-pin. Returns the level now in force.
    """
    if level is None:
        # Ask the root logger what it holds; `logging.getLevelName` names a numeric level.
        resolved = logging.getLevelName(logging.getLogger().level)
        resolved = resolved if resolved in LEVEL_NAMES else FALLBACK_LEVEL
    else:
        resolved = _valid_level(level) or FALLBACK_LEVEL
    root = logging.getLogger()
    # Explicit, not via `basicConfig`: that call only sets the level when it also installs a
    # handler, and under uvicorn it installs none (see the docstring).
    root.setLevel(getattr(logging, resolved))
    # Re-pin #274's quiet third-party logger, and do it unconditionally: this function is now the
    # only place that sets levels after startup, and a DEBUG pass that left httpx at INFO would put
    # its full-URL request lines — userinfo and any query string — straight back into the log.
    for name in ("httpx", "httpx._client"):
        logging.getLogger(name).setLevel(logging.WARNING)
    # #269's operational log gets a floor only when the level is *below* INFO, so a deep-debug run
    # cannot take the per-request line away: uvicorn's `uvicorn.access` logger has no level of its
    # own and inherits from the root, which is exactly what this function now moves. At INFO it keeps
    # inheriting, as it always has; ERROR and CRITICAL still silence it, which is the same choice the
    # boot argument `uvicorn.run(log_level=…)` made before this function existed.
    access = logging.getLogger("uvicorn.access")
    access.setLevel(logging.INFO if getattr(logging, resolved) < logging.INFO else logging.NOTSET)
    _configure_structlog(resolved)
    return resolved


def configure_logging(level: str = "INFO") -> None:
    # Only when this call installs the handler: with uvicorn's handler already in place, `basicConfig`
    # would add a second stdout stream and double every line (#781 measures the level half of this
    # same call — `basicConfig` ignored the level it was handed because it never got that far).
    if not logging.getLogger().handlers:
        logging.basicConfig(format="%(message)s", stream=sys.stdout)
    apply_log_level(level)


def _configure_structlog(level: str) -> None:
    processors = [
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
        _drop_color_and_timestamper,
    ]
    # #685: the OTel export sits inside the chain rather than on a stdlib handler, because this build's
    # structlog writes through `PrintLoggerFactory` — it never reaches `logging`'s handler tree at all, so
    # a `logging.Handler` on the root logger would see the router's events never. Being in the chain is
    # also what survives `apply_log_level()` re-running `structlog.configure`.
    if _otel_log_processor is not None:
        processors.append(_otel_export_processor)
    processors.append(structlog.processors.JSONRenderer())
    structlog.configure(
        processors=processors,
        wrapper_class=structlog.make_filtering_bound_logger(
            getattr(logging, _valid_level(level) or "INFO")
        ),
        # Loggers re-read this configuration on each use (#781). With the previous `True`, the first
        # `log.info(...)` froze a module's processor chain *and its filter level* into that handle, so
        # a level change reached only loggers created afterwards — which is why a dozen modules fetch
        # `get_logger()` per call to stay readable to `capture_logs()`, and why `log_level` could not
        # have been made to work for the modules that hold a handle at module level. Measured cost of
        # the change: 13.0 µs against 10.7 µs per JSON line (1.2x, 20 000 lines, structlog 26.1) —
        # a couple of microseconds on the handful of requests that log, in exchange for the one
        # behaviour every operator assumes.
        cache_logger_on_first_use=False,
    )


def get_logger(name: str | None = None):
    return structlog.get_logger(name)
