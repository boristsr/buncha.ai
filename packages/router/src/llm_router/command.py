"""Generated agent Docker command (§10.3, decision D2)."""
from __future__ import annotations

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


def generate_docker_command(
    settings: Settings,
    tunnel_token: str,
    engine_url: str,
    request: Request | None = None,
) -> str:
    router_url = tunnel_ws_url(settings, request)
    return (
        f"docker run -d --name {settings.agent_container_name} --restart unless-stopped \\\n"
        "  --network host \\\n"
        f'  -e ROUTER_URL="{router_url}" \\\n'
        f'  -e TUNNEL_TOKEN="{tunnel_token}" \\\n'
        f'  -e ENGINE_URL="{engine_url}" \\\n'
        f"  {settings.agent_image}"
    )
