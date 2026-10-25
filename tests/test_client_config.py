"""#123: client-config snippet generator (+ #151: opt-in injection of pinned generation params).

Template units (OpenCode/Codex/Claude Code/Open WebUI/generic OpenAI), base-URL derivation and
``?base_url=`` validation, the REST endpoint (``GET /admin/api/v1/keys/{id}/snippets``) with its
owner-or-admin scoping, and the SSR ``/keys/{id}/config`` page including the default catalog
model baked into every snippet.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import uuid

from fastapi.testclient import TestClient
from sqlmodel import select

from llm_router import models
from llm_router.admin.snippets import (
    MODEL_PLACEHOLDER,
    client_base_url,
    render_snippets,
    validated_base_override,
)
from llm_router.auth.tokens import generate_client_key, hash_token
from llm_router.config import Settings
from llm_router.db import get_engine, get_session_factory
from llm_router.main import app
from llm_router.models import ClientKey, ConnectMode, Server, ServerModel, User, utcnow
from llm_router.security import hash_password

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]

TOOL_IDS = ["opencode", "codex", "claude-code", "openwebui", "openai-compatible"]


# --------------------------------------------------------------------------- helpers
def _ensure_admin() -> None:
    """Guarantee the bootstrap admin exists regardless of test execution order."""

    async def _go() -> None:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            if admin is None:
                session.add(
                    User(username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS), is_admin=True)
                )
                await session.commit()

    asyncio.run(_go())


def _login(client: TestClient) -> None:
    _login_as(client, ADMIN_USER, ADMIN_PASS)


def _login_as(client: TestClient, username: str, password: str) -> None:
    client.get("/login")
    r = client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _seed_fixture(tag: str, pinned: str | None = None) -> dict[str, object]:
    """One normal user, a direct server with a discovered model (so the config page can bake in
    a real ``<server>/<model>`` id), and three keys: admin-owned, user-owned, and user-owned
    revoked. Server rows are tombstoned by the conftest teardown, so later tests see a clean
    catalog; usernames/ids are uuid-tagged to stay unique within the session.
    ``pinned`` (#151) stores generation params on the model row."""

    async def _go() -> dict[str, object]:
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            assert admin is not None
            user = User(username=f"cfg-{tag}", password_hash=hash_password("passw0rd123"))
            session.add(user)
            await session.commit()
            await session.refresh(user)

            server = Server(
                owner_id=admin.id,
                name=f"cfgsrv-{tag}",
                connect_mode=ConnectMode.direct,
                engine_url="http://127.0.0.1:1",
            )
            session.add(server)
            await session.commit()
            await session.refresh(server)
            model = ServerModel(server_id=server.id, model_id=f"cfgmodel-{tag}",
                                params_json=pinned or "{}")
            session.add(model)

            def mk_key(user_id: int, name: str) -> ClientKey:
                return ClientKey(
                    user_id=user_id,
                    name=name,
                    key_hash=hash_token(generate_client_key()),
                    key_prefix="sk-lr-cfg",
                )

            k_admin = mk_key(admin.id, f"admin-key-{tag}")
            k_user = mk_key(user.id, f"owner-key-{tag}")
            k_gone = mk_key(user.id, f"gone-key-{tag}")
            k_gone.revoked_at = utcnow()
            session.add_all([k_admin, k_user, k_gone])
            await session.commit()
            for row in (k_admin, k_user, k_gone):
                await session.refresh(row)
            return {
                "username": user.username,
                "admin_key_id": k_admin.id,
                "user_key_id": k_user.id,
                "revoked_key_id": k_gone.id,
                "public_model": f"{server.name}/{model.model_id}",
            }

    return asyncio.run(_go())


# --------------------------------------------------------------------------- snippet units
def test_snippets_render_named_tools_with_router_surface():
    tools = render_snippets("http://router.test:8000", "cfgsrv-7/llama-3")
    assert [t["id"] for t in tools] == TOOL_IDS
    by_id = {t["id"]: t for t in tools}

    opencode = json.loads(by_id["opencode"]["snippet"])
    options = opencode["provider"]["llm-router"]["options"]
    assert options["baseURL"] == "http://router.test:8000/v1"
    # OpenCode interpolates the env var; the secret itself never lands in the config file.
    assert options["apiKey"] == "{env:LLM_ROUTER_API_KEY}"

    codex = by_id["codex"]["snippet"]
    assert 'model = "cfgsrv-7/llama-3"' in codex
    assert 'base_url = "http://router.test:8000/v1"' in codex
    # The router implements /v1/responses, so the native Codex wire API is the default.
    assert 'wire_api = "responses"' in codex

    # #163: Claude Code connects directly — the Messages door speaks its wire, no shim.
    claude_snip = by_id["claude-code"]["snippet"]
    assert "ANTHROPIC_BASE_URL=http://router.test:8000" in claude_snip
    assert 'ANTHROPIC_API_KEY="$LLM_ROUTER_API_KEY"' in claude_snip
    assert 'ANTHROPIC_MODEL="cfgsrv-7/llama-3"' in claude_snip
    assert 'ANTHROPIC_SMALL_FAST_MODEL="cfgsrv-7/llama-3"' in claude_snip
    # The shim instruction is retired: no snippet or note recommends LiteLLM anymore, and the
    # Claude Code snippet runs no install step — it only points env vars at the router.
    all_text = "\n".join(t["snippet"] + t["note"] for t in tools).lower()
    assert "litellm" not in all_text
    assert "pip install" not in claude_snip.lower()

    assert 'OPENAI_API_BASE_URL="http://router.test:8000/v1"' in by_id["openwebui"]["snippet"]

    generic = by_id["openai-compatible"]["snippet"]
    assert '"model": "cfgsrv-7/llama-3"' in generic
    assert "/chat/completions" in generic

    # Every tool authenticates through the key env var and embeds no key-shaped secret.
    for tool in tools:
        assert "LLM_ROUTER_API_KEY" in tool["snippet"]
        assert "sk-lr-" not in tool["snippet"]


def test_snippets_use_placeholder_when_no_model_named():
    joined = "\n".join(t["snippet"] for t in render_snippets("http://router.test", None))
    assert MODEL_PLACEHOLDER in joined
    # Token replacement leaves no unsubstituted template tokens behind (#151's included).
    for token in ("{base}", "{model}", "{key_export}", "{params_block}", "{codex_params}",
                  "{example_body}"):
        assert token not in joined


# #151: the pinned-params injection templates
PINNED = {
    "temperature": 1.0,
    "top_p": 0.95,
    "reasoning_effort": "high",
    "max_tokens": 128,
    "chat_template_kwargs": {"enable_thinking": True},
}


def test_pinned_params_land_where_tools_support_per_model_options():
    with_pins = {t["id"]: t["snippet"] for t in
                 render_snippets("http://router.test", "cfgsrv-7/llama-3", PINNED)}
    without = {t["id"]: t["snippet"] for t in render_snippets("http://router.test", "cfgsrv-7/llama-3")}

    # OpenCode: a models.<id>.options block under the provider — json.loads proves the extra
    # nesting kept the emitted config valid.
    opencode = json.loads(with_pins["opencode"])
    assert opencode["provider"]["llm-router"]["models"]["cfgsrv-7/llama-3"]["options"] == PINNED

    # Codex: only config keys Codex understands become entries; the rest stays a comment
    # because unknown config.toml keys make Codex reject the whole file.
    codex = with_pins["codex"]
    assert 'model_reasoning_effort = "high"' in codex
    assert "model_max_output_tokens = 128" in codex
    assert "# Pinned on the router" in codex
    assert "temperature=1.0" in codex and "chat_template_kwargs=" in codex
    assert codex.index("model_reasoning_effort") < codex.index("[model_providers")  # top-level, not in the table

    # Generic block: the example request body carries the pins too (still valid JSON).
    body = json.loads(with_pins["openai-compatible"].split("-d '", 1)[1].rsplit("}'", 1)[0] + "}")
    assert body["model"] == "cfgsrv-7/llama-3" and body["temperature"] == 1.0
    assert body["chat_template_kwargs"] == {"enable_thinking": True}

    # Tools with no per-model generation option render byte-identical, pins or not.
    for tool in ("claude-code", "openwebui"):
        assert with_pins[tool] == without[tool]
    # Without params the new tokens render empty — output is the #123 baseline.
    assert "temperature" not in without["opencode"] and "# Pinned" not in without["codex"]


def test_pinned_params_survive_single_quotes_in_the_shell_quoted_example_body():
    tools = {t["id"]: t["snippet"] for t in
             render_snippets("http://r.test", "s/m", {"stop": "it's done"})}
    snippet = tools["openai-compatible"]
    body = snippet.split("-d '", 1)[1].rsplit("}'", 1)[0] + "}"
    # Shell-safe: the single quote is escaped outside the quotes…
    assert "'\\''" in snippet
    # …and the JSON decodes once unescaping back.
    assert json.loads(body.replace("'\\''", "'"))["stop"] == "it's done"


def test_base_url_derivation_and_override_validation():
    # public_url setting first, trailing slash trimmed…
    assert client_base_url(Settings(public_url="https://omni.example/")) == "https://omni.example"
    # …then the localhost fallback when neither setting nor request is available.
    assert client_base_url(Settings(public_url=None, port=8123)) == "http://localhost:8123"

    assert validated_base_override(None) is None
    assert validated_base_override("  https://x.example/ ") == "https://x.example"
    for bad in ("x.example", "ftp://x.example", "/only/a/path"):
        try:
            validated_base_override(bad)
        except ValueError:
            continue
        raise AssertionError(f"expected ValueError for {bad!r}")


# --------------------------------------------------------------------------- REST endpoint
def test_snippets_rest_endpoint():
    _ensure_admin()
    tag = uuid.uuid4().hex[:8]
    fx = _seed_fixture(tag)
    snippet_url = "/admin/api/v1/keys/{id}/snippets"

    with TestClient(app) as c:
        _login(c)
        got = c.get(snippet_url.format(id=fx["admin_key_id"]))
        assert got.status_code == 200
        body = got.json()
        assert body["key_id"] == fx["admin_key_id"]
        assert body["key_name"] == f"admin-key-{tag}"
        assert body["key_prefix"] == "sk-lr-cfg"  # prefix only — the secret is not re-read
        assert body["revoked"] is False
        # No public_url in tests → the request's own host becomes the base.
        assert body["base_url"] == "http://testserver"
        assert [t["id"] for t in body["tools"]] == TOOL_IDS
        assert "http://testserver/v1" in body["tools"][0]["snippet"]

        over = c.get(
            snippet_url.format(id=fx["admin_key_id"]),
            params={"base_url": "https://router.example.com/", "model": "cfgsrv-x/llama"},
        )
        assert over.status_code == 200
        assert over.json()["base_url"] == "https://router.example.com"  # trailing slash normalized
        codex_snippet = over.json()["tools"][1]["snippet"]
        assert 'base_url = "https://router.example.com/v1"' in codex_snippet
        assert 'model = "cfgsrv-x/llama"' in codex_snippet
        assert c.get(snippet_url.format(id=fx["admin_key_id"]), params={"base_url": "garbage"}).status_code == 422

        assert c.get(snippet_url.format(id=999999)).status_code == 404
        assert TestClient(app).get(snippet_url.format(id=fx["admin_key_id"])).status_code == 401

        # Owner-or-admin scoping: a normal user reads their own key's snippets, not the admin's.
        user = TestClient(app)
        _login_as(user, str(fx["username"]), "passw0rd123")
        mine = user.get(snippet_url.format(id=fx["user_key_id"]))
        assert mine.status_code == 200
        assert mine.json()["key_name"] == f"owner-key-{tag}"
        assert user.get(snippet_url.format(id=fx["admin_key_id"])).status_code == 404

        # Revoked keys stay readable (config archaeology) but carry the revoked flag.
        assert c.get(snippet_url.format(id=fx["revoked_key_id"])).json()["revoked"] is True


# --------------------------------------------------------------------------- REST include_params (#151)
def test_snippets_rest_include_params_injects_pinned_store():
    _ensure_admin()
    tag = uuid.uuid4().hex[:8]
    pinned = {"temperature": 0.6, "reasoning_effort": "high", "max_tokens": 64}
    fx = _seed_fixture(tag, pinned=json.dumps(pinned))
    model = str(fx["public_model"])
    snippet_url = "/admin/api/v1/keys/{id}/snippets"

    with TestClient(app) as c:
        _login(c)
        plain = {t["id"]: t["snippet"] for t in
                 c.get(snippet_url.format(id=fx["admin_key_id"]), params={"model": model}).json()["tools"]}
        injected = {t["id"]: t["snippet"] for t in c.get(
            snippet_url.format(id=fx["admin_key_id"]),
            params={"model": model, "include_params": True}).json()["tools"]}

        # Option off by default: a pinned model still renders the plain #123 snippets.
        assert "temperature" not in plain["opencode"] and "Pinned" not in plain["codex"]
        # On: OpenCode options + Codex native keys + the example body.
        options = json.loads(injected["opencode"])["provider"]["llm-router"]["models"][model]["options"]
        assert options == pinned
        assert 'model_reasoning_effort = "high"' in injected["codex"]
        assert "model_max_output_tokens = 64" in injected["codex"]
        assert "temperature=0.6" in injected["codex"]
        body = json.loads(injected["openai-compatible"].split("-d '", 1)[1].rsplit("}'", 1)[0] + "}")
        assert body["temperature"] == 0.6

        # Opt-in on a model with nothing pinned → byte-identical to the plain call.
        fx_bare = _seed_fixture(f"bare-{tag}")
        bare_plain = c.get(snippet_url.format(id=fx["admin_key_id"]),
                           params={"model": str(fx_bare["public_model"])}).json()["tools"]
        bare_on = c.get(snippet_url.format(id=fx["admin_key_id"]),
                        params={"model": str(fx_bare["public_model"]), "include_params": True}).json()["tools"]
        assert [t["snippet"] for t in bare_plain] == [t["snippet"] for t in bare_on]

        # Scoping mirrors the model pages: a normal user cannot lift pins off an admin-owned
        # server — the request degrades to "nothing pinned", not to a leak or a 404.
        user = TestClient(app)
        _login_as(user, str(fx["username"]), "passw0rd123")
        stranger = user.get(snippet_url.format(id=fx["user_key_id"]),
                            params={"model": model, "include_params": True}).json()["tools"]
        assert [t["snippet"] for t in stranger] == list(plain.values())


# --------------------------------------------------------------------------- SSR config page
def test_key_config_page():
    _ensure_admin()
    tag = uuid.uuid4().hex[:8]
    fx = _seed_fixture(tag)

    with TestClient(app) as c:
        _login(c)
        page = c.get(f"/keys/{fx['user_key_id']}/config")  # admin reaches any key
        assert page.status_code == 200
        html = page.text
        assert "opencode.json" in html  # per-tool placement notes
        assert "config.toml" in html
        assert "$LLM_ROUTER_API_KEY" in html
        # The first live catalog model is baked in as <server>/<model_id>, scoped like the catalog.
        assert str(fx["public_model"]) in html
        assert "http://testserver/v1" in html  # derived base shows up in the snippets

        # The keys table links every active key to its config page.
        keys_html = c.get("/keys").text
        assert f'href="/keys/{fx["user_key_id"]}/config">Config</a>' in keys_html

        # ?base_url= rewrites the page; an invalid override falls back to the derived base.
        over = c.get(f"/keys/{fx['user_key_id']}/config", params={"base_url": "https://alt.example"}).text
        assert "https://alt.example/v1" in over
        fallback = c.get(f"/keys/{fx['user_key_id']}/config", params={"base_url": "not a url"}).text
        assert "http://testserver/v1" in fallback

        # A revoked key's page warns that its snippets will not authenticate.
        revoked_page = c.get(f"/keys/{fx['revoked_key_id']}/config").text
        assert "This key is revoked" in revoked_page

        # Owner scoping + anonymous redirect.
        user = TestClient(app)
        _login_as(user, str(fx["username"]), "passw0rd123")
        assert user.get(f"/keys/{fx['user_key_id']}/config").status_code == 200
        deny = user.get(f"/keys/{fx['admin_key_id']}/config", follow_redirects=False)
        assert deny.status_code == 303
        assert deny.headers["location"] == "/keys"
        anon = TestClient(app)
        redirect = anon.get(f"/keys/{fx['user_key_id']}/config", follow_redirects=False)
        assert redirect.status_code == 303
        assert redirect.headers["location"] == "/login"


def test_key_config_page_params_toggle():
    _ensure_admin()
    tag = uuid.uuid4().hex[:8]
    pinned = {"temperature": 0.6, "max_tokens": 64}
    fx = _seed_fixture(tag, pinned=json.dumps(pinned))

    with TestClient(app) as c:
        _login(c)
        plain = c.get(f"/keys/{fx['admin_key_id']}/config").text
        injected = c.get(f"/keys/{fx['admin_key_id']}/config", params={"include_params": "1"}).text

        # The baked catalog model's pins land only when the box is on.
        assert "model_max_output_tokens = 64" not in plain
        assert "model_max_output_tokens = 64" in injected
        assert "temperature=0.6" in injected  # comment line for keys Codex has no config key for
        assert "&#34;models&#34;" in injected  # OpenCode options block (autoescaped in the page)
        assert "and its pinned generation params" in injected  # intro states what happened

        # The checkbox reflects the applied state, and the base_url override survives alongside it.
        checkbox = re.compile(r'name="include_params" value="1"\s+checked')
        assert not checkbox.search(plain)
        assert checkbox.search(injected)
        both = c.get(f"/keys/{fx['admin_key_id']}/config",
                     params={"include_params": "1", "base_url": "https://alt.example"}).text
        assert "https://alt.example/v1" in both and "model_max_output_tokens = 64" in both
