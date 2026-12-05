"""FastAPI application: the API and orchestrator.

Always-on and small. It accepts Start clicks, serves the live progress
stream, records approvals and streams the chat. The expensive agent work
happens in the worker, which scales from zero.
"""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from . import db
from .config import get_settings
from .routers import chat, data, health, runs

log = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)-7s %(name)s %(message)s",
    )
    settings = get_settings()
    log.info(
        "jobpilot api starting: env=%s claude_mode=%s storage=%s auth=%s",
        settings.env,
        settings.gateway.mode,
        settings.storage_backend,
        "required" if settings.require_auth else "single-user",
    )
    await db.migrate()
    if not settings.require_auth:
        await db.ensure_user(settings.single_user_id, settings.single_user_email or None)
    yield
    await db.close_pool()


app = FastAPI(
    title="JobPilot",
    version="0.1.0",
    description=(
        "A multi-agent job-search platform: find matching roles, build an "
        "ATS-friendly resume, and apply — each step on approval."
    ),
    lifespan=lifespan,
)

settings = get_settings()
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(health.router, prefix="/api")
app.include_router(runs.router, prefix="/api")
app.include_router(data.router, prefix="/api")
app.include_router(chat.router, prefix="/api")


@app.exception_handler(Exception)
async def unhandled(request: Request, exc: Exception) -> JSONResponse:
    """Return something a UI can show, and keep the stack trace in the logs."""
    log.exception("unhandled error on %s %s", request.method, request.url.path)
    return JSONResponse(
        status_code=500,
        content={"detail": f"{type(exc).__name__}: {exc}"},
    )


@app.get("/")
async def root() -> dict[str, str]:
    return {
        "name": "JobPilot",
        "docs": "/docs",
        "health": "/api/healthz",
        "status": "/api/status",
    }
