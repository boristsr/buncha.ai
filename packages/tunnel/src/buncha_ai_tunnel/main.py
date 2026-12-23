"""Agent CLI entrypoint (§16.3)."""
from __future__ import annotations

import asyncio

import typer
from structlog import get_logger

from .client import connect_and_run, redact_url

app = typer.Typer(add_completion=False, help="buncha.ai inference-server agent.")


@app.callback()
def _main() -> None:
    """Outbound WebSocket tunnel client + local engine proxy."""


@app.command()
def run(
    router_url: str = typer.Option(..., "--router-url", envvar="ROUTER_URL", help="wss://router/tunnel"),
    tunnel_token: str = typer.Option(..., "--tunnel-token", envvar="TUNNEL_TOKEN"),
    engine_url: str = typer.Option("http://127.0.0.1:8000", "--engine-url", envvar="ENGINE_URL"),
) -> None:
    log = get_logger("agent")
    log.info("agent_start", router_url=redact_url(router_url), engine_url=redact_url(engine_url))
    try:
        asyncio.run(connect_and_run(router_url, tunnel_token, engine_url))
    except KeyboardInterrupt:
        log.info("agent_stopped")
        raise typer.Exit(code=0) from None


if __name__ == "__main__":
    app()
