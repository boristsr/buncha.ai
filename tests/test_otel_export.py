"""#685 (ruled option C 2026-12-20): OpenTelemetry export of logs, metrics and traces.

The ruling's acceptance is *"the router can export logs/metrics/traces via OTEL, and the deployment guides
document the configuration"*, and its shape constraint is *"following OTEL convention"* — so what these
tests pin is that the standard variables are the whole surface, that the pipeline is **inert until one is
set**, and that the three signals carry what they should and nothing they should not.

Three of those are load-bearing beyond this ticket:

* **Inertia.** `create_app()` runs at import — in every test process on this machine as well as in every
  deployment — and a batch processor with nowhere to send spawns a worker thread that starts complaining
  about an endpoint. The gate is `monitor/otel.configured()`; without it the whole suite would be noisy
  and slower, and an unconfigured deployment would pay threads for telemetry it never asked for.
* **No bodies.** §7's contract is that the router does not read request bodies; a span attribute holding a
  prompt would break it in a place no `max_request_body_bytes` check reaches. One test sends a distinctive
  prompt through the real `/v1` path and asserts the word appears nowhere in the captured spans — the
  instrumentor is trusted, this repo's wiring of it is not.
* **The structlog chain is shared.** The log export is a processor in the chain that
  `apply_log_level()` rebuilds (#781), so a fixture that installs one must remove it again, or every later
  test's log lines carry an export attempt against a dead provider.

`setup_opentelemetry()` writes the OTel global providers, which are once-per-process, so the install path
is exercised in exactly one test here (`test_the_install_path_...`) with `console` exporters pointed at an
unroutable port — proving the choice plumbing and the shutdown flush without a listening socket. Everything
else reaches a pipeline through providers it constructs itself and hands to the instrumentor explicitly.
"""
from __future__ import annotations

import logging
from collections.abc import Callable, Iterator

import pytest
from fastapi.testclient import TestClient

from buncha_ai import logging_config
from buncha_ai.main import create_app
from buncha_ai.monitor import otel

# A word no router code writes and no fixture uses, so finding it in a span is unambiguous.
SENTINEL_PROMPT = "zzplumbline-quixotery"

# Every standard variable the module reads, cleared first so a developer's own shell environment cannot
# turn the export on inside the suite. `conftest.py` disables the `.env` file for the same reason.
_OTEL_VARS = (
    "OTEL_EXPORTER_OTLP_ENDPOINT",
    "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
    "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
    "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
    "OTEL_EXPORTER_OTLP_PROTOCOL",
    "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL",
    "OTEL_EXPORTER_OTLP_METRICS_PROTOCOL",
    "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL",
    "OTEL_TRACES_EXPORTER",
    "OTEL_METRICS_EXPORTER",
    "OTEL_LOGS_EXPORTER",
    "OTEL_TRACES_SAMPLER",
    "OTEL_TRACES_SAMPLER_ARG",
    "OTEL_SERVICE_NAME",
    "OTEL_RESOURCE_ATTRIBUTES",
    "OTEL_PYTHON_FASTAPI_EXCLUDED_URLS",
    "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_REQUEST",
    "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_RESPONSE",
    otel.SANITIZE_ENV,
    otel.LOG_LEVEL_ENV,
)


@pytest.fixture(autouse=True)
def clean_otel_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unconfigured process by default: the export must be opt-in in the suite as in a deployment."""
    for name in _OTEL_VARS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture()
def log_lines() -> Iterator[list[dict]]:
    """Collect every event dict the chain would export, without an OTel pipeline.

    `_otel_log_processor` is the seam `setup_opentelemetry()` fills, so a list bound to it sees exactly the
    events the real exporter would see — which is what lets the sampler fallback warnings be asserted
    instead of asserted-about.
    """
    seen: list[dict] = []
    logging_config._otel_log_processor = seen.append
    logging_config.apply_log_level()
    yield seen
    logging_config._otel_log_processor = None
    logging_config.apply_log_level()


@pytest.fixture()
def memory_logs() -> Iterator[dict[str, Callable[..., object]]]:
    """An OTel log pipeline on in-memory sinks, installed into the structlog chain, and torn down.

    The sink is drained by `force_flush` rather than by the batch delay, so the only clock this waits on is
    zero. `install()` also drops the *stdlib* floor to DEBUG so the only thing filtering a line here is the
    OTel floor this repo owns; the previous level is restored on teardown, along with an empty processor
    slot, so nothing leaks into the next test.
    """
    from opentelemetry.sdk.logs import LoggerProvider
    from opentelemetry.sdk.logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor

    exporter = InMemoryLogRecordExporter()
    provider = LoggerProvider()
    provider.add_log_record_processor(SimpleLogRecordProcessor(exporter))
    previous_level = logging.getLevelName(logging.getLogger().level)

    def install(floor_name: str = "WARNING") -> None:
        logging_config._otel_log_processor = otel._make_log_processor(provider, floor_name)
        logging_config.apply_log_level("DEBUG")

    def records() -> list:
        provider.force_flush()
        return [item.log_record for item in exporter.get_finished_logs()]

    yield {"install": install, "records": records}

    logging_config._otel_log_processor = None
    logging_config.apply_log_level(previous_level)
    provider.shutdown()


@pytest.fixture()
def instrumented_app(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[dict[str, object]]:
    """The router app, instrumented onto in-memory span/metric sinks.

    Providers are constructed here rather than installed globally, which is the only honest way to collect
    spans inside a suite that shares one process. The metric sink is an `InMemoryMetricReader` because the
    request-duration histogram is only complete once collected, and collection is what this reader does.

    An indirect parametrisation sets extra environment variables before the instrumentor is attached,
    because the one feature whose effect has to be *seen* in the spans — header capture — is configured by
    the environment rather than by any argument this repo passes.
    """
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    for name, value in getattr(request, "param", {}):
        monkeypatch.setenv(name, value)

    span_exporter = InMemorySpanExporter()
    tracer_provider = TracerProvider()
    tracer_provider.add_span_processor(SimpleSpanProcessor(span_exporter))
    metric_reader = InMemoryMetricReader()
    meter_provider = MeterProvider(metric_readers=[metric_reader])

    app = create_app()
    # Through `otel.instrument` rather than the instrumentor directly: the exclusion default this repo
    # chose is part of what the tests below assert, and it only reaches the ASGI middleware from here.
    otel.instrument(app, tracer_provider=tracer_provider, meter_provider=meter_provider)

    def spans() -> list:
        tracer_provider.force_flush()
        return list(span_exporter.get_finished_spans())

    def metric_names() -> set[str]:
        data = metric_reader.get_metrics_data()
        names: set[str] = set()
        for resource_metrics in (data.resource_metrics or ()):
            for scope_metrics in (resource_metrics.scope_metrics or ()):
                for metric in (scope_metrics.metrics or ()):
                    names.add(metric.name)
        return names

    yield {"app": app, "spans": spans, "metric_names": metric_names, "client": TestClient(app)}

    otel.uninstrument(app)
    tracer_provider.shutdown()
    meter_provider.shutdown()


def test_the_router_boots_with_no_otel_pipeline_at_all() -> None:
    """Inert by default: no endpoint set, so nothing is installed, instrumented, or added to logging."""
    handlers_before = list(logging.getLogger().handlers)
    assert otel.configured() is False
    assert otel.setup_opentelemetry() is False
    assert otel.installed() is False
    app = create_app()
    assert getattr(app, "_is_instrumented_by_opentelemetry", False) is False, (
        "an unconfigured router attached the instrumentor, so every deployment pays for telemetry nobody "
        "configured and every test process pays a batch processor's threads"
    )
    assert list(logging.getLogger().handlers) == handlers_before


@pytest.mark.parametrize(
    "variable",
    [
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
        "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
    ],
)
def test_any_otlp_endpoint_switches_the_export_on(monkeypatch: pytest.MonkeyPatch, variable: str) -> None:
    """Signal-specific endpoints count as configuration too: an operator who points one signal at a
    collector expects that signal to export, and a gate that read only the shared name would drop it."""
    monkeypatch.setenv(variable, "http://127.0.0.1:4318")
    assert otel.configured() is True


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({}, "otlp"),
        ({"OTEL_TRACES_EXPORTER": "none"}, "none"),
        ({"OTEL_TRACES_EXPORTER": " console "}, "console"),
        # An unrecognised word is not a fourth exporter: it falls back to the spec default and says so,
        # because letting it through lands the install path on `console` and fills stdout with spans.
        ({"OTEL_TRACES_EXPORTER": "jaeger-pb"}, "otlp"),
        ({"OTEL_TRACES_EXPORTER": "otlp-http"}, "otlp"),
    ],
)
def test_the_signal_choice_follows_the_standard_variable(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str], expected: str
) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert otel._signal_choice("OTEL_TRACES_EXPORTER") == expected


def test_an_unrecognised_exporter_names_the_variable_it_was_read_from(
    monkeypatch: pytest.MonkeyPatch, log_lines: list[dict]
) -> None:
    """The fallback alone would be the same debugging experience one line later.

    All three signals share this reader, so the warning has to say *which* variable and *what* value, or
    an operator whose metrics vanished but whose logs arrived still has to diff the environment by hand.
    """
    monkeypatch.setenv("OTEL_METRICS_EXPORTER", "prometheus")
    assert otel._signal_choice("OTEL_METRICS_EXPORTER") == "otlp"
    told = [line for line in log_lines if line.get("event") == "otel_exporter_unrecognised"]
    assert len(told) == 1, told
    assert told[0]["variable"] == "OTEL_METRICS_EXPORTER"
    assert told[0]["value"] == "prometheus"
    assert told[0]["fallback"] == "otlp"


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({}, "warning"),  # this repo's privacy default, not the spec's
        ({otel.LOG_LEVEL_ENV: "INFO"}, "info"),
        ({otel.LOG_LEVEL_ENV: "none"}, "none"),
    ],
)
def test_the_log_floor_is_this_repos_own_knob(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str], expected: str
) -> None:
    """`BUNCHA_AI_OTEL_LOG_LEVEL` is the one variable here that the spec does not define (#685).

    The router logs at INFO continuously — routing decisions, warmth changes, health transitions — so an
    unbounded log exporter ships those to a third-party collector at request rate. The floor defaults to
    WARNING and the operator moves it deliberately.
    """
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert otel._log_level_choice() == expected


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({}, []),
        ({"OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf"}, []),
        ({"OTEL_EXPORTER_OTLP_PROTOCOL": "grpc"}, [("OTEL_EXPORTER_OTLP_PROTOCOL", "grpc")]),
        ({"OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": " http/json "},
         [("OTEL_EXPORTER_OTLP_TRACES_PROTOCOL", "http/json")]),
    ],
)
def test_a_protocol_this_build_cannot_honour_is_named(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str], expected: list
) -> None:
    """The exporters installed here are `otlp-proto-http`, so `grpc` is a setting that does nothing.

    Ignoring it silently is the failure this guards: the collector sees no traffic and the operator has no
    clue why. Everything else under `OTEL_EXPORTER_OTLP_*` (endpoint, headers, timeout, certificate) *is*
    honoured by those exporters, which is why only the protocol needs saying. The warning this returns is
    emitted by `setup_opentelemetry()`, asserted in the install-path test below.
    """
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert otel._unsupported_protocols() == expected


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({}, "buncha-ai"),
        ({"OTEL_SERVICE_NAME": "edge-router"}, "edge-router"),
        ({"OTEL_RESOURCE_ATTRIBUTES": "deployment.environment.name=lab"}, "buncha-ai"),
        # `service.name` inside the attributes string is honoured as-is: this build's `Resource.create`
        # lets an explicit mapping override it, the reverse of the spec's stated precedence, so the module
        # declines to pass one at all rather than win an argument with the SDK.
        ({"OTEL_RESOURCE_ATTRIBUTES": "service.name=from-attrs"}, None),
        ({"OTEL_SERVICE_NAME": "from-name", "OTEL_RESOURCE_ATTRIBUTES": "service.name=from-attrs"},
         "from-name"),
    ],
)
def test_the_service_name_follows_the_documented_precedence(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str], expected: str | None
) -> None:
    """Without this, every signal from this router arrives labelled `unknown_service:python`."""
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    attributes = otel._resource_attributes()
    if expected is None:
        assert attributes == {}, "an explicit service.name in OTEL_RESOURCE_ATTRIBUTES must not be overridden"
    else:
        assert attributes == {"service.name": expected}


@pytest.mark.parametrize(
    ("env", "sampled"),
    [
        ({}, True),  # `parentbased_always_on`
        ({"OTEL_TRACES_SAMPLER": "always_on"}, True),
        ({"OTEL_TRACES_SAMPLER": "always_off"}, False),
        ({"OTEL_TRACES_SAMPLER": "parentbased_always_off"}, False),
        ({"OTEL_TRACES_SAMPLER": "traceidratio", "OTEL_TRACES_SAMPLER_ARG": "0.0"}, False),
        ({"OTEL_TRACES_SAMPLER": "traceidratio", "OTEL_TRACES_SAMPLER_ARG": "1.0"}, True),
        ({"OTEL_TRACES_SAMPLER": "parentbased_traceidratio", "OTEL_TRACES_SAMPLER_ARG": "0.0"}, False),
        # A typo in the *name* falls back to the default: traces at full rate beat no traces.
        ({"OTEL_TRACES_SAMPLER": "datadog"}, True),
        # A typo in the *argument* falls back to the full rate for the same reason.
        ({"OTEL_TRACES_SAMPLER": "traceidratio", "OTEL_TRACES_SAMPLER_ARG": "half"}, True),
    ],
)
def test_the_sampler_follows_the_standard_variables(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str], sampled: bool
) -> None:
    """Checked by behaviour, not by poking at sampler internals: a provider built with the sampler this
    module returns must record, or not record, a root span accordingly."""
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    from opentelemetry.sdk.trace import TracerProvider

    sampler, name = otel._sampler()
    provider = TracerProvider(sampler=sampler)
    try:
        with provider.get_tracer("test").start_as_current_span("probe") as span:
            assert span.is_recording() is sampled, f"{name}: is_recording={span.is_recording()}"
    finally:
        provider.shutdown()


@pytest.mark.parametrize(
    ("env", "event"),
    [
        ({"OTEL_TRACES_SAMPLER": "datadog"}, "otel_sampler_unknown"),
        ({"OTEL_TRACES_SAMPLER": "traceidratio", "OTEL_TRACES_SAMPLER_ARG": "half"},
         "otel_sampler_arg_unreadable"),
    ],
)
def test_each_sampler_fallback_warns_once(
    monkeypatch: pytest.MonkeyPatch, log_lines: list[dict], env: dict[str, str], event: str
) -> None:
    """The fallback keeps the deployment exporting; the warning is the operator's notice that it did."""
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    otel._sampler()
    assert event in [line.get("event") for line in log_lines]


def test_the_health_endpoints_are_excluded_by_default() -> None:
    """`/healthz` and `/readyz` (#13 probes arrive at a rate that would dominate a span index). The
    match is a regex `search`, which is what `ExcludeList` does, so the guide's wording is checked here."""
    from opentelemetry.util.http import parse_excluded_urls

    default = parse_excluded_urls(otel.DEFAULT_EXCLUDED_URLS)
    assert default.url_disabled("/healthz") is True
    assert default.url_disabled("/readyz") is True
    assert default.url_disabled("/v1/chat/completions") is False


def test_the_exclusion_override_replaces_the_default_wholesale(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CapCapture
) -> None:
    """`OTEL_PYTHON_FASTAPI_EXCLUDED_URLS` is consulted *instead of* the default, not merged with it, so an
    operator who sets it is not left with a pair they cannot remove."""
    calls: list[dict] = []
    import opentelemetry.instrumentation.fastapi as fastapi_instr

    monkeypatch.setattr(
        fastapi_instr.FastAPIInstrumentor,
        "instrument_app",
        staticmethod(lambda app, **kwargs: calls.append(kwargs)),
    )
    otel.instrument(create_app())
    assert calls[0]["excluded_urls"] == otel.DEFAULT_EXCLUDED_URLS

    monkeypatch.setenv("OTEL_PYTHON_FASTAPI_EXCLUDED_URLS", "/readyz|/admin/.*")
    otel.instrument(create_app())
    assert calls[1]["excluded_urls"] == "/readyz|/admin/.*"
    assert "/healthz" not in calls[1]["excluded_urls"]
    del capsys


def test_a_warning_event_exports_with_its_fields_as_attributes(memory_logs: dict) -> None:
    """The routing kwargs structlog was given arrive as OTel attributes, not buried in one string (#685).

    This is the reason the log bridge is this repo's rather than the contrib package's: a backend must be
    able to filter on `server` and `model`.
    """
    memory_logs["install"]()
    logging_config.get_logger("proxy").warning(
        "warm_wait_shadow", key_id=7, model="deepseek-v3", server="box-anon", wait_ms=125.5, nobody={"a": 1}
    )
    records = memory_logs["records"]()
    found = [record for record in records if record.body == "warm_wait_shadow"]
    assert len(found) == 1, [record.body for record in records]
    record = found[0]
    assert record.severity_number is not None and record.severity_text == "WARNING"
    assert record.attributes["key_id"] == 7
    assert record.attributes["model"] == "deepseek-v3"
    assert record.attributes["server"] == "box-anon"
    assert record.attributes["wait_ms"] == 125.5
    # A dict value cannot be an OTel attribute; dropping it here is what keeps an SDK warning off every line.
    assert "nobody" not in record.attributes
    # structlog's own fields become the record's severity and time, never duplicate attributes.
    assert "level" not in record.attributes and "timestamp" not in record.attributes


def test_events_below_the_floor_do_not_export(memory_logs: dict) -> None:
    """The default floor is WARNING: the router's INFO chatter is not telemetry an operator asked for.

    The stdlib floor is dropped to DEBUG by the fixture, so an absent record here is the OTel floor at
    work rather than logging swallowing the line.
    """
    memory_logs["install"]()
    logging_config.get_logger("routing").info("warmth_invalidated", dropped_busy_episodes=0)
    logging_config.get_logger("routing").debug("candidate_score", score=0.1)
    assert [record.body for record in memory_logs["records"]()] == []


def test_the_floor_can_be_moved_down_to_info(memory_logs: dict) -> None:
    memory_logs["install"]("INFO")
    logging_config.get_logger("routing").info("warmth_invalidated", dropped_busy_episodes=3)
    bodies = [record.body for record in memory_logs["records"]()]
    assert bodies == ["warmth_invalidated"]
    assert [record.attributes["dropped_busy_episodes"] for record in memory_logs["records"]()] == [3]


def test_an_unrecognised_floor_falls_back_to_warning(memory_logs: dict) -> None:
    """A typo in the one variable the spec does not define must not read as "no logs at all"."""
    memory_logs["install"]("VERBOSE")
    logging_config.get_logger("routing").warning("still_exporting", marker="bad-floor-name")
    assert [record.body for record in memory_logs["records"]()] == ["still_exporting"]


def test_the_export_survives_a_runtime_log_level_change(memory_logs: dict) -> None:
    """#781 rebuilt the structlog chain on every `log_level` write; the OTel processor must be in the
    rebuilt chain, or a saved setting would silently switch log export off."""
    memory_logs["install"]()
    logging_config.apply_log_level("ERROR")
    logging_config.apply_log_level("DEBUG")
    logging_config.get_logger("routing").warning("still_exporting", marker="after-rebuild")
    assert "still_exporting" in [record.body for record in memory_logs["records"]()]

    import structlog

    names = [getattr(processor, "__name__", type(processor).__name__)
             for processor in structlog.get_config()["processors"]]
    assert "_otel_export_processor" in names


def test_nothing_exports_when_the_slot_is_clear(memory_logs: dict) -> None:
    """A router with no OTel pipeline writes its line and does nothing else: the processor slot is the
    only thing that makes the chain do extra work, and `shutdown()` clears it."""
    logging_config._otel_log_processor = None
    logging_config.apply_log_level("DEBUG")
    logging_config.get_logger("routing").warning("plain_line", server="box-anon")
    assert [record.body for record in memory_logs["records"]()] == []


def test_a_failing_export_does_not_take_the_log_line_down(
    log_lines: list[dict], capsys: pytest.CapCapture
) -> None:
    """Telemetry that cannot leave the process must not swallow the line, or the request behind it (#685).

    `log_lines` gives the fixture's collector, which is then replaced by something that raises — so the
    assertion is about the router's own stdout still carrying the line.
    """
    del log_lines

    def raiser(event_dict: dict) -> None:
        raise RuntimeError("collector unreachable")

    logging_config._otel_log_processor = raiser
    logging_config.apply_log_level("DEBUG")
    logging_config.get_logger("routing").warning("survives_the_export_failure", server="box-anon")
    out = capsys.readouterr().out
    assert "survives_the_export_failure" in out, out[-300:]
    assert '"server": "box-anon"' in out


@pytest.mark.parametrize(
    "instrumented_app", [[("OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_REQUEST", ".*")]], indirect=True
)
def test_a_credential_is_never_a_span_attribute_even_with_header_capture_on(
    instrumented_app: dict,
) -> None:
    """`OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_REQUEST=.*` is the operator's opt-in, and the
    instrumentation's own sanitize default is *nothing* — so a `/v1` request would put `sk-lr-…` in a span.

    The merge in `instrument()` is what prevents that, and it is checked by looking at the spans: the
    header must arrive redacted, which is also the proof the capture happened at all.
    """
    client: TestClient = instrumented_app["client"]  # type: ignore[assignment]
    canary = "sk-lr-zzplumbline-canary"
    assert client.get("/v1/models", headers={"Authorization": f"Bearer {canary}"}).status_code == 401

    spans = instrumented_app["spans"]()  # type: ignore[call-arg]
    captured = {
        name: value
        for span in spans
        for name, value in span.attributes.items()
        if "header" in name
    }
    assert captured, "no header attribute was captured, so the absence of the key would prove nothing"
    assert canary not in repr(captured), captured
    assert "[REDACTED]" in repr(captured), captured


def test_the_header_capture_always_covers_the_repos_own_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The redaction list passed to the instrumentor is this repo's (#274) plus whatever the operator
    named, never instead of it."""
    from buncha_ai.logging_config import REDACTED_HEADERS

    assert set(otel._sanitize_fields()) >= set(REDACTED_HEADERS)

    monkeypatch.setenv(otel.SANITIZE_ENV, "x-session-token, x-trace-id")
    merged = otel._sanitize_fields()
    assert {"x-session-token", "x-trace-id"} <= set(merged)
    assert set(merged) >= set(REDACTED_HEADERS)
    assert merged == sorted(merged)


def test_a_proxied_request_makes_a_server_span_with_route_and_status(instrumented_app: dict) -> None:
    """The span and metric half of the ruling: a backend sees the request, its route and its outcome, and
    the duration histogram a request-rate dashboard is built from."""
    client: TestClient = instrumented_app["client"]  # type: ignore[assignment]
    response = client.post("/v1/chat/completions", json={"model": "m", "messages": []})
    assert response.status_code == 401  # unauthenticated: the point is the span, not the completion

    names = [span.name for span in instrumented_app["spans"]()]  # type: ignore[call-arg]
    assert "POST /v1/chat/completions" in names, names
    assert "http.server.duration" in instrumented_app["metric_names"](), instrumented_app["metric_names"]


def test_the_health_probe_makes_no_span(instrumented_app: dict) -> None:
    """The default exclusion (#13): probes arrive at a rate that would dominate a span index."""
    client: TestClient = instrumented_app["client"]  # type: ignore[assignment]
    assert client.get("/healthz").status_code == 200
    assert client.get("/v1/models").status_code == 401
    names = [span.name for span in instrumented_app["spans"]()]  # type: ignore[call-arg]
    assert "GET /v1/models" in names, "the non-excluded request produced no span, so this proves nothing"
    assert not [name for name in names if "healthz" in name], names


def test_the_prompt_text_never_reaches_a_span(instrumented_app: dict) -> None:
    """§7's contract, enforced on the telemetry side: a body the router never reads must not appear in a
    span it emits. The instrumentor is configured not to read bodies; this is the proof that it does not."""
    client: TestClient = instrumented_app["client"]  # type: ignore[assignment]
    response = client.post(
        "/v1/chat/completions",
        json={"model": "m", "messages": [{"role": "user", "content": SENTINEL_PROMPT}]},
    )
    assert response.status_code == 401
    spans = instrumented_app["spans"]()  # type: ignore[call-arg]
    assert spans, "no span was captured, so the absence of the prompt would prove nothing"
    for span in spans:
        blob = repr(span.attributes) + repr([event.attributes for event in span.events])
        assert SENTINEL_PROMPT not in blob, f"{span.name} carried the prompt: {blob[:300]}"


def test_create_app_installs_the_pipeline_and_then_instruments_the_app(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The wiring in `create_app()`, which no in-memory pipeline can show: the order is the whole point.

    `instrument_app` resolves the providers it will use the moment it is attached, so an instrumentor
    attached before `setup_opentelemetry()` would hold the no-op provider forever and export nothing. The
    second half of the assertion is the inert path: with nothing installed, the middleware stack must stay
    untouched.
    """
    calls: list[str] = []
    monkeypatch.setattr(otel, "setup_opentelemetry", lambda: calls.append("setup") or True)
    monkeypatch.setattr(otel, "instrument", lambda app: calls.append("instrument"))
    create_app()
    assert calls == ["setup", "instrument"]

    calls.clear()
    monkeypatch.setattr(otel, "setup_opentelemetry", lambda: calls.append("setup") or False)
    create_app()
    assert calls == ["setup"], "an unconfigured router attached the instrumentor anyway"


def test_the_lifespan_teardown_stops_the_exporters(monkeypatch: pytest.MonkeyPatch) -> None:
    """`shutdown()` is called from the lifespan, so a deployment's last spans and metric window leave.

    A batch span processor holds finished spans for up to its schedule delay; nothing else in the
    graceful-shutdown path flushes them, and a container that exits without this loses exactly the seconds
    that most often hold the failure the operator was chasing.
    """
    calls: list[str] = []
    monkeypatch.setattr(otel, "shutdown", lambda: calls.append("shutdown"))
    with TestClient(create_app()):
        pass
    assert calls == ["shutdown"]


@pytest.mark.slow
def test_the_install_path_builds_a_real_pipeline_and_flushes_on_shutdown(
    monkeypatch: pytest.MonkeyPatch, log_lines: list[dict]
) -> None:
    """The one test that reaches the OTel globals, which are once-per-process (hence `slow`).

    `console` exporters plus an unroutable endpoint: this proves the whole install — providers set, log
    processor wired into the chain, the choice variables honoured, and `shutdown()` flushing what a batch
    processor still holds — without opening a socket. Telemetry that appears *after* `shutdown()` is the
    assertion that matters: a batch in flight at exit reaches its destination instead of dying with the
    interpreter.

    `sys.stdout` is *not* how this is read, though the first version tried it. `ConsoleSpanExporter` and
    `ConsoleLogRecordExporter` bind their stream as a **default argument**, so it is the stdout of whichever
    moment the SDK was first imported — in a full-file run, another test's capture object — and this test
    read an empty stream while the report showed the JSON had been written after all. So the exporters are
    built with a stream this test owns.
    """
    import io

    buffer = io.StringIO()
    import opentelemetry.sdk.logs.export as logs_export
    import opentelemetry.sdk.trace.export as trace_export

    for module, name in ((trace_export, "ConsoleSpanExporter"), (logs_export, "ConsoleLogRecordExporter")):
        original = getattr(module, name)
        # `_original` as a default argument, not a closure variable: the loop rebinds `original`, and both
        # lambdas would otherwise build the exporter from the last class seen.
        monkeypatch.setattr(module, name, lambda *args, _original=original, **kwargs: _original(out=buffer))
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:9/x")
    monkeypatch.setenv("OTEL_TRACES_EXPORTER", "console")
    monkeypatch.setenv("OTEL_METRICS_EXPORTER", "none")
    monkeypatch.setenv("OTEL_LOGS_EXPORTER", "console")
    monkeypatch.setenv(otel.LOG_LEVEL_ENV, "warning")
    monkeypatch.setenv("OTEL_SERVICE_NAME", "router-test-service")
    # A transport this build does not ship, set here so the install path itself is what proves the
    # operator gets told rather than silently exported over HTTP.
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_PROTOCOL", "grpc")

    assert otel.setup_opentelemetry() is True
    assert otel.installed() is True
    assert "otel_otlp_protocol_unsupported" in [line.get("event") for line in log_lines]
    assert logging_config._otel_log_processor is not None
    # Idempotent: an app rebuild must not install a second pipeline.
    assert otel.setup_opentelemetry() is True
    assert len(otel._providers) == 2, [type(p).__name__ for p in otel._providers]  # trace + log

    from opentelemetry.trace import get_tracer_provider

    assert type(get_tracer_provider()).__name__ == "TracerProvider"
    tracer = get_tracer_provider().get_tracer("test")
    with tracer.start_as_current_span("install-path-span"):
        logging_config.get_logger("routing").warning("install_path_event", server="box-anon")

    otel.shutdown()
    out = buffer.getvalue()
    # These three strings exist only in exported JSON: the router's own line renders `event`, never
    # `body`, and only the SDK writes a resource or an instrumentation scope.
    assert "install-path-span" in out, out[-400:]
    assert '"service.name": "router-test-service"' in out, "the resource identity did not reach the backend"
    assert '"body": "install_path_event"' in out, "the log record did not reach the backend"
    assert '"server": "box-anon"' in out, "the routing kwargs did not reach the record as attributes"
    assert '"server": "box-anon"' in out, "the routing kwargs did not reach the exported record as attributes"
    assert otel.installed() is False
    assert otel._providers == []
    assert logging_config._otel_log_processor is None
