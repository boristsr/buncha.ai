"""Agent CLI entrypoint (stub — Phase 3 implements the WS tunnel client)."""
from __future__ import annotations

import os

import typer
from structlog import get_logger

app = typer.Typer(add_completion=False, help="LLM router inference-server agent.")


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
    # Phase 3: client.connect(router_url, tunnel_token) -> proxy engine_url.
    log.info("agent_stub", router_url=router_url, engine_url=engine_url,
             token_present=bool(os.environ.get("TUNNEL_TOKEN")))
    raise typer.Exit(code=0)


if __name__ == "__main__":
    app()
