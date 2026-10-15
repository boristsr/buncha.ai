"""FastAPI app factory + lifespan + health endpoints (§16.1, §13)."""
from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from . import models
from .admin import api as admin_api
from .admin import servers as admin_servers
from .admin import web as admin_web
from .bootstrap import bootstrap_admin
from .config import get_settings
from .db import dispose_engine, get_engine
from .logging_config import configure_logging, get_logger
from .tunnel import endpoint as tunnel_endpoint

STATIC_DIR = Path(__file__).resolve().parent / "static"

# Readiness flag — flipped false on SIGTERM/drain so /readyz goes unhealthy (§13).
_state = {"ready": False}


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    configure_logging(settings.log_level)
    log = get_logger("lifespan")

    if settings.secret_is_ephemeral:
        log.warning(
            "ephemeral_secret",
            note="LLM_ROUTER_SECRET_KEY not set; sessions will not survive a restart",
        )

    engine = get_engine()
    # Dev convenience: ensure tables exist. Alembic (`alembic upgrade head`) is the
    # production migration path; create_all is idempotent and harmless alongside it.
    async with engine.begin() as conn:
        await conn.run_sync(models.SQLModel.metadata.create_all)

    await bootstrap_admin()

    _state["ready"] = True
    log.info("startup_complete", data_dir=str(settings.data_dir))
    yield
    _state["ready"] = False
    log.info("shutdown_begin", draining=True)
    await dispose_engine()
    log.info("shutdown_complete")


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(title=settings.app_name, version="0.1.0", lifespan=lifespan)

    @app.get("/healthz")
    async def healthz():
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz():
        if not _state["ready"]:
            return JSONResponse({"status": "draining"}, status_code=503)
        return {"status": "ready"}

    app.include_router(tunnel_endpoint.router)
    app.include_router(admin_api.router)
    app.include_router(admin_servers.router)
    app.include_router(admin_web.router)  # SSR pages (mounted last: "/" catch-all)

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    return app


app = create_app()


def run() -> None:
    settings = get_settings()
    uvicorn.run(
        "llm_router.main:app",
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level.lower(),
    )


if __name__ == "__main__":
    run()
