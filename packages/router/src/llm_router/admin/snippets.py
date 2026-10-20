"""Client-config snippet generator for common tools (#123).

Ready-to-paste configs for popular OpenAI-compatible clients (OpenCode, Codex, Claude Code,
Open WebUI, generic OpenAI SDK/curl) pointed at this router with a chosen client key. The
secret of a key is shown once at creation and never recoverable, so every snippet references
the key through one environment variable (``LLM_ROUTER_API_KEY``) instead of embedding it:
paste the ``export`` line once and every tool authenticates.

Each template carries ``{base}``/``{model}``/``{key_export}`` tokens substituted by
:func:`render_snippets`. Token replacement (not ``str.format``) keeps the literal ``{…}`` of
JSON bodies and OpenCode's ``{env:VAR}`` interpolation intact.
"""
from __future__ import annotations

from urllib.parse import urlparse

from fastapi import Request

from ..config import Settings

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
      }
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
model = "{model}"  # any id from: curl -s {base}/v1/models -H "Authorization: Bearer $LLM_ROUTER_API_KEY"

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
            "Claude Code speaks Anthropic's Messages API; this router serves the OpenAI wire APIs, "
            "so a translation shim sits between them. LiteLLM (third-party — verify flags against "
            "its docs) serves Anthropic-style /v1/messages and forwards to the OpenAI backend."
        ),
        "snippet": """{key_export}

# 1. Run the shim (LiteLLM proxy, third-party) in front of the router:
pip install 'litellm[proxy]'
litellm --model openai/{model} --api_base {base}/v1 --api_key "$LLM_ROUTER_API_KEY"

# 2. Point Claude Code at the shim (default: http://localhost:4000):
export ANTHROPIC_BASE_URL=http://localhost:4000
export ANTHROPIC_AUTH_TOKEN="<litellm master key>"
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
  -d '{"model": "{model}", "messages": [{"role": "user", "content": "hello"}]}'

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


def render_snippets(base_url: str, model: str | None) -> list[dict[str, str]]:
    """Render every tool snippet against a base URL and (optionally) a concrete model id."""
    chosen_model = model or MODEL_PLACEHOLDER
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
            ),
        }
        for tool in _TOOLS
    ]
