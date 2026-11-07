"""#123: client-config snippet generator (+ #151: opt-in injection of pinned generation params,
+ #350: the model definitions OpenCode's picker actually needs, scoped to the key's catalog).

Template units (OpenCode v1 and v2/Codex/Claude Code/Open WebUI/generic OpenAI), base-URL derivation
and ``?base_url=`` validation, the REST endpoint (``GET /admin/api/v1/keys/{id}/snippets``) with its
owner-or-admin scoping, and the SSR ``/keys/{id}/config`` page — including which model the snippets
bake, now chosen from the ids **the key** can route rather than the viewer's own lowest-id model.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import uuid
from html import unescape as html_unescape

from fastapi.testclient import TestClient
from sqlmodel import select

from llm_router import models
from llm_router.admin.snippets import (
    MODEL_PLACEHOLDER,
    ClientModel,
    client_base_url,
    render_snippets,
    validated_base_override,
)
from llm_router.auth.tokens import generate_client_key, hash_token
from llm_router.config import Settings
from llm_router.db import get_engine, get_session_factory
from llm_router.main import app
from llm_router.models import (
    ClientKey,
    ConnectMode,
    Server,
    ServerModel,
    ShareScope,
    User,
    VirtualProfile,
    utcnow,
)
from llm_router.security import hash_password

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]

TOOL_IDS = ["opencode", "opencode-v2", "codex", "claude-code", "openwebui", "openai-compatible"]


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


def _pre_snippet(html: str, tool_id: str) -> str:
    """A rendered snippet as the page shows it, unescaped so it can be parsed as JSON (#350).

    The card's ``<pre>`` is the only place the config text exists, so reading it back is how a test
    checks what an operator would actually paste — including that the two OpenCode cards stay valid
    JSON after the models block is spliced in.
    """
    block = re.search(rf'<pre class="cmd" id="sn-{tool_id}">(.*?)</pre>', html, re.S)
    assert block, f"no snippet card for {tool_id}"
    return html_unescape(block.group(1))


def _model_select(html: str) -> str:
    """The config page's own model dropdown, isolated from every other `<select>` on the page.

    #353's follow-up added a language control to the page chrome, so the document now holds a select
    per language it ships alongside this one. Counting `<option>`s across the whole page would then
    measure the locales this build has catalogs for rather than the models this key can route, which
    is exactly what the assertion below is about.
    """
    block = re.search(r'<select name="model">.*?</select>', html, re.S)
    assert block, "the config page renders no model select"
    return block.group(0)


def _seed_fixture(
    tag: str,
    pinned: str | None = None,
    *,
    shared: bool = False,
    profile: bool = False,
    caps: str | None = None,
    context: int | None = None,
    meta: str | None = None,
) -> dict[str, object]:
    """One normal user, a direct server with a discovered model (so the config page can bake in
    a real ``<server>/<model>`` id), and keys: admin-owned, user-owned, user-owned revoked, and a
    user-owned private one. Server rows are tombstoned by the conftest teardown, so later tests see
    a clean catalog; usernames/ids are uuid-tagged to stay unique within the session.
    ``pinned`` (#151) stores generation params on the model row.
    #350's knobs: ``shared`` puts the server in everyone's authorized set, so a key owned by the
    normal user can route it; ``profile`` adds that user's virtual profile over the same model;
    ``caps``/``context``/``meta`` are what the listing reads to say what an id may claim (#64, #84).
    """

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
                share_scope=ShareScope.all if shared else ShareScope.owner,
            )
            session.add(server)
            await session.commit()
            await session.refresh(server)
            model = ServerModel(server_id=server.id, model_id=f"cfgmodel-{tag}",
                                params_json=pinned or "{}",
                                capabilities_json=caps or "{}",
                                context_length=context,
                                meta_json=meta or "{}")
            session.add(model)

            if profile:
                session.add(
                    VirtualProfile(
                        owner_id=user.id,
                        name=f"cfgprofile-{tag}",
                        entries_json=json.dumps([{"model": model.model_id}]),
                    )
                )

            def mk_key(user_id: int, name: str, *, private: bool = False) -> ClientKey:
                return ClientKey(
                    user_id=user_id,
                    name=name,
                    key_hash=hash_token(generate_client_key()),
                    key_prefix="sk-lr-cfg",
                    privacy_mode=private,
                )

            k_admin = mk_key(admin.id, f"admin-key-{tag}")
            k_user = mk_key(user.id, f"owner-key-{tag}")
            k_gone = mk_key(user.id, f"gone-key-{tag}")
            k_gone.revoked_at = utcnow()
            k_private = mk_key(user.id, f"private-key-{tag}", private=True)
            session.add_all([k_admin, k_user, k_gone, k_private])
            await session.commit()
            for row in (k_admin, k_user, k_gone, k_private):
                await session.refresh(row)
            return {
                "username": user.username,
                "admin_key_id": k_admin.id,
                "user_key_id": k_user.id,
                "revoked_key_id": k_gone.id,
                "private_key_id": k_private.id,
                "profile_name": f"cfgprofile-{tag}" if profile else None,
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

    # #350: the same provider in the shape OpenCode 2 reads (`providers`/`package`/`settings`).
    v2 = json.loads(by_id["opencode-v2"]["snippet"])
    provider = v2["providers"]["llm-router"]
    assert provider["package"] == "@ai-sdk/openai-compatible"
    assert provider["settings"] == options
    assert provider["name"] == "LLM Router"
    assert provider["settings"]["baseURL"] == "http://router.test:8000/v1"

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
    # Token replacement leaves no unsubstituted template tokens behind (#151's and #350's included).
    for token in ("{base}", "{model}", "{key_export}", "{models_block}", "{models_v2_block}",
                  "{codex_params}", "{example_body}"):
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


# #350: what the catalog renders into. A `None` flag means the router has never been told (#64).
CATALOG = [
    ClientModel(public_id="gpu1/llama-3:8b", name="Llama 3 8B", context=8192,
                tool_call=True, reasoning=False, vision=False, audio=None),
    ClientModel(public_id="gpu1/bare-model", name=None, context=None,
                tool_call=None, reasoning=None, vision=None, audio=None),
    ClientModel(public_id="alice/fast-chat", name="fast-chat", context=4096,
                tool_call=None, reasoning=True, vision=True, audio=True),
]


def test_include_models_writes_every_id_the_key_can_address():
    with_models = {t["id"]: t["snippet"] for t in
                   render_snippets("http://r.test", "gpu1/llama-3:8b", PINNED, CATALOG)}
    without = {t["id"]: t["snippet"] for t in
               render_snippets("http://r.test", "gpu1/llama-3:8b", PINNED)}

    # The v1 card gets the whole catalog, in the listing's order, as one `models` block: the pinned
    # options merge into the baked model's own entry rather than becoming a second block (#350 step 2).
    models = json.loads(with_models["opencode"])["provider"]["llm-router"]["models"]
    assert list(models) == [m.public_id for m in CATALOG]
    assert models["gpu1/llama-3:8b"]["options"] == PINNED
    assert models["gpu1/llama-3:8b"]["name"] == "Llama 3 8B"

    # #64's rule is the one that matters here: an unreported flag is left out, because OpenCode
    # turns a model's tools and attachments *off* on an explicit false.
    assert models["gpu1/bare-model"] == {}
    assert models["gpu1/llama-3:8b"]["tool_call"] is True
    assert models["gpu1/llama-3:8b"]["reasoning"] is False
    assert models["gpu1/llama-3:8b"]["attachment"] is False
    # The window is deliberately absent: OpenCode's `limit` wants context *and* output, and the
    # router never learns an engine's maximum output — measured, a half-filled limit drops the
    # model from the picker entirely.
    assert "limit" not in with_models["opencode"] and "context" not in with_models["opencode"]

    # The v2 card says the same facts in that shape's vocabulary, and carries no options slot.
    v2 = json.loads(with_models["opencode-v2"])["providers"]["llm-router"]["models"]
    assert list(v2) == [m.public_id for m in CATALOG]
    assert v2["alice/fast-chat"]["capabilities"] == {
        "input": ["text", "image", "audio"], "reasoning": {"supported": True}}
    assert v2["gpu1/llama-3:8b"]["capabilities"] == {"tools": True, "input": ["text"],
                                                    "reasoning": {"supported": False}}
    assert v2["gpu1/bare-model"] == {}
    assert "options" not in json.dumps(v2)

    # Only OpenCode's two cards change; everything else is byte-identical with or without the list,
    # and asking for nothing keeps exactly the #123/#151 output: the v1 card's block is still the
    # one-model options block, and the v2 card carries no `models` map at all.
    for tool in ("codex", "claude-code", "openwebui", "openai-compatible"):
        assert with_models[tool] == without[tool]
    assert json.loads(without["opencode"])["provider"]["llm-router"]["models"] == {
        "gpu1/llama-3:8b": {"options": PINNED}}
    assert "models" not in json.loads(without["opencode-v2"])["providers"]["llm-router"]


def test_include_models_on_a_key_that_routes_nothing_still_renders_the_other_tools():
    with_models = {t["id"]: t["snippet"] for t in
                   render_snippets("http://r.test", "gpu1/gone", None, [])}
    plain = {t["id"]: t["snippet"] for t in render_snippets("http://r.test", "gpu1/gone")}
    assert json.loads(with_models["opencode"])["provider"]["llm-router"]["models"] == {}
    assert json.loads(with_models["opencode-v2"])["providers"]["llm-router"]["models"] == {}
    # No pins and no catalog → no `models` key at all, which is what #123 wrote.
    assert "models" not in plain["opencode"] and "models" not in plain["opencode-v2"]
    for tool in ("codex", "claude-code", "openwebui", "openai-compatible"):
        assert with_models[tool] == plain[tool]


def test_no_snippet_promises_model_auto_discovery():
    """#350's premise: OpenCode lists nothing for a custom provider, so no note may claim it does."""
    notes = "\n".join(t["note"] + t["snippet"] for t in render_snippets("http://r.test", "s/m", None, CATALOG))
    assert "auto-discover" not in notes.lower()
    assert "auto-discover" not in "\n".join(t["note"] for t in
                                            render_snippets("http://r.test", "s/m")).lower()
    assert "not discover models" in notes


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
        codex_snippet = ({t["id"]: t["snippet"] for t in over.json()["tools"]})["codex"]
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

        # Scoping is the **key's** reach, not the caller's inventory (#350): the normal user's key
        # cannot route the admin-owned server at all, so its snippet degrades to "nothing pinned"
        # rather than leaking a foreign server's defaults or 404ing.
        user = TestClient(app)
        _login_as(user, str(fx["username"]), "passw0rd123")
        stranger = user.get(snippet_url.format(id=fx["user_key_id"]),
                            params={"model": model, "include_params": True}).json()["tools"]
        assert [t["snippet"] for t in stranger] == list(plain.values())


# --------------------------------------------------------------------------- REST include_models (#350)
def test_snippets_rest_include_models_lists_the_ids_the_key_can_address():
    _ensure_admin()
    tag = uuid.uuid4().hex[:8]
    pinned = {"temperature": 0.6}
    fx = _seed_fixture(tag, pinned=json.dumps(pinned), shared=True, profile=True,
                       caps='{"tools": true, "reasoning": false}', context=8192,
                       meta=json.dumps({"name": "Llama 3 8B"}))
    model = str(fx["public_model"])
    profile_id = f"{fx['username']}/{fx['profile_name']}"
    snippet_url = "/admin/api/v1/keys/{id}/snippets"

    def snippets(client: TestClient, key_id: object, **params: object) -> dict[str, str]:
        tools = client.get(snippet_url.format(id=key_id), params=params).json()["tools"]
        assert [t["id"] for t in tools] == TOOL_IDS
        return {t["id"]: t["snippet"] for t in tools}

    with TestClient(app) as c:
        _login(c)
        off = snippets(c, fx["admin_key_id"], model=model)
        on = snippets(c, fx["admin_key_id"], model=model, include_models=True)

        # The admin's own key routes its own server only: the concrete id, with the engine's name
        # and the router's capability flags, and no window OpenCode would reject.
        listed = json.loads(on["opencode"])["provider"]["llm-router"]["models"]
        assert list(listed) == [model]
        assert listed[model] == {"name": "Llama 3 8B", "tool_call": True, "reasoning": False}
        assert "limit" not in on["opencode"]
        # Off is byte-identical to #123, and only the two OpenCode cards ever change.
        assert "models" not in json.loads(off["opencode"])["provider"]["llm-router"]
        assert "models" not in json.loads(off["opencode-v2"])["providers"]["llm-router"]
        for tool in ("codex", "claude-code", "openwebui", "openai-compatible"):
            assert on[tool] == off[tool]

        # The catalog follows the key, not the caller: browsing someone else's key offers what that
        # credential reaches — including its owner's virtual profile, which the admin's own key has
        # no access to and therefore does not see.
        user = TestClient(app)
        _login_as(user, str(fx["username"]), "passw0rd123")
        theirs = snippets(user, fx["user_key_id"], include_models=True)
        assert list(json.loads(theirs["opencode"])["provider"]["llm-router"]["models"]) == [
            model, profile_id]
        # A pool is named as the pool: its rows are members, and a member's engine name would be
        # the wrong label for the id a client pastes. Its flags are the members' (#64's merge), the
        # same verdict the listing gives for the pool.
        assert json.loads(theirs["opencode"])["provider"]["llm-router"]["models"][profile_id] == {
            "name": fx["profile_name"], "tool_call": True, "reasoning": False}
        assert json.loads(theirs["opencode-v2"])["providers"]["llm-router"]["models"][profile_id] == {
            "name": fx["profile_name"],
            "capabilities": {"tools": True, "reasoning": {"supported": False}}}

        # Pins follow the same reach: a model merely *shared* to the key's owner is one the key can
        # route, so its pinned defaults are injected rather than silently dropped (#350). Without
        # `include_models` this is still #151's block — options only.
        with_pins = snippets(user, fx["user_key_id"], model=model, include_params=True)
        assert json.loads(with_pins["opencode"])["provider"]["llm-router"]["models"] == {
            model: {"options": pinned}}

        # A private key stays inside its owner's servers (§6.5), so the shared server contributes
        # nothing — and its own profile still shows, because that is what GET /v1/models answers for
        # the same credential (#238: the config and the wire give one answer).
        private = snippets(user, fx["private_key_id"], include_models=True)
        assert json.loads(private["opencode"])["provider"]["llm-router"]["models"] == {
            profile_id: {"name": fx["profile_name"]}}
        assert json.loads(private["opencode-v2"])["providers"]["llm-router"]["models"] == {
            profile_id: {"name": fx["profile_name"]}}


# --------------------------------------------------------------------------- SSR config page
def test_key_config_page():
    _ensure_admin()
    tag = uuid.uuid4().hex[:8]
    fx = _seed_fixture(tag)

    with TestClient(app) as c:
        _login(c)
        page = c.get(f"/keys/{fx['admin_key_id']}/config")
        assert page.status_code == 200
        html = page.text
        assert "opencode.json" in html  # per-tool placement notes
        assert "config.toml" in html
        assert "$LLM_ROUTER_API_KEY" in html
        # The baked model comes from the key's catalog: this key's owner is the server's owner, so
        # its first addressable id is <server>/<model_id> (#350 replaces "the viewer's lowest id").
        assert str(fx["public_model"]) in html
        assert "http://testserver/v1" in html  # derived base shows up in the snippets
        # An admin reading a key whose owner reaches nothing gets the placeholder and the reason,
        # not a snippet built from the admin's own servers (#350: a config describes its credential).
        foreign = c.get(f"/keys/{fx['user_key_id']}/config").text
        assert MODEL_PLACEHOLDER in foreign
        assert "routes to no models" in foreign
        assert str(fx["public_model"]) not in foreign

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


# --------------------------------------------------------------------------- #350: the selector and the model list
def test_key_config_page_offers_the_models_this_key_can_address():
    _ensure_admin()
    tag = uuid.uuid4().hex[:8]
    fx = _seed_fixture(tag, shared=True, profile=True, context=8192,
                       meta=json.dumps({"name": "Llama 3 8B"}))
    model = str(fx["public_model"])
    profile_id = f"{fx['username']}/{fx['profile_name']}"

    with TestClient(app) as c:
        _login(c)
        # The admin's own key reaches its server but not the other account's profile, so its page
        # offers one id; the normal user's key offers both, because that credential can route both.
        mine = c.get(f"/keys/{fx['admin_key_id']}/config").text
        # Counted inside the model select, not across the page: the top bar's language control
        # (#353's follow-up) contributes one option per language this build ships, so a page-wide
        # count would measure the locales rather than this key's catalog.
        model_select = _model_select(mine)
        assert model_select.count("<option value=") == 1, model_select
        assert f'<option value="{model}" selected>' in mine
        assert "8192 context" in mine  # the window is shown for the operator, never written to the config

        user = TestClient(app)
        _login_as(user, str(fx["username"]), "passw0rd123")
        theirs = user.get(f"/keys/{fx['user_key_id']}/config").text
        assert f'<option value="{model}" selected>' in theirs
        assert f'<option value="{profile_id}">' in theirs
        assert "Llama 3 8B" in theirs  # the engine's own name beside the id in the dropdown

        # ?model= re-bakes the snippets around the chosen id — every tool, not only OpenCode.
        picked = user.get(f"/keys/{fx['user_key_id']}/config", params={"model": profile_id}).text
        assert f'<option value="{profile_id}" selected>' in picked
        assert f'ANTHROPIC_MODEL=&#34;{profile_id}&#34;' in picked
        assert f'model = &#34;{profile_id}&#34;' in picked
        assert f"model <code>{profile_id}</code>" in picked  # the intro names what was baked

        # An id outside this key's catalog is printed as asked and named as unroutable, not swapped.
        stranger = user.get(f"/keys/{fx['user_key_id']}/config",
                            params={"model": "someone-else/model"}).text
        assert "is not a model this key can address" in stranger
        assert "someone-else/model" in stranger


def test_key_config_page_include_models_toggle():
    _ensure_admin()
    tag = uuid.uuid4().hex[:8]
    pinned = {"temperature": 0.6}
    fx = _seed_fixture(tag, pinned=json.dumps(pinned), shared=True, caps='{"tools": true}')
    model = str(fx["public_model"])

    with TestClient(app) as c:
        _login(c)
        plain = c.get(f"/keys/{fx['user_key_id']}/config").text
        listed = c.get(f"/keys/{fx['user_key_id']}/config", params={"include_models": "1"}).text

        # The box is the only thing that writes the list, and it is off by default: the admin reading
        # the user's key sees both OpenCode cards without a `models` block until they ask (#123).
        assert "&#34;models&#34;" not in plain
        assert "&#34;models&#34;" in listed
        assert f"&#34;{model}&#34;" in listed
        assert "&#34;tool_call&#34;: true" in listed  # the router's verdict (#64), not a guess
        assert "&#34;limit&#34;" not in listed        # omitted because OpenCode would reject a half-filled one
        assert "needs both a context and an output figure" in listed  # the page says why it is absent
        assert "&#34;providers&#34;" in listed  # the v2 card is on the page beside the v1 one

        checkbox = re.compile(r'name="include_models" value="1"\s+checked')
        assert not checkbox.search(plain)
        assert checkbox.search(listed)

        # Both options together: the baked model's entry carries its definition *and* its pins in one
        # object, so the config never gains a second `models` key.
        merged = c.get(f"/keys/{fx['user_key_id']}/config",
                       params={"include_models": "1", "include_params": "1"}).text
        assert merged.count("&#34;models&#34;") == 2  # one per OpenCode card
        entry = json.loads(_pre_snippet(merged, "opencode"))["provider"]["llm-router"]["models"][model]
        assert entry == {"name": f"cfgmodel-{tag}", "tool_call": True, "options": pinned}
        # The v2 card has no options slot to put them in, so it stays definitions-only.
        assert json.loads(_pre_snippet(merged, "opencode-v2"))["providers"]["llm-router"]["models"] == {
            model: {"name": f"cfgmodel-{tag}", "capabilities": {"tools": True}}}
