"""FastAPI app factory + lifespan + health endpoints (§16.1, §13)."""
from __future__ import annotations

from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from . import models
from .config import get_settings
from .db import dispose_engine, get_engine
from .logging_config import configure_logging, get_logger

# Readiness flag — flipped false on SIGTERM/drain so /readyz goes unhealthy (§13).
_state = {"ready": False}


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    configure_logging(settings.log_level)
    log = get_logger("lifespan")

    engine = get_engine()
    # Dev convenience: ensure tables exist. Alembic (`alembic upgrade head`) is the
    # production migration path; create_all is idempotent and harmless alongside it.
    async with engine.begin() as conn:
        await conn.run_sync(models.SQLModel.metadata.create_all)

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
