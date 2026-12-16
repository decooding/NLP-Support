"""FastAPI Application factory and Lifespan model warming."""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from support_dispatcher.api.routes import router
from support_dispatcher.core.config import Settings, ValidationError
from support_dispatcher.infrastructure.storage import TicketStorage, Conflict
from support_dispatcher.pipeline.orchestrator import DispatcherPipeline
from support_dispatcher.preprocessing.cleaner import Preprocessor
from support_dispatcher.resilience.circuit_breaker import CircuitBreaker
from support_dispatcher.review.queue import ReviewQueue
from support_dispatcher.routing.router import DispatchRouter
from support_dispatcher.system1.engine import LayaClassifierEngine
from support_dispatcher.system2.client import GeminiClient

logger = logging.getLogger(__name__)


def setup_components(app: FastAPI, settings: Settings | None = None) -> None:
    """Pre-configures app.state pipeline and storage for both ASGI lifespan and serverless environments."""
    st = settings or Settings()
    sys1 = LayaClassifierEngine(
        model_path=st.S1_MODEL_PATH,
        min_confidence=st.LAYA_MIN_CONFIDENCE,
        max_concurrency=st.LAYA_MAX_CONCURRENCY,
        model_name=st.LAYA_MODEL_NAME,
        device=st.LAYA_DEVICE,
        remote_url=st.LAYA_REMOTE_URL,
        remote_timeout=st.LAYA_REMOTE_TIMEOUT_SECONDS,
    )

    sys2 = GeminiClient(
        mode=st.SYSTEM2_MODE,
        api_key=st.GEMINI_API_KEY,
        model_name=st.GEMINI_MODEL,
        timeout=st.GEMINI_TIMEOUT_SECONDS,
        max_retries=st.GEMINI_MAX_RETRIES,
    )

    cb = CircuitBreaker(
        failure_threshold=st.CIRCUIT_BREAKER_FAILURE_THRESHOLD,
        recovery_timeout=st.CIRCUIT_BREAKER_RECOVERY_TIMEOUT_SECONDS,
    )

    if st.ENVIRONMENT == "production" and st.SYSTEM2_MODE == "mock":
        raise ValueError("Mock System 2 is restricted to development and test")
    if st.INTEGRATION_TOKEN and st.INTEGRATION_TOKEN == st.OPERATOR_TOKEN:
        raise ValueError("Use separate operator and integration credentials")
    candidate = LayaClassifierEngine(model_path=st.S1_CANDIDATE_PATH) if st.S1_CANDIDATE_PATH else None

    if st.ENVIRONMENT == "production":
        for engine in (sys1, candidate):
            if engine and engine.model and engine.model.data.get("demo", True):
                raise ValueError("Production cannot use demonstration weights")

    storage = TicketStorage(st.DATABASE_PATH)
    review_queue = ReviewQueue(storage)
    pipeline = DispatcherPipeline(
        settings=st,
        system1_engine=sys1,
        system2_client=sys2,
        circuit_breaker=cb,
        preprocessor=Preprocessor(cache_ttl_seconds=st.DEDUPLICATION_CACHE_TTL_SECONDS),
        router=DispatchRouter(),
        review_queue=review_queue,
        storage=storage,
        candidate=candidate,
    )

    app.state.pipeline = pipeline
    app.state.settings = st
    app.state.ticket_storage = storage
    app.state.review_queue = review_queue


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Manages application lifecycle: single load of models and warm-up."""
    if not hasattr(app.state, "pipeline") or app.state.pipeline is None:
        setup_components(app, app.state.settings)
    try:
        await app.state.pipeline.system1.initialize()
        if app.state.pipeline.candidate:
            await app.state.pipeline.candidate.initialize()
        logger.info("Application initialized successfully.")
        yield
    finally:
        app.state.ticket_storage.close()
        app.state.pipeline = None


def create_app(settings: Settings | None = None) -> FastAPI:
    """Factory creating and configuring the FastAPI instance."""
    app = FastAPI(
        title="Smart Support Dispatcher",
        description="High-performance dual-system ticket classifier & router",
        version="0.1.0",
        lifespan=lifespan,
    )
    setup_components(app, settings)
    app.add_exception_handler(Conflict, handle_conflict)
    app.add_exception_handler(ValidationError, handle_invalid_ticket)
    app.include_router(router)
    return app


async def handle_invalid_ticket(request: Request, exc: Exception) -> JSONResponse:
    """Return a client error for blank or unusable ticket input."""
    return JSONResponse(status_code=422, content={"detail": str(exc)})


async def handle_conflict(request: Request, exc: Exception) -> JSONResponse:
    return JSONResponse(status_code=409, content={"detail": str(exc)})
