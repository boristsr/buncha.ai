"""Generated agent Docker command (§10.3, decision D2)."""
from __future__ import annotations

import re
from urllib.parse import urlparse

from fastapi import Request

from .config import Settings


def tunnel_ws_url(settings: Settings, request: Request | None = None) -> str:
    """Public wss://…/tunnel URL for the agent's ROUTER_URL."""
    base = settings.public_url
    if not base and request is not None:
        scheme = "https" if request.url.scheme in ("https", "wss") else "http"
        base = f"{scheme}://{request.url.netloc}"
    if not base:
        base = f"http://localhost:{settings.port}"
    parsed = urlparse(base)
    scheme = "wss" if parsed.scheme in ("https", "wss") else "ws"
    return f"{scheme}://{parsed.netloc}/tunnel"


def _sanitize_container_part(value: str) -> str:
    """Coerce a server friendly name into a docker-legal name segment.

    Docker container names match ``[a-zA-Z0-9][a-zA-Z0-9_.-]*``; anything else becomes a
    dash, runs collapse, and leading/trailing separators are trimmed. Returns "" if nothing
    usable remains so the caller can fall back to the id alone.
    """
    cleaned = re.sub(r"[^a-zA-Z0-9_.-]+", "-", value).strip("-_.")
    if cleaned and not cleaned[0].isalnum():  # must start with an alphanumeric
        cleaned = cleaned.lstrip("-_.")
    return cleaned


def container_name(settings: Settings, server_name: str | None, server_id: int | None) -> str:
    """Container name for the generated command: ``<base>-<sanitized name>-<id>``.

    The unique id is appended so two servers that reuse a friendly name still get distinct,
    docker-legal ``--name`` values. With no server context (e.g. a bare command preview) the
    base name is used unchanged.
    """
    base = settings.tunnel_container_name
    if server_name is None and server_id is None:
        return base
    parts = [base]
    if server_name:
        sanitized = _sanitize_container_part(server_name)
        if sanitized:
            parts.append(sanitized)
    if server_id is not None:
        parts.append(str(server_id))
    return "-".join(parts)


def generate_docker_command(
    settings: Settings,
    tunnel_token: str,
    engine_url: str,
    request: Request | None = None,
    server_name: str | None = None,
    server_id: int | None = None,
) -> str:
    router_url = tunnel_ws_url(settings, request)
    name = container_name(settings, server_name, server_id)
    return (
        f"docker run -d --name {name} --restart unless-stopped \\\n"
        "  --network host \\\n"
        f'  -e ROUTER_URL="{router_url}" \\\n'
        f'  -e TUNNEL_TOKEN="{tunnel_token}" \\\n'
        f'  -e ENGINE_URL="{engine_url}" \\\n'
        f"  {settings.tunnel_image}"
    )
