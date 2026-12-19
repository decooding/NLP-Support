"""One shared cascade for both endpoints, with durable idempotency."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
import uuid

from pydantic import ValidationError

from support_dispatcher.core.config import Settings, CircuitBreakerOpenError, FallbackError
from support_dispatcher.domain.models import (
    ClassificationResult, Prediction, ProcessingSource, Ticket, TicketCategory, TicketRecord, TicketStatus,
)
from support_dispatcher.infrastructure.storage import MEMORY_VERSION, TicketStorage, text_hash, Conflict
from support_dispatcher.observability.metrics import (
    FALLBACK_REQUESTS_TOTAL, SYSTEM1_LATENCY_SECONDS, SYSTEM2_LATENCY_SECONDS,
    TICKET_REQUESTS_TOTAL, DECISIONS, generate_trace_id, log_audit_event,
)
from support_dispatcher.pipeline.policy import accepted
from support_dispatcher.preprocessing.cleaner import Preprocessor
from support_dispatcher.resilience.circuit_breaker import CircuitBreaker
from support_dispatcher.review.queue import ReviewQueue
from support_dispatcher.routing.router import DispatchRouter
from support_dispatcher.system1.engine import LayaClassifierEngine
from support_dispatcher.system2.client import GeminiClient

logger = logging.getLogger(__name__)


class DispatcherPipeline:
    def __init__(self, settings: Settings, system1_engine: LayaClassifierEngine,
                 system2_client: GeminiClient, circuit_breaker: CircuitBreaker,
                 preprocessor: Preprocessor, router: DispatchRouter, review_queue: ReviewQueue,
                 storage: TicketStorage | None = None,
                 candidate: LayaClassifierEngine | None = None) -> None:
        self.settings, self.system1, self.system2 = settings, system1_engine, system2_client
        self.circuit_breaker, self.preprocessor = circuit_breaker, preprocessor
        self.router, self.review_queue = router, review_queue
        self.storage = storage or TicketStorage()
        self.candidate = candidate

    async def process_ticket(self, ticket: Ticket, trace_id: str | None = None) -> ClassificationResult:
        text = self.preprocessor.validate_and_clean(ticket)
        fingerprint = text_hash(text)
        key = ticket.ticket_id
        owner = uuid.uuid4().hex
        tid = trace_id or generate_trace_id()
        ttl = 30 + self.settings.SYSTEM2_TOTAL_BUDGET_SECONDS + self.settings.LAYA_REMOTE_TIMEOUT_SECONDS
        deadline = time.monotonic() + ttl
        while True:
            claim = self.storage.reserve(key, fingerprint, owner, ttl)
            if isinstance(claim, TicketRecord):
                return ClassificationResult(ticket_id=key, category=claim.category,
                    confidence=claim.confidence, source=claim.source, status=claim.status,
                    trace_id=tid, model_version=claim.model_version, duplicate=True,
                    reason="duplicate", draft_reply=claim.draft_reply)
            if claim:
                break
            if time.monotonic() >= deadline:
                raise Conflict("Still processing. Retry this ticket ID")
            await asyncio.sleep(0.04)
        try:
            category = self.storage.confirmed_category(fingerprint)
            if category is None:
                result = await self._predict(key, text, tid)
            else:
                review = category == TicketCategory.OTHER
                result = ClassificationResult(
                    ticket_id=key, trace_id=tid, category=category, confidence=None,
                    model_version=MEMORY_VERSION,
                    source=ProcessingSource.MANUAL if review else ProcessingSource.MEMORY,
                    status=TicketStatus.PENDING_MANUAL_REVIEW if review else TicketStatus.ROUTED,
                    reason="memory_review" if review else "confirmed_memory",
                )
            if self.settings.SHADOW_ONLY and result.status == TicketStatus.ROUTED:
                result.reason = "shadow_" + result.reason
                result.source = ProcessingSource.MANUAL
                result.status = TicketStatus.PENDING_MANUAL_REVIEW
            self.storage.finish(ticket.model_copy(update={"text": text}), result, owner)
        finally:
            self.storage.release(key, owner)
        if result.status == TicketStatus.ROUTED:
            await self.router.route(ticket, result)
        elif not self.review_queue.storage:
            self.review_queue.enqueue(ticket, result)
        TICKET_REQUESTS_TOTAL.labels(status=result.status.value, source=result.source.value,
                                     category=result.category.value).inc()
        DECISIONS.labels(reason=result.reason).inc()
        log_audit_event(trace_id=tid, ticket_id=key, action="CLASSIFIED",
                        source=result.source.value, status=result.status.value,
                        category=result.category.value)
        return result

    async def _predict(self, key: str, text: str, tid: str) -> ClassificationResult:
        settings = self.settings
        start = time.monotonic()
        primary = await self.system1.classify(text)
        SYSTEM1_LATENCY_SECONDS.observe(time.monotonic()-start)
        shadow = None
        if self.candidate:
            try:
                alternate = await self.candidate.classify(text)
                bucket = int(hashlib.sha256(key.encode()).hexdigest(), 16) % 100
                if bucket < settings.S1_CANARY_PERCENT:
                    primary, alternate = alternate, primary
                shadow = Prediction(category=alternate.category, confidence=alternate.confidence,
                                    version=alternate.version, abstention=alternate.abstention)
            except Exception:
                logger.exception("Candidate failed, keeping primary")
        s1 = Prediction(category=primary.category, confidence=primary.confidence,
                        version=primary.version, abstention=primary.abstention)
        result = ClassificationResult(ticket_id=key, trace_id=tid, category=s1.category,
            confidence=s1.confidence, model_version=s1.version, source=ProcessingSource.SYSTEM1,
            status=TicketStatus.ROUTED, reason="s1", system1=s1, shadow=shadow)
        if not accepted(s1.category, s1.confidence, settings.LAYA_MIN_CONFIDENCE, s1.abstention):
            FALLBACK_REQUESTS_TOTAL.labels(reason="s1_abstention").inc()
            result.source = ProcessingSource.MANUAL
            result.status = TicketStatus.PENDING_MANUAL_REVIEW
            result.reason = "disabled"
            if self.system2.mode == "mock" or (self.system2.mode == "gemini" and self.system2.api_key):
                await self._fallback(text, result)
        return result

    async def _fallback(self, text: str, result: ClassificationResult) -> None:
        start = time.monotonic()
        try:
            response = await self.circuit_breaker.call(lambda: asyncio.wait_for(
                self.system2.classify(text), timeout=self.settings.SYSTEM2_TOTAL_BUDGET_SECONDS))
            version = "mock-v1" if self.system2.mode == "mock" else self.system2.model_name
            result.system2 = Prediction(category=response.category, confidence=response.confidence,
                                        version=version)
            if accepted(response.category, response.confidence, self.settings.GEMINI_MIN_CONFIDENCE):
                result.category, result.confidence = response.category, response.confidence
                result.status, result.source = TicketStatus.ROUTED, ProcessingSource.SYSTEM2
                result.reason, result.model_version = "s2", version
                result.reasoning, result.draft_reply = response.reasoning, response.draft_reply
            else:
                result.reason = "other" if response.category.value == "OTHER" else "low_confidence"
        except CircuitBreakerOpenError:
            result.reason = "circuit_open"
        except asyncio.TimeoutError:
            result.reason = "timeout"
        except FallbackError as exc:
            if isinstance(exc.__cause__, ValidationError):
                result.reason = "invalid_response"
            elif isinstance(exc.__cause__, asyncio.TimeoutError):
                result.reason = "timeout"
            else:
                result.reason = "s2_error"
        except Exception:
            result.reason = "s2_error"
        finally:
            SYSTEM2_LATENCY_SECONDS.observe(time.monotonic()-start)
