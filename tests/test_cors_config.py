"""#118: CORS allowed origins seeded from the environment.

The #117 review established the deny-all posture (no CORS middleware anywhere; docs/api.md §9)
and called for a knob; #118 is it: ``LLM_ROUTER_CORS_ALLOW_ORIGINS`` (env or ``.env``, a JSON
list in the same shape as ``LLM_ROUTER_IP_ALLOWLIST``). A non-empty list mounts CORSMiddleware
when the app is built, granting exactly those origins for the proxy method set and the API's
real request headers (Authorization / Content-Type / X-Priority), and never credentials. An
empty or unset list mounts nothing, so the default surface keeps every #117 behavior intact:
catch-all 404 preflights and zero Access-Control-* headers.

Semantics pinned here (Starlette CORSMiddleware, verified against the live app):
granted preflight short-circuits routing (200 + Allow-* headers, even on paths whose real
requests would 404 — the honest 404 remains, just now cross-origin readable); a disallowed
preflight is answered 400 by the middleware with no ACAO; a plain (non-preflight) OPTIONS
still reaches the catch-all; granted reads carry ACAO on every response status; credentials
are never granted.
"""
from __future__ import annotations

from collections.abc import Callable

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from llm_router.config import get_settings
from llm_router.main import create_app

GRANTED = "https://app.example.com"
SECOND = "http://localhost:3000"
HOSTILE = "https://evil.example"

PREFLIGHT = {"Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "authorization,content-type,x-priority"}


def _cors_headers(response) -> list[str]:
    return [h for h in response.headers if h.lower().startswith("access-control-")]


def _middleware_names(app: FastAPI) -> list[str]:
    return [m.cls.__name__ for m in app.user_middleware]


@pytest.fixture()
def cors_app(monkeypatch: pytest.MonkeyPatch) -> Callable[[str | None], FastAPI]:
    """Build an app with LLM_ROUTER_CORS_ALLOW_ORIGINS pinned to the given value (None = unset)."""

    def build(value: str | None) -> FastAPI:
        if value is None:
            monkeypatch.delenv("LLM_ROUTER_CORS_ALLOW_ORIGINS", raising=False)
        else:
            monkeypatch.setenv("LLM_ROUTER_CORS_ALLOW_ORIGINS", value)
        get_settings.cache_clear()
        return create_app()

    yield build
    get_settings.cache_clear()


def test_default_mounts_no_cors_middleware_and_answers_preflights_denied(cors_app):
    """Unconfigured deployment keeps the #117 deny-all behavior, unchanged."""
    app = cors_app(None)
    assert "CORSMiddleware" not in _middleware_names(app)
    with TestClient(app) as client:
        pre = client.options("/v1/chat/completions", headers={"Origin": HOSTILE, **PREFLIGHT})
        assert pre.status_code == 404  # the catch-all answer, not a CORS responder
        assert pre.json()["error"]["code"] == "endpoint_not_supported"
        assert _cors_headers(pre) == []
        get = client.get("/v1/models", headers={"Origin": HOSTILE})
        assert get.status_code == 401
        assert _cors_headers(get) == []


def test_empty_json_list_mounts_nothing(cors_app):
    app = cors_app("[]")
    assert "CORSMiddleware" not in _middleware_names(app)


def test_granted_preflight_short_circuits_with_full_grant_shape(cors_app):
    app = cors_app(f'["{GRANTED}", "{SECOND}"]')
    assert "CORSMiddleware" in _middleware_names(app)
    with TestClient(app) as client:
        pre = client.options("/v1/chat/completions", headers={"Origin": GRANTED, **PREFLIGHT})
        assert pre.status_code == 200  # short-circuited before routing
        assert pre.headers["access-control-allow-origin"] == GRANTED
        methods = pre.headers["access-control-allow-methods"].upper()
        assert all(m in methods for m in ("GET", "POST", "PUT", "PATCH", "DELETE"))
        headers = pre.headers["access-control-allow-headers"].lower()
        assert all(h in headers for h in ("authorization", "content-type", "x-priority"))


def test_granted_reads_carry_acao_and_the_honest_404_stays_readable(cors_app):
    app = cors_app(f'["{GRANTED}", "{SECOND}"]')
    with TestClient(app) as client:
        get = client.get("/v1/models", headers={"Origin": GRANTED})
        assert get.status_code == 401  # keyless, but the grant still decorates the response
        assert get.headers["access-control-allow-origin"] == GRANTED
        # The second listed origin gets the same treatment.
        second = client.get("/v1/models", headers={"Origin": SECOND})
        assert second.headers["access-control-allow-origin"] == SECOND
        # An unsupported endpoint stays the honest OpenAI 404 — now cross-origin readable.
        unsup = client.get("/v1/completions", headers={"Origin": SECOND})
        assert unsup.status_code == 404
        assert unsup.json()["error"]["code"] == "endpoint_not_supported"
        assert unsup.headers["access-control-allow-origin"] == SECOND


def test_unlisted_origin_stays_denied_even_with_middleware_mounted(cors_app):
    app = cors_app(f'["{GRANTED}"]')
    with TestClient(app) as client:
        pre = client.options("/v1/chat/completions", headers={"Origin": HOSTILE, **PREFLIGHT})
        assert pre.status_code == 400  # middleware rejects the preflight itself
        assert "access-control-allow-origin" not in {h.lower() for h in pre.headers}
        get = client.get("/v1/models", headers={"Origin": HOSTILE})
        assert get.status_code == 401
        assert "access-control-allow-origin" not in {h.lower() for h in get.headers}
        # A plain OPTIONS (not a preflight) still reaches the catch-all, header-free.
        plain = client.options("/v1/chat/completions", headers={"Origin": HOSTILE})
        assert plain.status_code == 404
        assert plain.json()["error"]["code"] == "endpoint_not_supported"
        assert _cors_headers(plain) == []


def test_credentials_are_never_granted(cors_app):
    app = cors_app(f'["{GRANTED}"]')
    with TestClient(app) as client:
        pre = client.options(
            "/v1/chat/completions",
            headers={
                "Origin": GRANTED,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Credentials": "true",
            },
        )
        assert pre.status_code == 200
        assert "access-control-allow-credentials" not in {h.lower() for h in pre.headers}
        get = client.get("/v1/models", headers={"Origin": GRANTED})
        assert "access-control-allow-credentials" not in {h.lower() for h in get.headers}
