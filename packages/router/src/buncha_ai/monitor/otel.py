"""OpenTelemetry export (#685, ruled option C 2026-12-20): logs, metrics and traces to an OTLP endpoint.

The maintainer's ruling named the surface and its shape: *"The OpenTelemetry export surface is what gets
built… the deployment guides say how to configure it (endpoint, protocol, exporter settings — exact shape
to the build, **following OTEL convention**)"*, and it kept the diagnostics export (#408) beside this as
the ad-hoc hand-off rather than replacing it. So everything configurable here is the standard ``OTEL_*``
environment variables plus one of this repo's own (`BUNCHA_AI_OTEL_LOG_LEVEL`, below), and the router
installs a real SDK pipeline **only when an operator has pointed one at something**.

**Inert unless configured, and that is a load-bearing property, not politeness.** `serve()` is a console
entry point (`uvicorn.run("buncha_ai.main:app", …)`), so the zero-code route — wrapping the launch in
`opentelemetry-instrument` — would change how every deployment starts, and a wrapper is not something a
Compose or Coolify deployment adopts per service. Installing the SDK from inside the app means
`docker run` keeps working unchanged, and it means the code has to know how to say no: a batch processor
with nowhere to send spawns a worker thread and starts logging export failures, and this module is
imported by every test process on this machine as well as by every fleet. `configured()` is the gate, and
it reads only the OTLP variables that would actually reach an endpoint. Nothing here imports the SDK until
that gate passes, so an unconfigured deployment pays one `os.environ` scan and no imports.

**The log signal is the router's own integration, and it has to be.** Two facts about this repo's logging
make the standard recipes wrong here. First, `logging_config.py` configures structlog with the default
`PrintLoggerFactory`, so the router's events **never reach `logging`'s handler tree** — a
`logging.Handler` on the root logger, which is exactly what upstream's (now removed) `LoggingHandler` and
the contrib `opentelemetry-instrumentation-logging` package attach to, would export none of them. Second,
the events that matter are written with keyword arguments — `log.info("warm_wait_shadow", key_id=…,
server=…)` — and a generic bridge renders them into one flat string. So the log export is a structlog
**processor** (`logging_config._otel_export_processor`), installed into the chain and rebuilt whenever
`apply_log_level()` re-runs `structlog.configure()`, and it exports the kwargs as OTel **attributes** so a
backend can filter on `server` and `model` instead of grepping a line. The consequence written down rather
than left implied: uvicorn's access log is not exported, because it never enters this chain — which is
also the privacy-preserving answer, since that line carries the request path and query string that
`logging_config.redact_url` deliberately strips everywhere else (#274).

**What is never exported, and how that is guaranteed rather than promised.** The router's contract is that
it does not read request bodies (§7: one `_read_body` per `/v1` request, bounded by
`max_request_body_bytes` at 64 MiB), so no span or metric may materialise one either. The FastAPI/ASGI
instrumentor builds server spans and request-duration metrics from the ASGI scope — method, route, status —
and is given the health endpoints excluded so a probe flood is not a span flood. Header attributes are a
separate standard opt-in the operator sets (`…_CAPTURE_HEADERS_SERVER_REQUEST`), and the instrumentation's
own sanitize default is *nothing*, so `instrument()` always passes `REDACTED_HEADERS` merged with whatever
the operator named — capture on with `.*` must not be able to put a caller's `sk-lr-…` into a span (#274).
Bodies and credentials are checked for explicitly in `tests/test_otel_export.py`, including a real proxied
completion carrying a prompt and a request made with header capture switched on.

**One privacy default that is this repo's, not the spec's.** `BUNCHA_AI_OTEL_LOG_LEVEL` (default
`WARNING`) sets the processor's floor. The router logs at INFO continuously — routing decisions, warmth
changes, health transitions — so shipping every line of a busy fleet to the operator's collector at
request rate is a decision an operator should make deliberately rather than inherit. `none` turns the log
signal off and leaves traces and metrics running. The other two signals keep the spec's defaults
(`parentbased_always_on`, OTLP over HTTP, the standard batch intervals) and are tuned with the standard
variables. One of those variables cannot be honoured, so it is answered rather than ignored: only the
`otlp-proto-http` exporters are installed, and `OTEL_EXPORTER_OTLP_PROTOCOL=grpc` logs
`otel_otlp_protocol_unsupported` naming the variable instead of exporting over HTTP while the collector
waits for gRPC.
"""
from __future__ import annotations

import os
import time
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any, Protocol

from ..logging_config import REDACTED_HEADERS, get_logger

if TYPE_CHECKING:
    # Types only: this module's contract is that an unconfigured router imports no OpenTelemetry at
    # runtime, so every real import lives inside the functions that run after the endpoint gate passes.
    from opentelemetry.sdk.logs import LoggerProvider
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.sampling import Sampler

# The only variables that count as "an operator pointed this at something": the OTLP endpoint, in its
# signal-specific or shared form. `OTEL_TRACES_EXPORTER=console` alone is deliberately *not* a reason to
# install anything — without an endpoint the default `otlp` exporters have nowhere to go, and a
# console-only run is a debugging session rather than a deployment.
_ENDPOINT_VARS = (
    "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
    "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
    "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
    "OTEL_EXPORTER_OTLP_ENDPOINT",
)

# This repo's only knob (#685). It lives in deployment.md's "Names that look like settings but are not"
# because, like the entrypoint's `BUNCHA_AI_RUN_MIGRATIONS`, it is read by something other than `Settings`
# — and boot-only: the floor is fixed when the pipeline is built, and no write door changes it.
LOG_LEVEL_ENV = "BUNCHA_AI_OTEL_LOG_LEVEL"

# The health endpoints (#13): probes ask at a rate that would dominate a backend's span index for no
# operational value. An operator who wants them traced sets the standard per-instrumentation variable
# (`OTEL_PYTHON_FASTAPI_EXCLUDED_URLS`), which `instrument()` consults *instead of* this default rather
# than merging with it. Matched as a regex `search` by `opentelemetry.util.http.ExcludeList`.
DEFAULT_EXCLUDED_URLS = "/healthz|/readyz"

# structlog's own fields in the event dict, which are the record's metadata rather than its content:
# `event` becomes the log record's body, and `level`/`timestamp` become the record's severity and time.
_STRUCTLOG_META_KEYS = frozenset({"event", "level", "timestamp", "_", "_color", "logger", "render_stood"})

# Only what OTel attributes can hold. The SDK drops bad entries with a warning; filtering here keeps a
# `dict` in a log kwarg (a `warmth_invalidated` line carries one) from becoming a warning per line.
_SCALAR_TYPES = (str, bool, int, float)

_installed = False
class _Shutdatable(Protocol):
    """The one thing `shutdown()` needs from each provider it installed.

    The three provider classes share no base worth naming and everything else about them, so the list
    this module keeps is typed by the single call teardown makes.
    """

    def shutdown(self) -> None: ...


# Providers this process installed, in install order, so `shutdown()` can reach them: the OTel globals are
# proxies this code cannot walk back to the objects it built.
_providers: list[_Shutdatable] = []


def configured() -> bool:
    """True when an operator has pointed the OTLP exporters at an endpoint worth installing them for."""
    return any(os.environ.get(name, "").strip() for name in _ENDPOINT_VARS)


def installed() -> bool:
    """True once this process has installed an OTel pipeline (#685)."""
    return _installed


#: The exporter names this build understands for the three `OTEL_*_EXPORTER` variables. Anything else is
#: a typo, and the spec's answer to a typo is its default, not an invention.
SIGNAL_CHOICES = ("otlp", "console", "none")


def _signal_choice(name: str) -> str:
    """`otlp` unless the standard variable says otherwise.

    The spec default for all three signals is `otlp`; `none` turns one signal off and `console` sends it
    to stdout. An unrecognised word is a typo in a variable nobody can see at runtime, so it is named in a
    warning and falls back to the spec default.

    It is not passed through, and the reason is what this function's caller looks like: `setup_opentelemetry`
    asks `!= "none"` then `== "otlp"`, so an unknown word would land on the `console` branch and fill
    stdout with spans. That is worse than the silent-off it would replace — an operator debugging missing
    traces gets a wall of text instead of a line naming the variable they mistyped.
    """
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return "otlp"
    if raw not in SIGNAL_CHOICES:
        get_logger("otel").warning(
            "otel_exporter_unrecognised", variable=name, value=raw, fallback="otlp",
        )
        return "otlp"
    return raw


def _log_level_choice() -> str:
    """The log processor's floor: `warning` unless the operator moves it, or `none` to drop the signal."""
    return os.environ.get(LOG_LEVEL_ENV, "").strip().lower() or "warning"


# OTLP has two transports and this build ships one: the exporters here are the `otlp-proto-http` ones, so
# a `…_PROTOCOL=grpc` setting cannot be honoured — the gRPC exporters would be a second dependency tree
# (and a second port) for no gain on a router whose collector is almost always on the same host.
OTLP_PROTOCOL = "http/protobuf"
_PROTOCOL_VARS = (
    "OTEL_EXPORTER_OTLP_PROTOCOL",
    "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL",
    "OTEL_EXPORTER_OTLP_METRICS_PROTOCOL",
    "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL",
)


def _unsupported_protocols() -> list[tuple[str, str]]:
    """The protocol settings this build cannot honour, as `(variable, value)` pairs.

    Named in the log rather than ignored: an operator whose collector expects gRPC sees one line saying so
    instead of an hour of debugging why nothing arrives. Everything else under `OTEL_EXPORTER_OTLP_*` —
    endpoint, headers, timeout, certificate — is read by the exporters themselves and needs no mention here.
    """
    return [
        (name, value)
        for name in _PROTOCOL_VARS
        if (value := os.environ.get(name, "").strip()) and value != OTLP_PROTOCOL
    ]


def _resource_attributes() -> dict[str, str]:
    """The service identity, following `OTEL_SERVICE_NAME` precedence over the resource attributes.

    `Resource.create({"service.name": …})` does *not* honour that order — the passed mapping wins over
    `OTEL_SERVICE_NAME`, the reverse of what the spec states ("If `service.name` is also provided in
    `OTEL_RESOURCE_ATTRIBUTES`, then `OTEL_SERVICE_NAME` takes precedence"). Measured on this build, so
    the precedence is applied here rather than assumed of the SDK. Without any of it, every signal from
    this router would arrive labelled `unknown_service:python`.
    """
    service_name = os.environ.get("OTEL_SERVICE_NAME", "").strip()
    if service_name:
        return {"service.name": service_name}
    for chunk in os.environ.get("OTEL_RESOURCE_ATTRIBUTES", "").split(","):
        key, _, value = chunk.partition("=")
        if key.strip() == "service.name" and value.strip():
            return {}  # named in the attributes string; let the SDK's own parse of it stand
    return {"service.name": "buncha-ai"}


def _severity_for(name: str) -> Any:
    """A level word — either this repo's lower-case one or `logging`'s upper-case one — as an OTLP
    severity number, or `None` when the word is not one either scale recognises.

    The OTLP scale has four slots per name and this reports the base one, which is what a backend groups
    by. Note the two scales are **not** interchangeable: OTLP's `WARN` is 13 while `logging.WARNING` is
    30, so a floor comparison must convert both sides here rather than comparing a record's severity with
    a logging level number (measured on this build, and the first version of this function got it wrong).
    """
    from opentelemetry.logs import SeverityNumber as S

    return {
        "debug": S.DEBUG,
        "info": S.INFO,
        "warning": S.WARN,
        "error": S.ERROR,
        "critical": S.FATAL,
    }.get(str(name).lower())


def _attributes_from(event_dict: Mapping[str, Any]) -> dict[str, Any]:
    """The routing kwargs structlog was given, as OTel attributes (#685)."""
    attributes: dict[str, Any] = {}
    for key, value in event_dict.items():
        if key in _STRUCTLOG_META_KEYS or key.startswith("_"):
            continue
        if isinstance(value, _SCALAR_TYPES):
            attributes[str(key)] = value
    return attributes


def _make_log_processor(logger_provider: LoggerProvider, floor_name: str) -> Callable[[Mapping[str, Any]], None]:
    """The callable `logging_config._otel_export_processor` runs on every event when this is installed.

    A closure over the provider and the converted floor rather than module state read per line: the chain
    is rebuilt by `apply_log_level()`, and a rebuild must pick up exactly the pipeline that is running, not
    a global that some other code path may have changed. The floor is converted once, at build time,
    because the OTLP and `logging` scales are different numbers (see `_severity_for`).
    """
    otel_logger = logger_provider.get_logger("buncha_ai")
    floor = _severity_for(floor_name)
    if floor is None:
        floor = _severity_for("warning")
    from opentelemetry.logs import LogRecord

    def export(event_dict: Mapping[str, Any]) -> None:
        level_text = str(event_dict.get("level", ""))
        severity = _severity_for(level_text)
        if severity is None or severity < floor:
            # `severity is None` covers an invented level word; `severity < floor` is the ordinary case —
            # the router's INFO lines when the operator left the floor at WARNING. Skipping here costs one
            # dict lookup and one integer compare on the common path, which is the whole budget this
            # signal may spend on a line the operator never asked for.
            return
        body = event_dict.get("event")
        attributes = _attributes_from(event_dict)
        otel_logger.emit(
            LogRecord(
                timestamp=time.time_ns(),
                severity_number=severity,
                severity_text=level_text.upper() or None,
                body=body if isinstance(body, str) else str(body),
                attributes=attributes or None,
            )
        )

    return export


def _sampler() -> tuple[Sampler, str]:
    """The sampler the standard variables describe, and its normalised name (#685).

    The spec's sampler set, read the spec's way: `parentbased_always_on` is the default, only the ratio
    samplers take an argument, and an unknown name falls back to the default with one warning — a
    deployment whose sampler name is a typo should still produce traces rather than none. Extracted from
    `setup_opentelemetry()` so the fallback is testable without reaching the OTel globals, which are
    once-per-process.
    """
    from opentelemetry.sdk.trace.sampling import ALWAYS_OFF, ALWAYS_ON, ParentBased, TraceIdRatioBased

    log = get_logger("otel")
    name = os.environ.get("OTEL_TRACES_SAMPLER", "").strip().lower() or "parentbased_always_on"
    if name in {"traceidratio", "parentbased_traceidratio"}:
        raw_ratio = os.environ.get("OTEL_TRACES_SAMPLER_ARG", "").strip()
        try:
            ratio = float(raw_ratio) if raw_ratio else 1.0
        except ValueError:
            log.warning("otel_sampler_arg_unreadable", sampler=name, value=raw_ratio)
            ratio = 1.0
        base: Sampler = TraceIdRatioBased(ratio)
        return (ParentBased(base) if name.startswith("parentbased") else base), name
    if name in {"always_on", "always_off", "parentbased_always_on", "parentbased_always_off"}:
        base = ALWAYS_ON if name.endswith("always_on") else ALWAYS_OFF
        return (ParentBased(base) if name.startswith("parentbased") else base), name
    log.warning("otel_sampler_unknown", sampler=name)
    return ParentBased(ALWAYS_ON), "parentbased_always_on"


def setup_opentelemetry() -> bool:
    """Install the OTel SDK pipeline. Returns whether it installed, so callers can log the difference.

    Called from `create_app()`, **before** the FastAPI instrumentor is attached: `instrument_app` resolves
    the global tracer and meter providers the moment it is attached, and a no-op provider captured there
    is a permanently blind instrumentor — `set_tracer_provider` afterwards would not reach the tracer it
    already holds. That ordering is the whole reason this is a call from the app factory rather than from
    the lifespan, and it belongs beside the other deliberate import-time work in `create_app()`.

    Global state is the point and also the hazard: the OTel globals survive an app rebuild, which is why
    `installed()` exists, why exporters are built once, and why a test that reaches real providers either
    keeps `configured()` false or names its own in-memory exporters.
    """
    global _installed  # one process, one pipeline; `installed()` reports it
    if _installed:
        return True
    if not configured():
        return False

    from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter
    from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.logs import set_logger_provider
    from opentelemetry.metrics import set_meter_provider
    from opentelemetry.sdk.logs import LoggerProvider
    from opentelemetry.sdk.logs.export import BatchLogRecordProcessor, ConsoleLogRecordExporter
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import (
        ConsoleMetricExporter,
        PeriodicExportingMetricReader,
    )
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter
    from opentelemetry.trace import set_tracer_provider

    from .. import logging_config

    log = get_logger("otel")
    for variable, value in _unsupported_protocols():
        log.warning("otel_otlp_protocol_unsupported", variable=variable, value=value, used=OTLP_PROTOCOL)
    resource = Resource.create(_resource_attributes())
    trace_choice = _signal_choice("OTEL_TRACES_EXPORTER")
    metric_choice = _signal_choice("OTEL_METRICS_EXPORTER")
    log_choice = _signal_choice("OTEL_LOGS_EXPORTER")
    log_level_text = _log_level_choice()

    sampler, sampler_name = _sampler()

    if trace_choice != "none":
        tracer_provider = TracerProvider(sampler=sampler, resource=resource)
        tracer_provider.add_span_processor(
            BatchSpanProcessor(OTLPSpanExporter() if trace_choice == "otlp" else ConsoleSpanExporter())
        )
        set_tracer_provider(tracer_provider)
        _providers.append(tracer_provider)

    if metric_choice != "none":
        # One reader: the instrumentor's request-duration histogram is the metric this build produces, and
        # a second reader would double the OTLP traffic for the same numbers.
        meter_provider = MeterProvider(
            metric_readers=[PeriodicExportingMetricReader(
                OTLPMetricExporter() if metric_choice == "otlp" else ConsoleMetricExporter()
            )],
            resource=resource,
        )
        set_meter_provider(meter_provider)
        _providers.append(meter_provider)

    log_signal = "off"
    if log_choice != "none" and log_level_text != "none":
        floor_name = log_level_text.upper()
        if _severity_for(floor_name) is None:
            log.warning("otel_log_level_unknown", value=log_level_text, fallback="WARNING")
            floor_name = "WARNING"
        logger_provider = LoggerProvider(resource=resource)
        logger_provider.add_log_record_processor(
            BatchLogRecordProcessor(OTLPLogExporter() if log_choice == "otlp" else ConsoleLogRecordExporter())
        )
        set_logger_provider(logger_provider)
        _providers.append(logger_provider)
        # The processor slot lives in `logging_config` because that module's `_configure_structlog()` owns
        # the processor chain and re-runs on every `apply_log_level()`; filling the slot here and letting
        # the chain be rebuilt keeps the export alive across a runtime log-level change (#781).
        logging_config._otel_log_processor = _make_log_processor(logger_provider, floor_name)
        logging_config.apply_log_level()  # rebuild the chain so the new processor is in it
        log_signal = f"{log_choice}/{floor_name}"

    _installed = True
    # Exporters are constructed with no arguments on purpose: they read `OTEL_EXPORTER_OTLP_*` themselves,
    # which is what makes this "configuration following OTEL convention" rather than a dialect of it.
    log.info(
        "otel_pipeline_installed",
        traces=trace_choice,
        metrics=metric_choice,
        logs=log_signal,
        sampler=sampler_name,
        service=resource.attributes.get("service.name"),
        excluded_urls=os.environ.get("OTEL_PYTHON_FASTAPI_EXCLUDED_URLS") or DEFAULT_EXCLUDED_URLS,
    )
    return True


# Header capture is a standard opt-in an operator turns on with
# `OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_REQUEST` — by *environment*, not by anything this module
# passes — and the instrumentation's own sanitize default is nothing. So this repo's redaction set is
# merged into whatever the operator named rather than replacing it: turning on header capture must not be
# able to put `sk-lr-…` into a span attribute (#274's list, the same one `redact_headers` uses).
SANITIZE_ENV = "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SANITIZE_FIELDS"


def _sanitize_fields() -> list[str]:
    """The header names to redact if an operator turns on header capture — always including the
    credentials this repo already refuses to log."""
    named = {part.strip() for part in os.environ.get(SANITIZE_ENV, "").split(",") if part.strip()}
    return sorted(named | set(REDACTED_HEADERS))


def instrument(
    app: object,
    tracer_provider: TracerProvider | None = None,
    meter_provider: MeterProvider | None = None,
) -> None:
    """Attach the FastAPI/ASGI instrumentor (#685) — server spans and request-duration metrics only.

    Called from `create_app()` after `setup_opentelemetry()`. The health-endpoint exclusion is replaced
    wholesale by `OTEL_PYTHON_FASTAPI_EXCLUDED_URLS` rather than merged, so an operator who sets it is not
    left with a default they cannot remove.

    The two provider arguments exist so the tests can run *this* function — the wiring, exclusion and all —
    against in-memory sinks instead of the process-wide providers. Passing nothing, as `create_app()` does,
    makes the instrumentor use the globals, which is the deployment path.
    """
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

    FastAPIInstrumentor.instrument_app(
        app,
        excluded_urls=os.environ.get("OTEL_PYTHON_FASTAPI_EXCLUDED_URLS") or DEFAULT_EXCLUDED_URLS,
        http_capture_headers_sanitize_fields=_sanitize_fields(),
        tracer_provider=tracer_provider,
        meter_provider=meter_provider,
    )


def uninstrument(app: object) -> None:
    """Detach the instrumentor from one app (for tests that rebuild an app under instrumentation)."""
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

    FastAPIInstrumentor.uninstrument_app(app)


def shutdown() -> None:
    """Flush and stop the exporters this process installed (#685).

    Called from the lifespan's teardown. A batch span processor holds finished spans for up to its
    schedule delay and a periodic metric reader holds a window, so a shutdown that skips this drops the
    last few seconds of a deployment's telemetry — the part most likely to contain the failure the
    operator was looking for. Providers built elsewhere (a test's in-memory pipeline) are not reached, and
    the log processor is pulled out of the structlog chain before it is restarted, so a shutdown leaves no
    half-live export behind.
    """
    global _installed  # mirrors `setup_opentelemetry`
    from .. import logging_config

    logging_config._otel_log_processor = None  # the slot `setup` filled
    for provider in list(_providers):
        try:
            provider.shutdown()
        except Exception:  # telemetry shutdown must not decide whether the router stops
            get_logger("otel").warning("otel_provider_shutdown_failed", exc_info=True)
    _providers.clear()
    if _installed:
        logging_config.apply_log_level()  # rebuild the chain without the processor
    _installed = False
