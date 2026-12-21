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
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai import models
from buncha_ai.admin.snippets import (
    MODEL_PLACEHOLDER,
    PROVIDER_LABEL_BASE,
    PROVIDER_LABEL_MAX_LEN,
    ClientModel,
    base_netloc,
    client_base_url,
    model_context,
    provider_label,
    render_snippets,
    validated_base_override,
)
from buncha_ai.auth.tokens import generate_client_key, hash_token
from buncha_ai.config import Settings, get_settings
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import (
    ClientKey,
    ConnectMode,
    Server,
    ServerModel,
    ShareScope,
    User,
    VirtualProfile,
    utcnow,
)
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]

TOOL_IDS = ["opencode", "opencode-v2", "codex", "claude-code", "openwebui", "openai-compatible"]


@pytest.fixture(autouse=True)
def _unnamed_instance():
    """Pin the instance name for this file, because #580 made the provider label derive from it.

    `get_settings()` is process-cached and `server_name` is runtime-editable, so a file that ran earlier
    decides what this one's snippets carry — `test_anonymous_access` imports settings naming itself
    "imported", and every assertion below then looked for a provider called `buncha-ai-imported`. The
    literal `buncha-ai` in the assertions is the blank-name case;
    `test_a_named_instance_renames_the_provider_it_generates` covers the other one.
    """
    settings = get_settings()
    original = settings.server_name
    settings.server_name = ""
    yield
    settings.server_name = original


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
    levels: str | None = None,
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
                                meta_json=meta or "{}",
                                reasoning_levels_json=levels or "{}")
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
    options = opencode["provider"]["buncha-ai"]["options"]
    assert options["baseURL"] == "http://router.test:8000/v1"
    # OpenCode interpolates the env var; the secret itself never lands in the config file.
    assert options["apiKey"] == "{env:BUNCHA_AI_API_KEY}"

    # #350: the same provider in the shape OpenCode 2 reads (`providers`/`package`/`settings`).
    v2 = json.loads(by_id["opencode-v2"]["snippet"])
    provider = v2["providers"]["buncha-ai"]
    assert provider["package"] == "@ai-sdk/openai-compatible"
    assert provider["settings"] == options
    assert provider["name"] == "buncha.ai"
    assert provider["settings"]["baseURL"] == "http://router.test:8000/v1"

    codex = by_id["codex"]["snippet"]
    assert 'model = "cfgsrv-7/llama-3"' in codex
    assert 'base_url = "http://router.test:8000/v1"' in codex
    # The router implements /v1/responses, so the native Codex wire API is the default.
    assert 'wire_api = "responses"' in codex

    # #163: Claude Code connects directly — the Messages door speaks its wire, no shim.
    claude_snip = by_id["claude-code"]["snippet"]
    assert "ANTHROPIC_BASE_URL=http://router.test:8000" in claude_snip
    assert 'ANTHROPIC_API_KEY="$BUNCHA_AI_API_KEY"' in claude_snip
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
        assert "BUNCHA_AI_API_KEY" in tool["snippet"]
        assert "sk-lr-" not in tool["snippet"]


def test_snippets_use_placeholder_when_no_model_named():
    joined = "\n".join(t["snippet"] for t in render_snippets("http://router.test", None))
    assert MODEL_PLACEHOLDER in joined
    # Token replacement leaves no unsubstituted template tokens behind (#151's, #350's and #580's included).
    for token in ("{base}", "{model}", "{provider}", "{key_export}", "{models_block}", "{models_v2_block}",
                  "{codex_params}", "{example_body}", "{context_note}"):
        assert token not in joined


# --------------------------------------------------------------------------- the provider label (#580)
# #586 ruling 4: one derived label, `buncha-ai-<instance name>`, at every snippet site. It is the one
# name in a generated config the user has to read and, when it is wrong, type by hand — so the tests here
# are about what the label can *be*, not only about where it is printed.

def test_a_blank_instance_name_yields_the_bare_label():
    """An instance with no name of its own has nothing to append, and `buncha-ai` is what existing
    deployments already have pasted into their configs."""
    assert provider_label("") == PROVIDER_LABEL_BASE
    assert provider_label(None) == PROVIDER_LABEL_BASE
    assert provider_label("   ") == PROVIDER_LABEL_BASE


def test_the_instance_name_is_appended_to_the_label():
    assert provider_label("router.example") == "buncha-ai-router.example"


def test_every_character_a_toml_bare_key_cannot_hold_becomes_a_hyphen():
    """`server_name` is free text (#346 made it branding), and the label is a TOML bare key.

    A space in `model_providers.Studio Mac` breaks Codex's parser outright. Runs collapse to one hyphen
    and the ends are trimmed, so padding in the name cannot produce `-My-Box-`.
    """
    assert provider_label("Studio Mac.") == "buncha-ai-Studio-Mac"
    assert provider_label("  My  Box  ") == "buncha-ai-My-Box"
    assert provider_label("Mi×box") == "buncha-ai-Mi-box"
    assert provider_label("gpu/edge 2") == "buncha-ai-gpu-edge-2"


def test_a_dot_in_the_instance_name_cannot_nest_the_toml_table():
    """The one case a slug rule would have let through, and the reason this transform is stricter.

    `names.SLUG_RE` allows a dot. TOML reads `[model_providers.buncha.ai-router.example]` as table nesting — a
    table `buncha` containing `ai-router.example` — so Codex sees no provider and no error, only a config that
    does not exist. Dots therefore become hyphens, and the test checks what the parser actually built
    rather than what the string looks like.
    """
    label = provider_label("buncha.ai-router.example")
    assert label == "buncha-ai-buncha-ai-router.example", label

    codex = _codex_toml(_snippets(provider=label)["codex"])
    assert list(codex["model_providers"]) == [label], "one provider table, not a nested pair"
    assert codex["model_providers"][label]["base_url"] == "http://router.test:8000/v1"


def test_a_name_with_nothing_typeable_left_falls_back_to_the_bare_label():
    """A name that survives no ASCII at all gets the base label rather than a name nobody can type.

    A TOML bare key is `[A-Za-z0-9_-]+`, so `日本` has no legal rendering. Choosing the fallback here is
    what makes it a decision rather than something a reader discovers when a branded instance's config
    comes back shorter than expected.
    """
    assert provider_label("日本") == PROVIDER_LABEL_BASE
    assert provider_label("...") == PROVIDER_LABEL_BASE


def test_a_long_instance_name_is_cut_at_a_length_a_person_can_use():
    """`server_name` has no length limit; a config key is something you read and retype."""
    label = provider_label("n" * 200)
    assert label == f"{PROVIDER_LABEL_BASE}-{'n' * PROVIDER_LABEL_MAX_LEN}"
    assert len(label) == len(PROVIDER_LABEL_BASE) + 1 + PROVIDER_LABEL_MAX_LEN
    # Truncation happens on the name, not on the whole label, so the brand prefix is never cut off.
    assert label.startswith(f"{PROVIDER_LABEL_BASE}-")


def test_the_generated_codex_block_parses_as_toml_with_one_provider():
    """The snippet is pasted into a real `config.toml`, so 'looks right' is not the check.

    `model_provider` and `[model_providers.<x>]` are two spellings of one name: if they disagree Codex
    resolves nothing and says only that the provider is missing.
    """
    label = provider_label("Cfg Node")
    codex = _codex_toml(_snippets(provider=label)["codex"])
    assert codex["model_provider"] == label
    assert list(codex["model_providers"]) == [label]
    assert codex["model_providers"][label]["env_key"] == "BUNCHA_AI_API_KEY"


def test_all_four_snippet_sites_name_the_same_provider():
    """Four templates, one label: the OpenCode card, the v2 card, and the two Codex lines."""
    label = provider_label("Cfg Node")
    by_id = _snippets(provider=label)
    assert list(json.loads(by_id["opencode"])["provider"]) == [label]
    assert list(json.loads(by_id["opencode-v2"])["providers"]) == [label]
    codex = _codex_toml(by_id["codex"])
    assert codex["model_provider"] == label
    assert list(codex["model_providers"]) == [label]


def test_the_label_defaults_to_this_instances_name_when_not_passed():
    """`render_snippets` derives from `server_name` when the caller does not name a label, so the SSR
    page and the REST endpoint cannot print a different provider from each other."""
    by_id = _snippets(provider="buncha-ai-Passed")
    assert list(json.loads(by_id["opencode"])["provider"]) == ["buncha-ai-Passed"]

    assert provider_label(Settings(server_name="Page Box").server_name) == "buncha-ai-Page-Box"


def test_a_named_instance_renames_the_provider_it_generates():
    """The wiring the four snippet sites share: `server_name` → `provider_label` → every card.

    The unit tests above pass a label explicitly; this one passes none and lets the app derive it, which
    is what the Config page and `GET /admin/api/v1/keys/{id}/snippets` really do. The space in the name is
    deliberate: the label an operator reads has to be the label their config parses.
    """
    _ensure_admin()
    tag = uuid.uuid4().hex[:8]
    fx = _seed_fixture(tag)
    label = "buncha-ai-Page-Box"

    settings = get_settings()
    original = settings.server_name
    settings.server_name = "Page Box"
    try:
        with TestClient(app) as c:
            _login(c)
            tools = {t["id"]: t["snippet"] for t in
                     c.get(f"/admin/api/v1/keys/{fx['admin_key_id']}/snippets").json()["tools"]}
            assert list(json.loads(tools["opencode"])["provider"]) == [label]
            assert list(json.loads(tools["opencode-v2"])["providers"]) == [label]
            codex = _codex_toml(tools["codex"])
            assert codex["model_provider"] == label
            assert list(codex["model_providers"]) == [label]

            # The page is what an operator copies, so it is checked in the same breath as the API.
            page = c.get(f"/keys/{fx['admin_key_id']}/config").text
            assert list(json.loads(_pre_snippet(page, "opencode"))["provider"]) == [label]
            assert list(json.loads(_pre_snippet(page, "opencode-v2"))["providers"]) == [label]
    finally:
        settings.server_name = original


def _snippets(model: str = "cfgsrv-7/llama-3", provider: str | None = None) -> dict[str, str]:
    """Rendered snippets as `id -> snippet`, which is what most of these tests actually index into."""
    return {t["id"]: t["snippet"] for t in render_snippets("http://router.test:8000", model, provider=provider)}


def _codex_toml(snippet: str) -> dict:
    """Parse the Codex snippet's TOML body exactly as pasted.

    The snippet starts with a shell `export` line and then the `~/.codex/config.toml` body, so the TOML
    part is everything after that first line — which is what `tomllib` is asked to read, comment lines and
    all. Nothing is stripped first: a snippet whose last line is not valid TOML is a config a user cannot
    paste, so letting `tomllib.loads` raise on it is the point (#590 removed the stray `codex` line that
    used to make this raise, and `test_no_snippet_ends_with_its_own_tool_id` is what keeps it from coming
    back).
    """
    import tomllib

    return tomllib.loads(snippet.split("\n", 1)[1].rstrip("\n"))


def test_no_snippet_ends_with_its_own_tool_id():
    """The typo #590 fixed, guarded rather than re-asserted.

    Both templates closed their triple-quoted string with the tool id glued to the delimiter, which reads
    as a stray `codex` / `claude` line: for Codex that is not a cosmetic problem, because a bare word is
    not valid TOML and `~/.codex/config.toml` is rejected whole. The Codex block is parsed as TOML by
    every other test here, so the real guard is that the tail is gone from every snippet, including the
    shell-shaped ones where a stray line would be a stray command.
    """
    for tool_id, snippet in _snippets().items():
        tail = snippet.rstrip("\n").split("\n")[-1].strip()
        assert tail not in (tool_id, tool_id.split("-")[0]), (
            f"the {tool_id} snippet ends with {tail!r}: the tool id glued to the closing delimiter "
            "lands in the file the user pastes"
        )
        assert tail, f"the {tool_id} snippet ends with a blank line"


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
    assert opencode["provider"]["buncha-ai"]["models"]["cfgsrv-7/llama-3"]["options"] == PINNED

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
    models = json.loads(with_models["opencode"])["provider"]["buncha-ai"]["models"]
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
    v2 = json.loads(with_models["opencode-v2"])["providers"]["buncha-ai"]["models"]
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
    assert json.loads(without["opencode"])["provider"]["buncha-ai"]["models"] == {
        "gpu1/llama-3:8b": {"options": PINNED}}
    assert "models" not in json.loads(without["opencode-v2"])["providers"]["buncha-ai"]


# --------------------------------------------------------------------------- #503: thinking variants


def _card(levels: list[str], off: bool, *, reasoning: bool | None = True) -> dict[str, Any]:
    """The v2 entry for one advertised id carrying `levels`, in the engine's own spellings."""
    return ClientModel(public_id="gpu1/m", name="m", context=None, tool_call=None,
                       reasoning=reasoning, vision=None, audio=None,
                       levels=levels, levels_off=off).opencode_v2_entry()


def test_a_card_with_levels_offers_them_in_the_engines_own_spelling():
    """#503: the picker gets the menu, spelled exactly as the engine will be asked for it.

    Before this, a router-served reasoning model reached OpenCode as `{"supported": true}` and the
    operator hand-wrote the levels into their own config. `effort` is what turns that verdict into
    `#low` / `#medium` variants, and the strings are forwarded unchanged rather than normalised:
    OpenCode turns a variant id into the wire value it sends, so a rename here would need a mapping
    back that nobody measured.
    """
    entry = _card(["low", "medium", "xhigh"], False)
    assert entry["capabilities"]["reasoning"] == {
        "supported": True, "effort": ["low", "medium", "xhigh"]}


def test_a_toggle_only_appears_where_an_off_spelling_is_evidenced():
    """`toggle` is the card's word for "thinking can be turned off", so it is only written on proof.

    `off` arrives from #502's derived `supports_off` — the menu containing the off-spelling — and the
    spelling itself is *not* repeated in `effort`. Both keys describe one fact, and a picker offering
    `#none` beside a thinking-off switch would be the same doubled fact the accessor refused to store.
    """
    assert _card(["low", "medium"], True)["capabilities"]["reasoning"] == {
        "supported": True, "effort": ["low", "medium"], "toggle": True}
    assert "toggle" not in _card(["low", "medium"], False)["capabilities"]["reasoning"]


def test_a_model_this_router_would_refuse_for_thinking_offers_no_menu():
    """The menu is only offered where the request it implies would actually be routed.

    A request carrying `reasoning_effort` requires the `reasoning` capability
    (`proxy/requirements.py:145`, `:280`), so a row whose capability says `false` has its thinking
    requests refused by this router. A menu beside that would be the picker advertising a variant the
    router turns away — a worse half-fact than the one #502 exists to remove, because here the router
    would have advertised it itself.

    The schema agrees for a separate reason: `Config.Model.Reasoning` is an `anyOf` of
    `{supported: false}` standing **alone** and `{supported: true, toggle?, effort?}`, both with
    `additionalProperties: false`. Siblings are not inert there; they invalidate the entry. Measured
    precedent for what an invalid entry costs: a half-filled `limit` deleted the model from the picker
    rather than losing the number (#193).
    """
    entry = _card(["low", "high"], True, reasoning=False)
    assert entry["capabilities"]["reasoning"] == {"supported": False}
    assert set(entry["capabilities"]["reasoning"]) == {"supported"}


def test_a_model_with_nothing_known_still_says_nothing():
    """#64's silence survives: no levels read, no capability flag, no `reasoning` block at all.

    Absence is not denial, and writing `{"supported": false}` here would tell OpenCode a model does
    not think on the strength of nobody having asked it.
    """
    assert ClientModel(public_id="gpu1/m", name=None, context=None, tool_call=None,
                       reasoning=None, vision=None, audio=None).opencode_v2_entry() == {}


def test_v1_cannot_carry_the_menu_at_all_so_stays_a_boolean():
    """The menu lands in v2 only: v1's shape has nowhere to put levels (#503).

    `ProviderConfig.models.<id>` offers `reasoning` as a plain boolean, and its `variants` map takes
    only `{disabled: true|false}` — it configures or switches off variants the provider already knows,
    and cannot define one. So there is no honest v1 rendering, and the v1 card keeps exactly the
    boolean it had. An operator on the v1 shape gets the verdict, not the menu.
    """
    model = ClientModel(public_id="gpu1/m", name=None, context=None, tool_call=None,
                        reasoning=True, vision=None, audio=None,
                        levels=["low", "medium"], levels_off=True)
    v1 = model.opencode_entry()
    assert v1 == {"reasoning": True}
    assert "variants" not in v1


def test_a_declared_menu_reaches_the_card_through_the_walk_from_the_stored_row():
    """End to end: the column #502 added is what #503's card is built from.

    Everything above tests the emission; this tests that `catalog_models` reads the right thing, since
    the pool rule and the provenance both live in that walk and not in `ClientModel`.
    """
    _ensure_admin()
    tag = uuid.uuid4().hex[:8]
    fx = _seed_fixture(tag, shared=True, profile=True, caps='{"reasoning": true}',
                       levels=json.dumps({"levels": ["none", "low", "medium", "xhigh"],
                                          "default": "medium", "source": "declared"}))
    model, profile_id = str(fx["public_model"]), f"{fx['username']}/{fx['profile_name']}"
    user = TestClient(app)
    _login_as(user, str(fx["username"]), "passw0rd123")
    # The user's own key, so the catalog holds both the concrete id and the profile over it. The
    # admin's key routes the shared server but not somebody else's pool, exactly as routing does.
    tools = user.get(f"/admin/api/v1/keys/{fx['user_key_id']}/snippets",
                     params={"include_models": True}).json()["tools"]
    v2 = json.loads(next(t for t in tools if t["id"] == "opencode-v2")["snippet"])
    cards = v2["providers"]["buncha-ai"]["models"]
    assert cards[model]["capabilities"]["reasoning"] == {
        "supported": True, "effort": ["low", "medium", "xhigh"], "toggle": True}
    # The off-spelling is a toggle, not a variant, and `default` has no field in the shape at all.
    assert "none" not in cards[model]["capabilities"]["reasoning"]["effort"]
    assert "default" not in json.dumps(cards[model])
    # A pool id goes through the same rule: one member, so the menu is its member's menu.
    assert cards[profile_id]["capabilities"]["reasoning"] == {
        "supported": True, "effort": ["low", "medium", "xhigh"], "toggle": True}
    # v1 keeps the boolean it always had — the shape has nowhere for levels to go.
    v1 = json.loads(next(t for t in tools if t["id"] == "opencode")["snippet"])
    assert v1["provider"]["buncha-ai"]["models"][model]["reasoning"] is True


def test_include_models_on_a_key_that_routes_nothing_still_renders_the_other_tools():
    with_models = {t["id"]: t["snippet"] for t in
                   render_snippets("http://r.test", "gpu1/gone", None, [])}
    plain = {t["id"]: t["snippet"] for t in render_snippets("http://r.test", "gpu1/gone")}
    assert json.loads(with_models["opencode"])["provider"]["buncha-ai"]["models"] == {}
    assert json.loads(with_models["opencode-v2"])["providers"]["buncha-ai"]["models"] == {}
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


# --------------------------------------------------------------------------- #709: the window in the config

_WINDOW = "# context window: 131072 tokens — the figure GET /v1/models reports for this id"


def test_the_window_of_the_baked_model_is_in_the_cards_that_can_hold_it():
    """#709: a config that names a model says how much that model can hold.

    The number decides what a client may send, and until now the only place to read it was the page
    the config was copied from — the dropdown beside each id (#391). A pasted `config.toml` or a
    shell block can carry a comment, so that is where it goes.

    The two OpenCode cards are the exception, and the test pins both halves of it: the figure is
    absent, and the JSON still parses. Their `limit` wants a context *and* an output ceiling no engine
    reports, and a half-filled `limit` was measured (#193) to drop the model from the picker entirely
    — a missing number beats a deleted model.
    """
    catalog = [ClientModel(public_id="gpu1/llama-3:8b", name="Llama 3 8B", context=131072,
                           tool_call=True, reasoning=False, vision=False, audio=None)]
    by_id = {t["id"]: t["snippet"] for t in
             render_snippets("http://r.test", "gpu1/llama-3:8b", None, catalog,
                             context=model_context(catalog, "gpu1/llama-3:8b"))}
    for tool in ("codex", "claude-code", "openwebui", "openai-compatible"):
        assert _WINDOW in by_id[tool], f"the {tool} card prints no window"
        # The line is a comment in each of those formats, not a stray statement the shell or the
        # TOML parser has to make sense of.
        assert any(line.startswith("# context window:") for line in by_id[tool].split("\n"))
    assert _codex_toml(by_id["codex"])["model"] == "gpu1/llama-3:8b"
    for tool in ("opencode", "opencode-v2"):
        assert "context" not in by_id[tool]
        json.loads(by_id[tool])


def test_a_window_nobody_reported_prints_no_line():
    """#64's silence, kept: an engine that published no window is not a model with a zero one.

    The absence is also what preserves the older contract — a card that printed nothing before this
    line exists prints nothing now, so `include_models` off and a model with no reported figure render
    exactly what #123 wrote.
    """
    catalog = [ClientModel(public_id="gpu1/m", name=None, context=None, tool_call=None,
                           reasoning=None, vision=None, audio=None)]
    assert model_context(catalog, "gpu1/m") is None
    assert model_context(catalog, "gpu1/absent") is None  # an id the catalog does not hold
    assert model_context([], None) is None                # nothing baked into the snippets
    rendered = render_snippets("http://r.test", "gpu1/m", None, catalog,
                               context=model_context(catalog, "gpu1/m"))
    assert not [t for t in rendered if "context window" in t["snippet"]]
    assert "{context_note}" not in "".join(t["snippet"] for t in rendered)


def test_the_config_page_and_the_rest_route_both_print_the_window():
    """The figure an operator reads is the same one the page's dropdown and `GET /v1/models` give.

    End to end from the stored row: `ServerModel.context_length` discovery wrote is what reaches the
    pasted config, so a stale or invented number cannot appear in either surface.
    """
    _ensure_admin()
    tag = uuid.uuid4().hex[:8]
    fx = _seed_fixture(tag, context=8192)
    with TestClient(app) as c:
        _login(c)
        # The REST route bakes a model only when asked for one, so the window line follows the same
        # rule: no `?model=`, no model, nothing to name.
        tools = {t["id"]: t["snippet"] for t in
                 c.get(f"/admin/api/v1/keys/{fx['admin_key_id']}/snippets",
                       params={"model": str(fx["public_model"])}).json()["tools"]}
        bare = c.get(f"/admin/api/v1/keys/{fx['admin_key_id']}/snippets").json()["tools"]
        page = c.get(f"/keys/{fx['admin_key_id']}/config").text
    assert "# context window: 8192 tokens" in tools["codex"]
    assert not any("context window" in t["snippet"] for t in bare)
    assert "# context window: 8192 tokens" in _pre_snippet(page, "codex")
    # The dropdown still carries it beside the id, which is where a reader picks the model from.
    assert "8192" in _model_select(page)


def test_the_opencode_notes_say_the_model_list_is_a_snapshot():
    """#721: the question behind it was "how do we make OpenCode auto-discover models?".

    It cannot, for a custom OpenAI-compatible provider — which both notes already said — but that
    only half-answers a reader who has just pasted the file. The half they needed is what happens
    the next day: a model added to the router does not appear in a config already sitting in
    `~/.config/opencode`, so the instruction is to re-generate and paste again.

    Pinning the meaning rather than the sentence, because the false claim this ticket was filed
    against ("OpenCode discovers the models") is the thing that must not come back.
    """
    notes = {t["id"]: t["note"] for t in render_snippets("http://r.test", None)}
    for tool in ("opencode", "opencode-v2"):
        note = notes[tool]
        assert "discovers nothing" in note or "does not discover" in note, \
            f"the {tool} note no longer says OpenCode discovers nothing here"
        assert "snapshot" in note and ("re-generate" in note or "paste again" in note), \
            f"the {tool} note does not tell the reader what to do when the catalog changes"


def test_base_url_derivation_and_override_validation():
    # public_url setting first, trailing slash trimmed…
    assert client_base_url(Settings(public_url="https://omni.example/")) == "https://omni.example"
    # …then the localhost fallback when neither setting nor request is available.
    assert client_base_url(Settings(public_url=None, port=8123)) == "http://localhost:8123"
    # The host a base names is what an override has to match, and a port is part of that host.
    assert base_netloc("https://omni.example") == "omni.example"
    assert base_netloc("http://localhost:8123") == "localhost:8123"

    assert validated_base_override(None) is None
    assert validated_base_override("  https://x.example/ ") == "https://x.example"
    for bad in ("x.example", "ftp://x.example", "/only/a/path"):
        try:
            validated_base_override(bad)
        except ValueError:
            continue
        raise AssertionError(f"expected ValueError for {bad!r}")


def test_a_base_url_override_may_not_name_another_machine():
    """#450: shape alone was not enough — the host an override names has to be this router's own.

    The snippets are copy-pasted *with a key in them*, so an override naming any host turned a link
    (``/keys/12?base_url=https://attacker.example``) into this router vouching for a snippet that
    ships that key to the author of the link. What an operator legitimately needs — naming the scheme
    and path clients should reach this host through, which a TLS-terminating proxy or a mounted
    subpath does need — stays. Naming a different machine is refused, and the refusal says where that
    belongs instead of leaving it as a query string.
    """
    own = "router.example"  # a netloc, which is what base_netloc answers and the routes pass

    # Same host, different scheme or path: accepted.
    assert validated_base_override("https://router.example/edge/", allowed_netloc=own) == \
        "https://router.example/edge"
    assert validated_base_override("http://router.example", allowed_netloc=own) == "http://router.example"
    # Hosts compare case-insensitively; a port is part of the host, not a detail of it.
    assert validated_base_override("https://ROUTER.example", allowed_netloc=own) == "https://ROUTER.example"
    try:
        validated_base_override("https://router.example:8443", allowed_netloc=own)
        raise AssertionError("a different port is a different endpoint, not the same host")
    except ValueError as exc:
        assert "router.example" in str(exc)

    for foreign in ("https://attacker.example", "https://router.example.evil.test",
                    "https://evil.test/?u=https://router.example", "http://localhost:8123"):
        try:
            validated_base_override(foreign, allowed_netloc=own)
        except ValueError as exc:
            # The reason names the host it wants, so the operator can fix the value rather than guess.
            assert own in str(exc) and "public_url" in str(exc)
            continue
        raise AssertionError(f"expected a refusal for the foreign host {foreign!r}")

    # Pinned is what the routes pass; the shape-only rule is the unit's own no-context default.
    assert validated_base_override("https://attacker.example") == "https://attacker.example"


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
            params={"base_url": "https://testserver/edge/", "model": "cfgsrv-x/llama"},
        )
        assert over.status_code == 200
        assert over.json()["base_url"] == "https://testserver/edge"  # trailing slash normalized
        codex_snippet = ({t["id"]: t["snippet"] for t in over.json()["tools"]})["codex"]
        assert 'base_url = "https://testserver/edge/v1"' in codex_snippet
        assert 'model = "cfgsrv-x/llama"' in codex_snippet
        assert c.get(snippet_url.format(id=fx["admin_key_id"]), params={"base_url": "garbage"}).status_code == 422

        # #450: an override naming somebody else's machine is refused rather than printed. The snippets
        # carry a key, so this route may not vouch for a host it does not serve; the detail names the
        # host it wants and the setting that is the right place to name another one.
        foreign = c.get(snippet_url.format(id=fx["admin_key_id"]),
                        params={"base_url": "https://attacker.example"})
        assert foreign.status_code == 422
        detail = foreign.json()["detail"]
        assert "testserver" in detail and "public_url" in detail
        # A *subdomain* of the printed host is a different host, and so is a lookalike that only
        # starts with it; both read as the same machine to a person skimming the value.
        for lookalike in ("https://testserver.evil.test", "https://evil.test/?b=http://testserver"):
            late = c.get(snippet_url.format(id=fx["admin_key_id"]), params={"base_url": lookalike})
            assert late.status_code == 422, f"{lookalike} is not this router's host"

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
        options = json.loads(injected["opencode"])["provider"]["buncha-ai"]["models"][model]["options"]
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
        listed = json.loads(on["opencode"])["provider"]["buncha-ai"]["models"]
        assert list(listed) == [model]
        assert listed[model] == {"name": "Llama 3 8B", "tool_call": True, "reasoning": False}
        assert "limit" not in on["opencode"]
        # Off is byte-identical to #123, and only the two OpenCode cards ever change.
        assert "models" not in json.loads(off["opencode"])["provider"]["buncha-ai"]
        assert "models" not in json.loads(off["opencode-v2"])["providers"]["buncha-ai"]
        for tool in ("codex", "claude-code", "openwebui", "openai-compatible"):
            assert on[tool] == off[tool]

        # The catalog follows the key, not the caller: browsing someone else's key offers what that
        # credential reaches — including its owner's virtual profile, which the admin's own key has
        # no access to and therefore does not see.
        user = TestClient(app)
        _login_as(user, str(fx["username"]), "passw0rd123")
        theirs = snippets(user, fx["user_key_id"], include_models=True)
        assert list(json.loads(theirs["opencode"])["provider"]["buncha-ai"]["models"]) == [
            model, profile_id]
        # A pool is named as the pool: its rows are members, and a member's engine name would be
        # the wrong label for the id a client pastes. Its flags are the members' (#64's merge), the
        # same verdict the listing gives for the pool.
        assert json.loads(theirs["opencode"])["provider"]["buncha-ai"]["models"][profile_id] == {
            "name": fx["profile_name"], "tool_call": True, "reasoning": False}
        assert json.loads(theirs["opencode-v2"])["providers"]["buncha-ai"]["models"][profile_id] == {
            "name": fx["profile_name"],
            "capabilities": {"tools": True, "reasoning": {"supported": False}}}

        # Pins follow the same reach: a model merely *shared* to the key's owner is one the key can
        # route, so its pinned defaults are injected rather than silently dropped (#350). Without
        # `include_models` this is still #151's block — options only.
        with_pins = snippets(user, fx["user_key_id"], model=model, include_params=True)
        assert json.loads(with_pins["opencode"])["provider"]["buncha-ai"]["models"] == {
            model: {"options": pinned}}

        # A private key stays inside its owner's servers (§6.5), so the shared server contributes
        # nothing — and its own profile still shows, because that is what GET /v1/models answers for
        # the same credential (#238: the config and the wire give one answer).
        private = snippets(user, fx["private_key_id"], include_models=True)
        assert json.loads(private["opencode"])["provider"]["buncha-ai"]["models"] == {
            profile_id: {"name": fx["profile_name"]}}
        assert json.loads(private["opencode-v2"])["providers"]["buncha-ai"]["models"] == {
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
        assert "$BUNCHA_AI_API_KEY" in html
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
        # Note: With #821's split, foreign keys now appear in the "Other accounts' keys" section
        # rather than under "Your keys", but the Config link should still be present.
        keys_html = c.get("/keys").text
        assert f'href="/keys/{fx["user_key_id"]}/config"' in keys_html

        # ?base_url= rewrites the page within the host pin #450 puts on it, and a refused value is
        # named on the page instead of vanishing: an operator must not read snippets they believe
        # carry the host they typed.
        over = c.get(f"/keys/{fx['user_key_id']}/config", params={"base_url": "https://testserver/edge"}).text
        assert "https://testserver/edge/v1" in over
        assert "Base URL override" in over  # the field itself is still there to edit

        hijack = c.get(f"/keys/{fx['user_key_id']}/config", params={"base_url": "https://attacker.example"})
        assert hijack.status_code == 200
        assert "https://attacker.example/v1" not in hijack.text, "the refused host must not reach a snippet"
        assert "attacker.example" in hijack.text  # named, so the reader sees what was refused and why
        assert "http://testserver/v1" in hijack.text  # the base actually printed is this router's own
        fallback = c.get(f"/keys/{fx['user_key_id']}/config", params={"base_url": "not a url"}).text
        assert "http://testserver/v1" in fallback
        assert "absolute http(s) URL" in fallback  # malformed is refused out loud too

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

        # The checkbox reflects the applied state, and the base_url override survives alongside it —
        # within the host pin #450 puts on that override, so the override here names this router's own
        # host with a path, not somebody else's host.
        checkbox = re.compile(r'name="include_params" value="1"\s+checked')
        assert not checkbox.search(plain)
        assert checkbox.search(injected)
        both = c.get(f"/keys/{fx['admin_key_id']}/config",
                     params={"include_params": "1", "base_url": "https://testserver/edge"}).text
        assert "https://testserver/edge/v1" in both and "model_max_output_tokens = 64" in both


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
        entry = json.loads(_pre_snippet(merged, "opencode"))["provider"]["buncha-ai"]["models"][model]
        assert entry == {"name": f"cfgmodel-{tag}", "tool_call": True, "options": pinned}
        # The v2 card has no options slot to put them in, so it stays definitions-only.
        assert json.loads(_pre_snippet(merged, "opencode-v2"))["providers"]["buncha-ai"]["models"] == {
            model: {"name": f"cfgmodel-{tag}", "capabilities": {"tools": True}}}
