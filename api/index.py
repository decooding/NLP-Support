"""Vercel Serverless Function entry point for Smart Support Dispatcher & Ticketing System."""

import asyncio
import os
import sys
from pathlib import Path

from fastapi import Request

api_dir = Path(__file__).resolve().parents[1] / "src"
if str(api_dir) not in sys.path:
    sys.path.insert(0, str(api_dir))

from support_dispatcher.api.app import create_app  # noqa: E402
from support_dispatcher.core.config import Settings  # noqa: E402


def vercel_settings() -> Settings:
    settings = Settings()
    if os.getenv("VERCEL_ENV") in {"preview", "production"}:
        settings.ENVIRONMENT = "production"
    # Neon injects a pooled URI into this project's Preview environment.
    if "NLP_DATABASE_URL" in os.environ:
        uri = os.environ["NLP_DATABASE_URL"].strip()
        if not uri.startswith(("postgresql://", "postgres://")):
            raise ValueError("NLP_DATABASE_URL must be a PostgreSQL URI")
        settings.DATABASE_PATH = uri
    elif os.getenv("VERCEL_ENV") == "preview" and "DATABASE_PATH" not in settings.model_fields_set:
        # Preview instances have no writable project directory or shared local disk.
        settings.DATABASE_PATH = ":memory:"
    return settings


app = create_app(vercel_settings())
warmup_lock = asyncio.Lock()


@app.middleware("http")
async def normalize_vercel_path(request: Request, call_next):
    """Normalizes path rewritten by Vercel from /api/index.py/$1 to the original path."""
    path = request.scope.get("path", "")
    for prefix in ["/api/index.py", "/api/index"]:
        if path.startswith(prefix):
            new_path = path[len(prefix) :] or "/"
            request.scope["path"] = new_path
            break
    # Some ASGI hosts omit lifespan events. Warm up before first use.
    if app.state.pipeline and not app.state.pipeline.system1.is_ready:
        async with warmup_lock:
            if not app.state.pipeline.system1.is_ready:
                await app.state.pipeline.system1.initialize()
    return await call_next(request)


@app.get("/")
def root_status() -> dict[str, str]:
    """Root status endpoint for Vercel deployment."""
    return {"status": "healthy", "service": "Smart Support Dispatcher & Ticketing System"}
