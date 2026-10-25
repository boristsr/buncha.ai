"""Client-config snippet generator for common tools (#123).

Ready-to-paste configs for popular OpenAI-compatible clients (OpenCode, Codex, Claude Code,
Open WebUI, generic OpenAI SDK/curl) pointed at this router with a chosen client key. The
secret of a key is shown once at creation and never recoverable, so every snippet references
the key through one environment variable (``LLM_ROUTER_API_KEY``) instead of embedding it:
paste the ``export`` line once and every tool authenticates.

Each template carries ``{base}``/``{model}``/``{key_export}`` tokens substituted by
:func:`render_snippets`. Token replacement (not ``str.format``) keeps the literal ``{…}`` of
JSON bodies and OpenCode's ``{env:VAR}`` interpolation intact.

#151 adds an opt-in injection of the model's pinned generation params (#150 store, read via
:func:`llm_router.genparams.stored_params`) into the three tools that carry per-model
generation options: OpenCode gets them under the provider's ``models`` block, Codex gets the
keys its config actually understands (the rest as a comment — unknown config.toml keys make
Codex reject the file), and the generic OpenAI block merges them into the example request
body. Without params passed, the new tokens render empty: snippets stay byte-identical.
"""
from __future__ import annotations

import json
import textwrap
from typing import Any
from urllib.parse import urlparse

from fastapi import Request
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..config import Settings
from ..genparams import stored_params
from ..models import Server, ServerModel, User

# Shown where a concrete model id belongs when the caller did not name one; the snippets
# themselves tell the user how to list the ids the key can actually use.
MODEL_PLACEHOLDER = "MODEL_ID"

_KEY_EXPORT = 'export LLM_ROUTER_API_KEY="<paste the key secret shown once at creation>"'

_TOOLS: list[dict[str, str]] = [
    {
        "id": "opencode",
        "label": "OpenCode",
        "note": (
            "Save as opencode.json (project root or ~/.config/opencode/opencode.json). Models are "
            "auto-discovered from /v1/models; pick them in OpenCode as llm-router/<model-id>. "
            "The config interpolates LLM_ROUTER_API_KEY — export it first."
        ),
        "snippet": """{
  "$schema": "https://opencode.ai/config.json",
  "provider": {
    "llm-router": {
      "npm": "@ai-sdk/openai-compatible",
      "name": "LLM Router",
      "options": {
        "baseURL": "{base}/v1",
        "apiKey": "{env:LLM_ROUTER_API_KEY}"
      }{params_block}
    }
  }
}""",
    },
    {
        "id": "codex",
        "label": "Codex CLI",
        "note": (
            "Add the provider block to ~/.codex/config.toml. wire_api=\"responses\" matches this "
            "router's /v1/responses implementation; switch to \"chat\" for older Codex builds."
        ),
        "snippet": """{key_export}

# ~/.codex/config.toml
model_provider = "llm-router"
model = "{model}"  # any id from: curl -s {base}/v1/models -H "Authorization: Bearer $LLM_ROUTER_API_KEY"{codex_params}

[model_providers.llm-router]
name = "LLM Router"
base_url = "{base}/v1"
env_key = "LLM_ROUTER_API_KEY"
wire_api = "responses"  # router-native /v1/responses; use "chat" for older Codex

codex""",
    },
    {
        "id": "claude-code",
        "label": "Claude Code",
        "note": (
            "The router speaks the Anthropic Messages API natively at /v1/messages for every "
            "server declared anthropic-capable (#163) — Claude Code connects directly, no shim. "
            "Model names must be ids the router resolves for this key: GET /v1/models with an "
            "anthropic-version header lists them, and a virtual profile named as a Claude-style "
            "alias (docs/anthropic.md §10) can answer claude-* names with zero renaming."
        ),
        "snippet": """{key_export}

# Point Claude Code straight at the router's native Messages door (#163):
export ANTHROPIC_BASE_URL={base}
export ANTHROPIC_API_KEY="$LLM_ROUTER_API_KEY"
export ANTHROPIC_MODEL="{model}"
export ANTHROPIC_SMALL_FAST_MODEL="{model}"  # or a profile-alias name for Claude Code's haiku-tier picks
claude""",
    },
    {
        "id": "openwebui",
        "label": "Open WebUI",
        "note": (
            "The same two settings work under Admin Settings -> External Connections if the UI is "
            "already running; the env names are OPENAI_API_BASE_URL and OPENAI_API_KEY."
        ),
        "snippet": """{key_export}

docker run -d -p 3000:8080 \\
  -e OPENAI_API_BASE_URL="{base}/v1" \\
  -e OPENAI_API_KEY="$LLM_ROUTER_API_KEY" \\
  ghcr.io/open-webui/open-webui:main""",
    },
    {
        "id": "openai-compatible",
        "label": "Any OpenAI-compatible client",
        "note": (
            "The OpenAI SDK and most tools (Agents SDK, aider, LangChain, curl, …) read "
            "OPENAI_BASE_URL + OPENAI_API_KEY; the router's full /v1 surface is OpenAI-shaped."
        ),
        "snippet": """{key_export}
export OPENAI_BASE_URL="{base}/v1"

# list the models this key can route to:
curl -s "$OPENAI_BASE_URL/models" -H "Authorization: Bearer $LLM_ROUTER_API_KEY"

curl -s "$OPENAI_BASE_URL/chat/completions" \\
  -H "Authorization: Bearer $LLM_ROUTER_API_KEY" -H "Content-Type: application/json" \\
  -d '{example_body}'

# Python: pip install openai → `from openai import OpenAI; OpenAI()` reads both vars""",
    },
]


def client_base_url(settings: Settings, request: Request | None = None) -> str:
    """Public http(s)://… base clients should call /v1 on.

    Same derivation as the tunnel agent's ROUTER_URL (#10.3): the ``public_url`` setting first,
    then the request's own scheme/host (so the page generates what it was browsed as), then a
    localhost fallback.
    """
    base = settings.public_url
    if not base and request is not None:
        scheme = "https" if request.url.scheme in ("https", "wss") else "http"
        base = f"{scheme}://{request.url.netloc}"
    if not base:
        base = f"http://localhost:{settings.port}"
    return base.rstrip("/")


def validated_base_override(raw: str | None) -> str | None:
    """Normalize an optional ``?base_url=`` override: None when absent, ValueError if malformed."""
    if raw is None or not raw.strip():
        return None
    cleaned = raw.strip().rstrip("/")
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("base_url must be an absolute http(s) URL")
    return cleaned


async def pinned_params(db: AsyncSession, user: User, public_model: str | None) -> dict[str, Any] | None:
    """Look up a catalog model's pinned generation params (#150 store) for #151 injection.

    ``public_model`` is the ``<server>/<model-id>`` id the snippets bake in; scoping matches the
    model pages (admins see every server, normal users only their own). Returns None — and the
    snippets stay minimal — when no model is named, the id does not resolve, the row is not
    visible to this user, or nothing is pinned."""
    if not public_model:
        return None
    server_name, sep, model_id = public_model.partition("/")
    if not sep:
        return None
    stmt = (
        select(ServerModel)
        .join(Server, ServerModel.server_id == Server.id)
        .where(Server.name == server_name, ServerModel.model_id == model_id,
               Server.deleted_at.is_(None), ServerModel.deleted_at.is_(None))
    )
    if not user.is_admin:
        stmt = stmt.where(Server.owner_id == user.id)
    row = (await db.exec(stmt)).first()
    if row is None:
        return None
    return stored_params(row) or None


# Codex CLI reads exactly these generation defaults from config.toml (#151); any unknown key
# makes Codex reject the whole file, so the rest is injected as a comment instead.
_CODEX_KEYS = {"max_tokens": "model_max_output_tokens", "reasoning_effort": "model_reasoning_effort"}


def _opencode_models_block(model: str, params: dict[str, Any]) -> str:
    """,\\n      "models": {"<id>": {"options": {…}}}` — OpenCode's per-model options slot under
    the provider; indented to the template's nesting so the emitted config stays valid JSON."""
    fragment = '"models": ' + json.dumps({model: {"options": params}}, indent=2)
    return ",\n" + textwrap.indent(fragment, " " * 6)


def _codex_params_lines(params: dict[str, Any]) -> str:
    lines = [
        f"{codex_key} = {json.dumps(params[key])}"
        for key, codex_key in _CODEX_KEYS.items()
        if key in params
    ]
    rest = {k: v for k, v in params.items() if k not in _CODEX_KEYS}
    if rest:
        listed = ", ".join(f"{k}={json.dumps(v, separators=(', ', ': '))}" for k, v in rest.items())
        lines.append(
            "# Pinned on the router for this model; Codex has no config key for these, and the "
            f"router fills them in when a request omits them: {listed}"
        )
    return "".join("\n" + line for line in lines)


def _example_body(model: str, params: dict[str, Any]) -> str:
    body = json.dumps({"model": model, "messages": [{"role": "user", "content": "hello"}], **params})
    return body.replace("'", "'\\''")  # keep the shell single-quoted -d '…' intact whatever pins hold


def render_snippets(
    base_url: str, model: str | None, params: dict[str, Any] | None = None
) -> list[dict[str, str]]:
    """Render every tool snippet against a base URL, an (optional) concrete model id and
    (#151) that model's pinned generation params. Snippets support per-model generation options
    only for OpenCode/Codex/the generic curl example; with no params (or none pinned) the new
    tokens render empty and output is byte-identical to #123."""
    chosen_model = model or MODEL_PLACEHOLDER
    pinned = params or {}
    return [
        {
            "id": tool["id"],
            "label": tool["label"],
            "note": tool["note"],
            "snippet": (
                tool["snippet"]
                .replace("{base}", base_url)
                .replace("{model}", chosen_model)
                .replace("{key_export}", _KEY_EXPORT)
                .replace("{params_block}", _opencode_models_block(chosen_model, pinned) if pinned else "")
                .replace("{codex_params}", _codex_params_lines(pinned) if pinned else "")
                .replace("{example_body}", _example_body(chosen_model, pinned))
            ),
        }
        for tool in _TOOLS
    ]
