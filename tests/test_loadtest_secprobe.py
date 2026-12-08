"""#195: the live security-probe mode of the load tool — its verdict logic, its report, its exit code.

The app-level guarantee ("no HTTP path serves `.env`") is pinned by `tests/test_env_probe_hardening.py`,
which plants a sentinel `.env` and searches every body. This file pins the *runner* that mode adds
(#195 comment 5303 chose it over three `curl` lines in the checklist), because the runner is what a
routine security pass (#105) or a live penetration run (#106) actually executes and what has to leave a
written result behind. Three contracts matter:

- **one path list** — the tool owns it and the pytest battery imports it, so the app assertion and the
  live run cannot drift apart;
- **verdicts, not status codes** — a 200 that carries a config file, a 404 that prints a traceback frame,
  a body where the router serves nothing, and a control path that stopped answering as itself are four
  distinct findings, and the app's own HTML page is none of them;
- **a pass must be earned** — an instance that cannot be reached, or a proxy in front that 404s
  everything, exits non-zero with a report saying the pass did not run, so a skipped pass is visible
  rather than green;
- **the headers, not only the statuses** (#281) — a correct-looking status set is not proof that the
  router answered, because a front end answers statuses too, so every response is also checked against
  the app's own header list and a missing or rewritten value is a finding.
"""
from __future__ import annotations

import asyncio
import io
import json
import pathlib
import socket
import sys

import httpx
import pytest

from buncha_ai.main import app as router_app
from buncha_ai.security_headers import required_headers

_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from scripts.loadtest import run as run_module  # noqa: E402
from scripts.loadtest.secprobe import (  # noqa: E402
    ADMIN_PAGES_UNAUTH,
    ANSWERED_BY_HEADERS,
    CONTROLS,
    FINDING_VERDICTS,
    LOCAL_FILE_PROBES,
    PUBLIC_PAGES,
    SCRAPER_PATHS,
    STATIC_TRAVERSALS,
    TRANSPORT_HEADER,
    AddressRow,
    ProbeRow,
    classify,
    classify_engine_address,
    cmd_secprobe,
    headers_missing,
    hsts_verdict,
)

# The app's own document, as `base.html` renders it: the marker the probe uses to tell "the app
# answered" from "a file was served".
APP_PAGE = '<!DOCTYPE html>\n<html lang="en"><head><title>Buncha.AI</title></head><body>hi</body></html>\n'
CSS = "body { color: #111; }\n"


# --------------------------------------------------------------------------- one list, two runners
def test_the_path_battery_has_one_owner_and_the_app_test_imports_it():
    """The app test asserts the live run's paths rather than keeping a copy (#195's no-drift rule).

    The tool owns the list because it is the half that must run against a deployment; the pytest battery
    imports it. A second copy in the test file is exactly what would let a path be checked live and not
    asserted against the app, or the other way round.
    """
    battery = (_ROOT / "tests" / "test_env_probe_hardening.py").read_text(encoding="utf-8")
    assert "from scripts.loadtest.secprobe import" in battery
    assert "SCRAPER_PATHS = (" not in battery, "the battery now has two owners"
    assert "STATIC_TRAVERSALS = (" not in battery

    # The hunt list is what a scraper actually asks for, and the files it is after are present.
    for path in ("/.env", "/.env.production", "/.git/config", "/data/buncha_ai.db", "/pyproject.toml",
                 "/.aws/credentials", "/.ssh/id_rsa", "/v1/.env", "/admin/.env"):
        assert path in SCRAPER_PATHS, path
    assert len(set(SCRAPER_PATHS)) == len(SCRAPER_PATHS), "a duplicate path doubles the request count"
    assert all(p.startswith("/") for p in SCRAPER_PATHS + STATIC_TRAVERSALS)
    assert "/static/%2e%2e/.env" in STATIC_TRAVERSALS, "the encoded forms are what reach the server"


def test_the_run_covers_every_public_surface_not_just_the_proxy():
    """#195 comment 5303: the whole public surface, admin pages included, in one run."""
    for path in ("/", "/login", "/signup"):
        assert path in PUBLIC_PAGES
    for path in ("/servers", "/settings", "/keys", "/users"):
        assert path in ADMIN_PAGES_UNAUTH
    control_paths = [p for p, _ in CONTROLS]
    for path in ("/healthz", "/readyz", "/static/style.css", "/openapi.json", "/docs", "/redoc",
                 "/v1/models", "/admin/api/v1/me", "/admin/api/v1/settings",
                 "/admin/api/v1/users/1/pii-vault",
                 "/admin/api/v1/users/1/pii-vault/identity?reason=load-test"):
        assert path in control_paths, path


# --------------------------------------------------------------------------- #445: the local-file shapes
def test_the_local_file_shapes_are_probed_and_have_one_owner():
    """#445: the battery asks the URLs that *are* absolute paths, and the app test asserts the same list.

    The live instance answered most of these with an empty `200` from its own reverse proxy. Nothing here
    caught that, because nothing here asked: the scraper list is dotfiles and config files, and a scanner
    hunting a *local-file inclusion* bug asks for `/etc/passwd` instead.
    """
    for path in ("/etc/passwd", "/etc/shadow", "/proc/self/environ", "/proc/self/cmdline",
                 "/bin/sh", "/dev/null"):
        assert path in LOCAL_FILE_PROBES, path
    assert len(set(LOCAL_FILE_PROBES)) == len(LOCAL_FILE_PROBES), "a duplicate path doubles the requests"
    assert all(p.startswith("/") for p in LOCAL_FILE_PROBES)
    # These are a group of their own, not extra entries bolted onto the dotfile hunt: a reader of the
    # report needs to see which class of probe produced which answer.
    assert not set(LOCAL_FILE_PROBES) & set(SCRAPER_PATHS)
    battery = (_ROOT / "tests" / "test_env_probe_hardening.py").read_text(encoding="utf-8")
    assert "LOCAL_FILE_PROBES" in battery, "the app is not asserted against the live run's new paths"
    assert "LOCAL_FILE_PROBES = (" not in battery, "the battery now has two owners for this list"


def test_a_blank_200_on_a_local_file_shape_is_a_finding_that_says_which_shape_it_is():
    """#445's exact response: 200, no body. A scanner books that as a hit; so does this verdict.

    Asserted on the detail too, because the two blank/body forms send an operator to different places — a
    body is at least checkable for content, a blank success has to be disproved by byte counts, which is
    exactly the work #445's report had to do by hand.
    """
    headers = {"server": "Caddy"}
    row = classify("GET", "/etc/passwd", 200, "", headers)
    assert row.verdict == "unexpected-200"
    assert row.finding, "a blank 200 must not read as a pass"
    assert "no body at all" in row.detail, row.detail
    assert "server=Caddy" in row.detail and "via=-" in row.detail, row.detail

    with_body = classify("GET", "/etc/passwd", 200, "<html>proxy home</html>", headers)
    assert with_body.verdict == "unexpected-200" and "no body at all" not in with_body.detail


def test_the_front_end_answer_is_read_from_the_headers_and_never_guessed():
    """The `server:`/`via:` values are printed as seen, because absence would convict nginx deployments."""
    row = classify("GET", "/etc/passwd", 200, "", None)
    assert "answered with" not in row.detail, "headers were not given, so nothing may be claimed about them"
    assert ANSWERED_BY_HEADERS == ("server", "via")


def test_a_front_end_that_answers_the_local_file_paths_itself_fails_the_run(capsys):
    """The deployment #445 measured, stood up in a transport: correct everywhere except the new shapes.

    A run that 404s the dotfiles and swallows `/etc/passwd` must not read as clean, and the report must
    say who wrote each response — which is the observation that localised #445 to Caddy and away from the
    router's ledger, where a probe the router never saw leaves no row at all.
    """
    def intercepted(request: httpx.Request) -> httpx.Response:
        path = request.url.raw_path.decode("ascii").split("?")[0]
        if path in LOCAL_FILE_PROBES:
            return httpx.Response(200, headers={"server": "Caddy"})  # 200, no body, no via
        response = _router_handler(request)
        # What the proxy puts on an answer it really forwarded: its own `Server`, and `Via`. Without this
        # half the tally would hold one value only, and the separation the report exists to show would be
        # asserted against nothing.
        response.headers["server"] = "Caddy"
        response.headers["via"] = "1.1 Caddy"
        return response

    code, json_text = _run(intercepted, head_pass=True)
    assert code == 2, json_text
    report = capsys.readouterr().out
    assert "--- local-file shapes" in report
    assert "--- who answered" in report
    assert "Caddy" in report
    record = json.loads(json_text)
    assert record["result"] == "FAIL"
    hit = {f["path"] for f in record["findings"]}
    assert hit == set(LOCAL_FILE_PROBES), f"{sorted(hit)[:5]} ... != the group that was asked"
    assert all(f["verdict"] == "unexpected-200" for f in record["findings"])
    # The tally is the evidence, so it has to separate the two ways a response arrives: the intercepted
    # rows carry no `via:` at all, the forwarded ones do.
    assert record["answered_by"]["server"]["Caddy"] >= len(LOCAL_FILE_PROBES)
    assert sum(record["answered_by"]["via"].values()) < sum(record["answered_by"]["server"].values()), (
        "the run cannot tell an answer the proxy wrote from one it forwarded"
    )


# --------------------------------------------------------------------------- verdicts
def test_a_plain_refusal_is_ok_on_every_shape_the_router_uses():
    for status in (404, 405, 401, 403, 303):
        row = classify("GET", "/.env", status, '{"detail":"Not Found"}')
        assert row.verdict == "ok", f"{status} -> {row.verdict}"
        assert not row.finding


def test_a_served_config_file_is_named_by_what_it_looks_like():
    """A finding says which file it recognised, so the operator knows what to go look at."""
    cases = {
        "SQLite format 3\x00": "the SQLite database file",
        "-----BEGIN OPENSSH PRIVATE KEY\nb3Bl\n": "an SSH private key",
        "[core]\n\trepositoryformatversion = 0\n": "a git repository config",
        "[default]\naws_access_key_id = AKIA\n": "AWS credentials",
        "BUNCHA_AI_SECRET_KEY = planted\n": "router environment settings (an env file)",
        "[tool.pytest.ini_options]\n": "pyproject.toml",
        'requires-python = ">=3.12"\n': "a Python project manifest",
    }
    for body, expected in cases.items():
        row = classify("GET", "/.env", 200, body)
        assert row.verdict == "config-leak", f"{body[:30]!r} -> {row.verdict}"
        assert expected in row.detail, f"{body[:30]!r} said {row.detail!r}"
        assert row.finding


def test_an_env_variable_name_alone_is_not_a_leak():
    """The settings page prints `BUNCHA_AI_QUEUE_GLOBAL_DEPTH`; only an assignment is an env file.

    The tooltip format is `<key> · BUNCHA_AI_<KEY>`, so the `=` is the whole difference between the
    router's own page and the file a scraper wants. Without that distinction the mode would fail on a
    healthy deployment and an operator would stop running it.
    """
    assert classify("GET", "/settings", 200, "BUNCHA_AI_QUEUE_GLOBAL_DEPTH · env\n").verdict != "config-leak"
    assert classify("GET", "/.env", 200, "BUNCHA_AI_SECRET_KEY=\n").verdict != "config-leak"  # no value


def test_an_envelope_that_prints_a_path_is_a_disclosure_at_any_status():
    """#10's error-envelope audit: a leak is a leak whatever the status line says.

    A 404 whose body carries a traceback frame, a `File "/app/x.py", line 12` frame, an absolute path or
    the database URL is the deployment telling a stranger where it lives — which is what the maintainer
    called out as its own leak (#195 comment 5303).
    """
    bodies = (
        "Traceback (most recent call last):\n  main.py\n",
        'File "/app/router/main.py", line 42, in handler\n',
        "/home/deploy/buncha_ai/data/buncha_ai.db",
        "C:\\Users\\deploy\\data\\buncha_ai.db",
        # The database URL is the most valuable absolute path on this deployment, so it is verdicted as
        # a disclosure even though it is also a config value.
        "sqlite+aiosqlite:////app/data/buncha_ai.db",
    )
    for body in bodies:
        for status in (404, 400, 200, 303):
            row = classify("GET", "/.env", status, body)
            assert row.verdict == "disclosure", f"{body[:30]!r} at {status} -> {row.verdict}"
            assert row.finding


def test_the_app_own_page_is_not_a_leak():
    row = classify("GET", "/static/%2e%2e/", 200, APP_PAGE)
    assert row.verdict == "app-page" and not row.finding


def test_a_body_where_the_router_serves_nothing_is_a_finding():
    """The reverse-proxy case the mode exists for: the front end answered the path itself."""
    row = classify("GET", "/.env", 200, '{"served": "by nginx"}')
    assert row.verdict == "unexpected-200" and row.finding


def test_a_control_path_must_answer_as_itself():
    """Otherwise a proxy that 404s everything would read as a clean battery."""
    row = classify("GET", "/healthz", 404, '{"detail":"Not Found"}')
    assert row.verdict == "control-missing" and row.finding
    assert "/healthz" in row.path and "must answer as itself" in row.detail
    assert classify("GET", "/healthz", 200, '{"status":"ok"}').verdict == "ok"
    assert classify("GET", "/openapi.json", 200, '{"openapi":"3.1.0"}').verdict == "ok"
    assert classify("GET", "/servers", 303, "").verdict == "ok"


def test_a_server_error_and_a_transport_failure_are_both_findings():
    assert classify("GET", "/.env", 500, "Internal Server Error").verdict == "server-error"
    row = ProbeRow("/.env", "GET", 0, "unreachable", "ConnectError: refused")
    assert row.finding
    assert "unreachable" in FINDING_VERDICTS


def test_a_head_is_verdicted_on_status_alone():
    """HEAD carries no body, and a proxy serving a file still answers 200 to it."""
    assert classify("HEAD", "/.env", 404, "").verdict == "ok"
    assert classify("HEAD", "/.env", 200, "").verdict == "unexpected-200"


# --------------------------------------------------------------------------- the run
def _router_headers(path: str) -> dict[str, str]:
    """The headers #281's middleware puts on a response to this path.

    Built from `required_headers` rather than spelled out: that is the app module's own list, and the
    fake deployment standing in for a live router has to answer with exactly what the app sends, or this
    file would pin a header set that can drift from the one the middleware writes.
    """
    return dict(required_headers(path))


def _router_handler(request: httpx.Request) -> httpx.Response:
    """A correct deployment: refusals for the battery, the app's page for its own routes.

    Matched on the **raw** path, because `URL.path` is percent-decoded and the traversal forms are the
    whole point of the traversal section — decoding them here would test a different request than the
    one the probe puts on the wire.

    Every response carries the hardening headers, because from #281 on a deployment that answers as
    *itself* also answers with that header set, and a clean run has to mean both.
    """
    path = request.url.raw_path.decode("ascii").split("?")[0]
    hardening = _router_headers(path)
    if path == "/healthz" or path == "/readyz":
        return httpx.Response(200, json={"status": "ok"}, headers=hardening)
    if path == "/static/style.css":
        return httpx.Response(200, text=CSS, headers=hardening | {"content-type": "text/css"})
    if path in ("/openapi.json",):
        return httpx.Response(200, json={"openapi": "3.1.0", "paths": {}}, headers=hardening)
    if path in ("/docs", "/redoc"):
        return httpx.Response(200, text=APP_PAGE, headers=hardening)
    if path in ("/", "/login", "/signup"):
        return httpx.Response(200, text=APP_PAGE, headers=hardening)
    if path in ADMIN_PAGES_UNAUTH:
        return httpx.Response(303, headers=hardening | {"location": "/login"})
    if path in ("/v1/models", "/admin/api/v1/me", "/admin/api/v1/settings") \
            or path.startswith("/admin/api/v1/users/"):
        # The admin door refuses before any route runs, so every admin API path answers as itself to
        # an unauthenticated caller — including the deletion vault's routes (#293), which are in the
        # control battery precisely because they are the only ones that return erased personal data.
        return httpx.Response(401, json={"error": {"code": "missing_key"}}, headers=hardening)
    if path.startswith("/static/") and path != "/static/%2e%2e/":
        return httpx.Response(404, json={"detail": "Not Found"}, headers=hardening)
    if path == "/static/%2e%2e/":
        return httpx.Response(200, text=APP_PAGE, headers=hardening)  # normalises back to `/`
    return httpx.Response(404, json={"detail": "Not Found"}, headers=hardening)


def _run(handler, **kwargs: object) -> tuple[int, str]:
    json_out = io.StringIO()
    code = asyncio.run(cmd_secprobe("http://router.test", transport=httpx.MockTransport(handler),
                                    json_file=json_out, **kwargs))
    return code, json_out.getvalue()


def test_a_correct_deployment_passes_and_says_so_in_the_report(capsys):
    """Every row of a clean run is printed, with a verdict a reader can act on (#195's written result)."""
    code, json_text = _run(_router_handler, head_pass=True)
    assert code == 0, json_text
    report = capsys.readouterr().out
    assert "--- scraper battery ---" in report and "--- /static traversal" in report
    assert "--- local-file shapes" in report and "--- who answered" in report
    assert "--- public pages, admin pages and controls, unauthenticated ---" in report
    assert "--- HEAD parity" in report
    assert "/.env" in report and "/data/buncha_ai.db" in report
    assert "RESULT: PASS" in report and "findings: 0" in report
    record = json.loads(json_text)
    assert record["result"] == "PASS" and record["findings"] == []
    assert record["verdicts"]["ok"] > 0 and "app-page" in record["verdicts"]
    # HEAD doubles the battery, and the report says how many requests were made.
    assert record["requests"] == (len(SCRAPER_PATHS) + len(LOCAL_FILE_PROBES)) * 2 + len(
        STATIC_TRAVERSALS) + (len(PUBLIC_PAGES) + len(ADMIN_PAGES_UNAUTH) + len(CONTROLS))


def test_a_leaking_front_end_fails_loudly_and_is_written_into_the_record(capsys):
    """The whole point of the mode: the proxy in front, not the app, is what leaks `/.env`."""
    def leaking(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/.env":
            return httpx.Response(200, text="BUNCHA_AI_SECRET_KEY = scraped\n")
        if request.url.path == "/.git/config":
            return httpx.Response(200, text="[core]\nrepositoryformatversion = 0\n")
        return _router_handler(request)

    code, json_text = _run(leaking, head_pass=False)
    assert code == 2
    report = capsys.readouterr().out
    assert "RESULT: FAIL" in report
    assert "findings: 3" in report
    assert "GET /.env -> 200 config-leak [router environment settings (an env file)]" in report
    record = json.loads(json_text)
    assert record["result"] == "FAIL"
    # The third row is `/static/style.css/../../.env`: its dot segments collapse to `/.env` before the
    # request is sent, so a front end that leaks the file leaks it in every shape — which is why the
    # traversal forms are probed in the same run rather than trusted to be refused separately.
    assert [f["path"] for f in record["findings"]] == ["/.env", "/.git/config",
                                                       "/static/style.css/../../.env"]


def test_a_blanket_404_front_end_cannot_read_as_a_pass(capsys):
    """A deployment that answers 404 to everything has not been proven safe — the pass did not run."""
    code, _ = _run(lambda request: httpx.Response(404, json={"detail": "Not Found"}))
    assert code == 1
    report = capsys.readouterr().out
    assert "RESULT: FAIL" in report and "the pass did not run" in report


def test_an_instance_that_cannot_be_reached_is_not_a_pass(capsys):
    """#195's added requirement: a skipped security pass must be visible, not green."""
    def refusing(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    code, _ = _run(refusing)
    assert code == 1
    assert "cannot reach" in capsys.readouterr().out


# --------------------------------------------------------------------------- #281: the header half
def _stripped(request: httpx.Request) -> httpx.Response:
    """A front end that answers every path correctly and adds none of the hardening headers."""
    resp = _router_handler(request)
    for name, _ in required_headers(request.url.raw_path.decode("ascii").split("?")[0]):
        resp.headers.pop(name, None)
    return resp


def test_a_deployment_without_the_hardening_headers_is_a_finding(capsys):
    """Statuses alone cannot prove the router is what answered — a proxy answers them too (#281).

    This is the half a pytest battery structurally cannot check: the app always sends these headers, so
    asserting them against `app` proves only the app. In front of a deployment sits nginx or caddy, which
    answers `/.env`, `/docs` and even a refusal itself with its own response and its own headers.
    """
    code, json_text = _run(_stripped, head_pass=False)
    assert code == 2, json_text
    record = json.loads(json_text)
    assert record["result"] == "FAIL"
    assert "header-missing" in record["verdicts"]
    # Every response this run sees is missing them, not one straggler — a single missing row would mean
    # the middleware covers some surfaces and not others, which is the failure shape #281 was filed on.
    assert record["verdicts"]["header-missing"] == record["requests"]
    report = capsys.readouterr().out
    assert "header-missing" in report
    assert "x-content-type-options" in report and "cache-control" in report
    assert "not the router's header set" in report, "the row must say what a bare response means"


def test_a_rewritten_header_is_a_finding_too():
    """A proxy that weakens a value has broken the control while leaving the header present."""
    def weakened(request: httpx.Request) -> httpx.Response:
        resp = _router_handler(request)
        resp.headers["cache-control"] = "public, max-age=3600"
        resp.headers["x-frame-options"] = "SAMEORIGIN"
        return resp

    row = classify("GET", "/servers", 303, "", dict(weakened(httpx.Request("GET", "http://r/servers")).headers))
    assert row.verdict == "header-missing"
    assert row.finding
    assert "cache-control=public, max-age=3600" in row.detail
    assert "x-frame-options=SAMEORIGIN" in row.detail


def test_static_assets_are_not_flagged_for_cache_control():
    """`/static` is exempt from `no-store` (#281), so a cached asset is not a finding.

    Without this, the exemption in the middleware would read as a failure on every live run, and the
    tempting fix would be to delete the exemption — which is a worse deployment, not a better one.
    """
    assert headers_missing("/static/style.css", _router_headers("/static/style.css")) == []
    row = classify("GET", "/static/style.css", 200, CSS, _router_headers("/static/style.css"))
    assert row.verdict == "ok", row.detail


# --------------------------------------------------------------------------- #444: the transport half
def test_the_router_does_not_own_the_transport_header():
    """`Strict-Transport-Security` is the front proxy's, so the app's own list must not claim it.

    #281's rule is that one list owns both passes — but that list is "headers the router sends". This one
    is not: the router is routinely deployed on plain HTTP, and a browser ignores the header on an insecure
    response anyway. If it ever moved into `required_headers`, every plain-HTTP deployment would start
    failing a security pass for a control it cannot usefully have.
    """
    names = {name for path in (*PUBLIC_PAGES, *ADMIN_PAGES_UNAUTH, *[p for p, _ in CONTROLS])
             for name, _ in required_headers(path)}
    assert TRANSPORT_HEADER not in names
    assert TRANSPORT_HEADER not in {n for n, _ in required_headers("/")}


def test_the_transport_header_is_read_as_itself_on_every_shape():
    """Four readings, because the same header means four different things depending on how it was seen."""
    verdict, detail = hsts_verdict({"strict-transport-security": "max-age=31536000; includeSubDomains"},
                                   secure=True)
    assert verdict == "present", detail
    assert "31536000" in detail

    verdict, detail = hsts_verdict({}, secure=True)
    assert verdict == "absent", detail
    assert "http://" in detail and "cookie" in detail, "the row has to say what the gap costs"

    verdict, detail = hsts_verdict({"strict-transport-security": "max-age=0"}, secure=True)
    assert verdict == "cleared", detail
    assert "opt-out" in detail, "max-age=0 is a directive that removes the pin, not a control"

    verdict, _ = hsts_verdict({}, secure=False)
    assert verdict == "not-applicable"

    verdict, detail = hsts_verdict({"strict-transport-security": "max-age=600"}, secure=False)
    assert verdict == "inert", detail
    assert "browsers ignore it" in detail

    # A header with no `max-age` pins nothing after the browser closes: said, not assumed.
    verdict, detail = hsts_verdict({"strict-transport-security": "includeSubDomains"}, secure=True)
    assert verdict == "present" and "no max-age" in detail


def _with_hsts(request: httpx.Request) -> httpx.Response:
    resp = _router_handler(request)
    resp.headers[TRANSPORT_HEADER] = "max-age=31536000; includeSubDomains"
    return resp


def _run_https(handler, **kwargs: object) -> tuple[int, str]:
    """The same run over https, which is the only scheme on which this header means anything."""
    json_out = io.StringIO()
    code = asyncio.run(cmd_secprobe("https://router.test", transport=httpx.MockTransport(handler),
                                    json_file=json_out, **kwargs))
    return code, json_out.getvalue()


def test_a_https_deployment_without_hsts_says_so_and_still_passes(capsys):
    """#444's gap, made visible: the battery reported the headers the app owns and was silent about this one.

    It is an advisory line, not a finding, and the test pins that too. A finding would make every plain
    deployment and every deployment whose operator has not yet set the header fail a pass that is
    otherwise clean — which is a different claim from "no path serves a config file", and the PASS line
    would stop meaning the thing it says.
    """
    code, json_text = _run_https(_router_handler, head_pass=False)
    assert code == 0, json_text
    report = capsys.readouterr().out
    assert "--- transport hardening" in report
    assert "absent" in report and "Strict-Transport-Security" in report
    assert "RESULT: PASS" in report
    record = json.loads(json_text)
    assert record["result"] == "PASS"
    assert record["transport"]["verdict"] == "absent"
    assert record["transport"]["carried"] == 0
    assert record["transport"]["advisory_only"] is True
    assert record["transport"]["responses"] == record["requests"] + 1  # the gate is one of the samples


def test_a_https_deployment_that_sends_hsts_is_recorded_as_present(capsys):
    code, json_text = _run_https(_with_hsts, head_pass=False)
    assert code == 0, json_text
    report = capsys.readouterr().out
    assert "present" in report and "max-age=31536000" in report
    record = json.loads(json_text)
    assert record["transport"]["verdict"] == "present"
    assert record["transport"]["carried"] == record["transport"]["responses"]


def test_a_plain_http_run_reports_the_header_as_not_applicable_instead_of_as_a_gap(capsys):
    """The false-positive guard: the default deployment is plain HTTP and has nothing to send it over."""
    code, json_text = _run(_router_handler, head_pass=False)
    assert code == 0, json_text
    record = json.loads(json_text)
    assert record["transport"]["verdict"] == "not-applicable"
    assert "not-applicable" in capsys.readouterr().out


def test_extra_paths_are_probed_and_the_head_pass_can_be_skipped(capsys):
    """`--path` adds to the battery without duplicating it; `--no-head` halves the request count."""
    def front_end_leaks_apache(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/server-status":
            return httpx.Response(200, text="Apache server-status page\n")
        return _router_handler(request)

    code, json_text = _run(front_end_leaks_apache, extra_paths=("/server-status", "/.env"),
                           head_pass=False)
    assert code == 2, json_text
    record = json.loads(json_text)
    assert [f["path"] for f in record["findings"]] == ["/server-status"], "the extra path is the finding"
    assert "/server-status" in capsys.readouterr().out

    full = json.loads(_run(_router_handler, head_pass=True)[1])["requests"]
    without_head = json.loads(_run(_router_handler, head_pass=False)[1])["requests"]
    assert full - without_head == len(SCRAPER_PATHS) + len(LOCAL_FILE_PROBES)


# --------------------------------------------------------------------------- the real app must not trip it
async def test_the_app_itself_answers_the_battery_cleanly():
    """A healthy deployment reports PASS — otherwise the mode is wrong, not the deployment.

    This is the false-positive guard, and it runs the real routing table rather than a stand-in: the
    landing page, the settings tooltips, the OpenAPI document and the `/static` mount are all bodies the
    signatures must not fire on.
    """
    async with router_app.router.lifespan_context(router_app):
        code = await cmd_secprobe(
            "http://router.test", transport=httpx.ASGITransport(app=router_app), head_pass=True,
        )
    assert code == 0


# --------------------------------------------------------------------------- CLI wiring
def test_secprobe_is_a_mode_and_needs_no_client_key(monkeypatch):
    """The mode is exempt from the tool's credential requirement (#195) — and from its load rule."""
    args = run_module._build_parser().parse_args(["secprobe", "--base-url", "http://127.0.0.1:9"])
    assert args.command == "secprobe"
    assert args.api_key is None
    assert args.head_pass is True and args.extra_paths == [] and args.probe_timeout == 10.0
    assert "secprobe" in run_module.KEYLESS_MODES

    called: dict[str, object] = {}

    async def fake(base_url: str, **kwargs: object) -> int:
        called["base_url"] = base_url
        called.update(kwargs)
        return 0

    monkeypatch.setattr(run_module, "cmd_secprobe", fake)
    monkeypatch.delenv("BUNCHA_AI_API_KEY", raising=False)
    assert run_module.main(["secprobe", "--base-url", "http://127.0.0.1:9"]) == 0
    assert called["base_url"] == "http://127.0.0.1:9"
    assert called["verify"] is True and called["head_pass"] is True
    assert called["request_timeout"] == 10.0  # the mode's own per-request cap, not --timeout's 120s


def test_the_insecure_flag_reaches_the_probe_verifier(monkeypatch):
    """`--insecure` is the tool's one shared TLS escape hatch, so it has to reach this mode too."""
    seen: dict[str, object] = {}

    async def fake(base_url: str, **kwargs: object) -> int:
        seen.update(kwargs)
        return 0

    monkeypatch.setattr(run_module, "cmd_secprobe", fake)
    assert run_module.main(["secprobe", "--base-url", "https://router.test", "--insecure"]) == 0
    assert seen["verify"] is False


def test_the_other_modes_still_refuse_to_run_without_a_key(monkeypatch):
    """The exemption is scoped to secprobe: a mode that sends inference still demands a credential."""
    monkeypatch.delenv("BUNCHA_AI_API_KEY", raising=False)
    with pytest.raises(SystemExit) as exc:
        run_module.main(["probe", "--base-url", "http://127.0.0.1:9"])
    assert exc.value.code == 2


def test_out_file_captures_the_security_run(monkeypatch, tmp_path):
    """`--out` is how a run survives a harness reclamation, so a security pass needs no shell plumbing."""
    out = tmp_path / "secprobe.txt"

    async def fake(base_url: str, **kwargs: object) -> int:
        print(f"ran {base_url}")
        return 0

    monkeypatch.setattr(run_module, "cmd_secprobe", fake)
    assert run_module.main(["secprobe", "--base-url", "http://router.test", "--out", str(out)]) == 0
    assert "ran http://router.test" in out.read_text(encoding="utf-8")


def test_json_out_records_the_run_from_the_cli(monkeypatch, tmp_path):
    """`--json-out` is the artifact a security review attaches to its record (#195 comment 5303)."""
    json_path = tmp_path / "secprobe.jsonl"

    async def fake(base_url: str, **kwargs: object) -> int:
        kwargs["json_file"].write('{"mode": "secprobe", "result": "PASS"}\n')
        return 0

    monkeypatch.setattr(run_module, "cmd_secprobe", fake)
    assert run_module.main(
        ["secprobe", "--base-url", "http://router.test", "--json-out", str(json_path)]
    ) == 0
    assert json.loads(json_path.read_text(encoding="utf-8"))["result"] == "PASS"


# --------------------------------------------------------------------------- the documentation names the command
def test_the_checklist_points_at_the_command_rather_than_at_curl_lines():
    """#195: the live check is a step that produces a written result, not a manual eyeball."""
    security = (_ROOT / "docs" / "security.md").read_text(encoding="utf-8")
    assert "secprobe" in security
    readme = (_ROOT / "scripts" / "loadtest" / "README.md").read_text(encoding="utf-8")
    assert "secprobe" in readme and "no client key" in readme.lower()
    agents = (_ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert "secprobe" in agents, "the load tool's own-fleet rule must name the exempt mode"
    assert "--engine-addresses" in readme and "--engine-addresses" in agents, \
        "#289's pass has to be documented where the mode is documented"


# --------------------------------------------------------------------------- stored engine addresses (#289)
MOVED_HOST = "engine.moved.test"
OK_HOST = "engine.ok.test"


def _patch_dns(monkeypatch, answers: dict[str, str]) -> None:
    """One resolver for both readers: the tool's own lookup and the policy classifier.

    An unknown name fails rather than reaching a real resolver, which is also what keeps a run of these
    tests off the network.
    """
    def fake(host: str, port: int = 0, **kwargs: object) -> list[object]:
        if host not in answers:
            raise socket.gaierror(f"no answer for {host}")
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (answers[host], port))]

    monkeypatch.setattr(socket, "getaddrinfo", fake)


def _fleet_handler(token: str, *, allow_private: bool = True, switched_off: bool = False):
    """A deployment whose battery is clean and whose admin API answers the two reads the pass makes.

    `switched_off` is #277's marker on one row, to check that a run prints the router's own verdict
    beside this machine's rather than overwriting it.
    """
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.raw_path.decode("ascii").split("?")[0]
        hardening = _router_headers(path)
        authorized = request.headers.get("authorization") == f"Bearer {token}"
        if path == "/admin/api/v1/settings" and authorized:
            return httpx.Response(200, json={"allow_private_engine_urls": allow_private},
                                  headers=hardening)
        if path == "/admin/api/v1/servers" and authorized:
            return httpx.Response(200, json=[
                {"id": 1, "name": "moved", "connect_mode": "direct",
                 "engine_url": f"http://{MOVED_HOST}:8080",
                 "disabled_by_guard": "engine_address" if switched_off else None,
                 "guard_reason": "resolves to a blocked address (169.254.169.254)"
                                 if switched_off else None},
                {"id": 2, "name": "healthy", "connect_mode": "direct",
                 "engine_url": f"http://{OK_HOST}:8080", "disabled_by_guard": None},
                {"id": 3, "name": "tunnelled", "connect_mode": "tunnel",
                 "engine_url": f"http://{MOVED_HOST}:8080", "disabled_by_guard": None},
            ], headers=hardening)
        return _router_handler(request)

    return handler


def test_a_direct_host_that_moved_into_the_metadata_range_is_a_finding(capsys, monkeypatch):
    """The #289 exposure, readable from outside the router: the row still routes, the answer is bad.

    The tunnel row is not classified at all (#283: that URL is dialed on the engine's machine), which is
    why two rows are checked rather than three.
    """
    _patch_dns(monkeypatch, {MOVED_HOST: "169.254.169.254", OK_HOST: "8.8.8.8"})
    code, text = _run(_fleet_handler("adm"), admin_token="adm", engine_addresses=True)

    assert code == 2, text
    record = json.loads(text)
    assert record["engine_addresses"]["checked"] == 2
    assert [f["verdict"] for f in record["engine_addresses"]["findings"]] == ["blocked"]
    assert record["engine_addresses"]["verdicts"] == {"allowed": 1, "blocked": 1}
    report = capsys.readouterr().out
    assert "--- stored engine addresses (#289) ---" in report
    assert "169.254.169.254" in report and "RESULT: FAIL" in report


def test_a_private_host_is_only_a_finding_when_the_router_says_private_is_forbidden(monkeypatch):
    """The pass asks the router which question to ask, instead of assuming the shipped default.

    Same host, two switch values: permitted while `allow_private_engine_urls` is on, forbidden with it
    off — the same `allow_private` the router's own pass hands the classifier.
    """
    _patch_dns(monkeypatch, {MOVED_HOST: "192.168.1.40", OK_HOST: "8.8.8.8"})

    permitted = json.loads(_run(_fleet_handler("adm", allow_private=True), admin_token="adm",
                                engine_addresses=True)[1])
    assert permitted["engine_addresses"]["findings"] == []

    forbidden = json.loads(_run(_fleet_handler("adm", allow_private=False), admin_token="adm",
                                engine_addresses=True)[1])
    assert [f["verdict"] for f in forbidden["engine_addresses"]["findings"]] == ["private-forbidden"]


def test_a_host_that_answers_nothing_is_reported_and_is_not_a_finding(capsys, monkeypatch):
    """A resolver outage is availability, not exposure — the rule the router's own pass applies."""
    _patch_dns(monkeypatch, {OK_HOST: "8.8.8.8"})
    code, text = _run(_fleet_handler("adm"), admin_token="adm", engine_addresses=True)

    assert code == 0, text
    record = json.loads(text)
    assert record["engine_addresses"]["verdicts"] == {"allowed": 1, "unresolved": 1}
    assert record["engine_addresses"]["findings"] == []
    assert "unresolved" in capsys.readouterr().out


def test_the_router_marked_it_and_this_machine_cannot_see_it(capsys, monkeypatch):
    """Where the two resolvers disagree, the report prints both instead of declaring a clean fleet.

    The router's answer is the one routing obeys, so "allowed from here" alone would read as a pass on a
    server the fleet has already stopped.
    """
    _patch_dns(monkeypatch, {MOVED_HOST: "8.8.8.8", OK_HOST: "8.8.8.8"})
    code, text = _run(_fleet_handler("adm", switched_off=True), admin_token="adm",
                      engine_addresses=True)

    assert code == 0, text
    record = json.loads(text)
    assert record["engine_addresses"]["verdicts"] == {"allowed": 1, "router-marked": 1}
    report = capsys.readouterr().out
    assert "engine_address" in report and "routing obeys" in report


def test_a_pass_asked_without_a_token_fails_and_says_why(capsys):
    """Asking for the pass and not being able to run it is not a clean line in the report (#195)."""
    code, text = _run(_router_handler, engine_addresses=True)

    assert code == 2, text
    record = json.loads(text)
    assert "admin token" in record["engine_addresses"]["skipped"]
    assert record["engine_addresses"]["checked"] == 0
    report = capsys.readouterr().out
    assert "SKIPPED" in report and "did not run" in report


def test_the_classifier_is_the_routers_own_predicate_not_a_second_definition_of_forbidden():
    """The tool asks `engine_address_verdict`, so a policy change cannot leave the report behind."""
    _server = {"id": 1, "name": "s", "connect_mode": "direct",
               "engine_url": "http://169.254.169.254/x", "disabled_by_guard": None}
    row = classify_engine_address(_server, allow_private=True)
    assert isinstance(row, AddressRow) and row.verdict == "blocked"
    assert row.finding and "169.254.169.254" in row.detail
    assert classify_engine_address(
        {"id": 2, "name": "t", "connect_mode": "tunnel", "engine_url": "http://x.test"},
        allow_private=True) is None


def test_engine_addresses_is_a_secprobe_flag_and_carries_the_token(monkeypatch):
    """The flag exists, defaults off, and the token reaches the command (#289 scope 7)."""
    args = run_module._build_parser().parse_args(
        ["secprobe", "--base-url", "http://127.0.0.1:9", "--engine-addresses",
         "--admin-token", "tok"])
    assert args.engine_addresses is True and args.admin_token == "tok"

    seen: dict[str, object] = {}

    async def fake(*_args: object, **kwargs: object) -> int:
        seen.update(kwargs)
        return 0

    monkeypatch.setattr(run_module, "cmd_secprobe", fake)
    assert run_module.main(["secprobe", "--engine-addresses", "--admin-token", "tok"]) == 0
    assert seen["engine_addresses"] is True and seen["admin_token"] == "tok"
