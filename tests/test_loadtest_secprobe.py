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
import sys

import httpx
import pytest

from llm_router.main import app as router_app
from llm_router.security_headers import required_headers

_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from scripts.loadtest import run as run_module  # noqa: E402
from scripts.loadtest.secprobe import (  # noqa: E402
    ADMIN_PAGES_UNAUTH,
    CONTROLS,
    FINDING_VERDICTS,
    PUBLIC_PAGES,
    SCRAPER_PATHS,
    STATIC_TRAVERSALS,
    ProbeRow,
    classify,
    cmd_secprobe,
    headers_missing,
)

# The app's own document, as `base.html` renders it: the marker the probe uses to tell "the app
# answered" from "a file was served".
APP_PAGE = '<!DOCTYPE html>\n<html lang="en"><head><title>LLM Router</title></head><body>hi</body></html>\n'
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
    for path in ("/.env", "/.env.production", "/.git/config", "/data/llm_router.db", "/pyproject.toml",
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
        "LLM_ROUTER_SECRET_KEY = planted\n": "router environment settings (an env file)",
        "[tool.pytest.ini_options]\n": "pyproject.toml",
        'requires-python = ">=3.12"\n': "a Python project manifest",
    }
    for body, expected in cases.items():
        row = classify("GET", "/.env", 200, body)
        assert row.verdict == "config-leak", f"{body[:30]!r} -> {row.verdict}"
        assert expected in row.detail, f"{body[:30]!r} said {row.detail!r}"
        assert row.finding


def test_an_env_variable_name_alone_is_not_a_leak():
    """The settings page prints `LLM_ROUTER_QUEUE_GLOBAL_DEPTH`; only an assignment is an env file.

    The tooltip format is `<key> · LLM_ROUTER_<KEY>`, so the `=` is the whole difference between the
    router's own page and the file a scraper wants. Without that distinction the mode would fail on a
    healthy deployment and an operator would stop running it.
    """
    assert classify("GET", "/settings", 200, "LLM_ROUTER_QUEUE_GLOBAL_DEPTH · env\n").verdict != "config-leak"
    assert classify("GET", "/.env", 200, "LLM_ROUTER_SECRET_KEY=\n").verdict != "config-leak"  # no value


def test_an_envelope_that_prints_a_path_is_a_disclosure_at_any_status():
    """#10's error-envelope audit: a leak is a leak whatever the status line says.

    A 404 whose body carries a traceback frame, a `File "/app/x.py", line 12` frame, an absolute path or
    the database URL is the deployment telling a stranger where it lives — which is what the maintainer
    called out as its own leak (#195 comment 5303).
    """
    bodies = (
        "Traceback (most recent call last):\n  main.py\n",
        'File "/app/router/main.py", line 42, in handler\n',
        "/home/deploy/llm_router/data/llm_router.db",
        "C:\\Users\\deploy\\data\\llm_router.db",
        # The database URL is the most valuable absolute path on this deployment, so it is verdicted as
        # a disclosure even though it is also a config value.
        "sqlite+aiosqlite:////app/data/llm_router.db",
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
    assert "--- public pages, admin pages and controls, unauthenticated ---" in report
    assert "--- HEAD parity" in report
    assert "/.env" in report and "/data/llm_router.db" in report
    assert "RESULT: PASS" in report and "findings: 0" in report
    record = json.loads(json_text)
    assert record["result"] == "PASS" and record["findings"] == []
    assert record["verdicts"]["ok"] > 0 and "app-page" in record["verdicts"]
    # HEAD doubles the battery, and the report says how many requests were made.
    assert record["requests"] == len(SCRAPER_PATHS) * 2 + len(STATIC_TRAVERSALS) + (
        len(PUBLIC_PAGES) + len(ADMIN_PAGES_UNAUTH) + len(CONTROLS))


def test_a_leaking_front_end_fails_loudly_and_is_written_into_the_record(capsys):
    """The whole point of the mode: the proxy in front, not the app, is what leaks `/.env`."""
    def leaking(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/.env":
            return httpx.Response(200, text="LLM_ROUTER_SECRET_KEY = scraped\n")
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
    assert full - without_head == len(SCRAPER_PATHS)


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
    monkeypatch.delenv("LLM_ROUTER_API_KEY", raising=False)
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
    monkeypatch.delenv("LLM_ROUTER_API_KEY", raising=False)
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
