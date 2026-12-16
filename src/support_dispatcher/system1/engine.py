"""Versioned system 1 backends."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass

import httpx

from support_dispatcher.domain.models import TicketCategory

from support_dispatcher.privacy import mask_personal_data
from support_dispatcher.system1.linear import LinearModel

logger = logging.getLogger(__name__)


@dataclass
class System1Prediction:
    """Output contract for System 1 fast-path classifier."""

    category: TicketCategory
    confidence: float
    abstention: str  # "passed", "abstained", "unevaluated"
    raw_scores: dict[str, float]
    version: str = "rules-v2"


class LayaClassifierEngine:
    """Local rules or a fitted linear model, with an optional remote backend."""

    def __init__(
        self,
        min_confidence: float = 0.85,
        max_concurrency: int = 4,
        model_name: str = "multilingual",
        device: str = "cpu",
        remote_url: str | None = None,
        remote_timeout: float = 3.0,
        model_path: str | None = None,
        legacy_rules: bool = False,
    ) -> None:
        self.min_confidence = min_confidence
        self.semaphore = asyncio.Semaphore(max_concurrency)
        self.model_name = model_name
        self.device = device
        self.remote_url = remote_url.rstrip("/") if remote_url else None
        self.remote_timeout = remote_timeout
        self.is_ready = False
        self.legacy_rules = legacy_rules
        self.model = LinearModel.load(model_path) if model_path else None
        if self.model and self.remote_url:
            raise ValueError("Choose one System 1 backend")

    async def initialize(self) -> None:
        """Warm-up model weights and set readiness."""
        if self.remote_url:
            try:
                async with httpx.AsyncClient(timeout=self.remote_timeout) as client:
                    resp = await client.get(f"{self.remote_url}/health")
                    if resp.status_code == 200:
                        logger.info("Connected to remote Laya HF Space at %s", self.remote_url)
            except Exception as e:
                logger.warning("Could not pre-warm remote Laya (%s): %s", self.remote_url, e)
        # Warmup pass
        _ = await self.classify("Тестовый тикет для прогрева системы документооборота")
        self.is_ready = True
        logger.info("System 1 LayaClassifierEngine warmed up and ready.")

    async def classify(self, text: str) -> System1Prediction:
        """Runs inference via remote HF Spaces endpoint or thread-pool isolated local inference."""
        if self.remote_url:
            try:
                return await self._predict_remote(text)
            except Exception as e:
                logger.warning(
                    "Remote Laya inference failed at %s (%s). Falling back to local engine.",
                    self.remote_url,
                    e,
                )
        async with self.semaphore:
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(None, self._predict_sync, text)

    async def _predict_remote(self, text: str) -> System1Prediction:
        """Calls remote Hugging Face Space Laya Docker microservice."""
        async with httpx.AsyncClient(timeout=self.remote_timeout) as client:
            resp = await client.post(
                f"{self.remote_url}/classify",
                json={"text": mask_personal_data(text)},
            )
            resp.raise_for_status()
            data = resp.json()
            if not 0 <= float(data["confidence"]) <= 1 or data["abstention"] not in {"passed", "abstained"}:
                raise ValueError("Invalid remote prediction")
            return System1Prediction(
                version=str(data.get("model_version", "remote-unversioned")),
                category=TicketCategory(data["category"]),
                confidence=float(data["confidence"]),
                abstention=str(data["abstention"]),
                raw_scores=dict(data.get("raw_scores", {})),
            )

    def _predict_sync(self, text: str) -> System1Prediction:
        """Run the selected local classifier."""
        if self.model:
            probs, allowed = self.model.predict(text)
            winner = max(probs, key=lambda c: probs[c])
            return System1Prediction(TicketCategory(winner), probs[winner],
                                     "passed" if allowed else "abstained", probs, self.model.version)
        lower = text.lower()

        # Retain the original scores as an experimental baseline.
        sed_keywords = [
            "сэд",
            "входящ",
            "исходящ",
            "служебн",
            "делопроизводств",
            "письм",
            "канцеляр",
            "документооборот",
        ]
        dka_keywords = [
            "приказ",
            "отпуск",
            "командировк",
            "кадр",
            "штатн",
            "увольнен",
            "заявлени",
            "больничн",
            "снилс",
        ]
        bug_keywords = [
            "ошибк",
            "500",
            "502",
            "сбой",
            "вылетает",
            "завис",
            "баг",
            "exception",
            "traceback",
            "не грузится",
        ]
        feat_keywords = [
            "предлагаю",
            "добавить",
            "хотелось бы",
            "доработайте",
            "фича",
            "улучшить",
            "новая кнопка",
        ]
        inq_keywords = [
            "как",
            "подскажите",
            "где найти",
            "график",
            "инструкция",
            "подскажи",
            "консультация",
        ]

        scores: dict[TicketCategory, float] = {
            TicketCategory.SED: sum(2.0 for k in sed_keywords if k in lower),
            TicketCategory.DKA: sum(2.0 for k in dka_keywords if k in lower),
            TicketCategory.TECHNICAL_BUG: sum(1.5 for k in bug_keywords if k in lower),
            TicketCategory.FEATURE_REQUEST: sum(1.5 for k in feat_keywords if k in lower),
            TicketCategory.GENERAL_INQUIRY: sum(1.2 for k in inq_keywords if k in lower),
            TicketCategory.OTHER: 0.2,
        }

        if not self.legacy_rules:
            if re.search(r"\bдка\b", lower):
                scores[TicketCategory.DKA] += 2
            if re.search(r"кадров\w*\s+делопроизвод", lower) and "сэд" not in lower:
                scores[TicketCategory.SED] = 0
                scores[TicketCategory.DKA] += 2
            if scores[TicketCategory.SED] and scores[TicketCategory.DKA]:
                return System1Prediction(TicketCategory.OTHER, 0.4, "abstained",
                                         {k.value: v for k, v in scores.items()})
            if "подскажите" in lower:
                scores[TicketCategory.GENERAL_INQUIRY] -= 1.2

        # Приоритет предметной области согласно DoD:
        # Ошибка в СЭД -> SED, ошибка в ДКА -> DKA
        if scores[TicketCategory.SED] > 0 and scores[TicketCategory.TECHNICAL_BUG] > 0:
            scores[TicketCategory.SED] += scores[TicketCategory.TECHNICAL_BUG]
            scores[TicketCategory.TECHNICAL_BUG] = 0.0

        if scores[TicketCategory.DKA] > 0 and scores[TicketCategory.TECHNICAL_BUG] > 0:
            scores[TicketCategory.DKA] += scores[TicketCategory.TECHNICAL_BUG]
            scores[TicketCategory.TECHNICAL_BUG] = 0.0

        best_category = max(scores, key=lambda c: scores[c])
        max_score = scores[best_category]

        # Rule scores are heuristic, not probabilities.
        if max_score >= 3.0:
            confidence = min(0.98, 0.86 + (max_score * 0.03))
            abstention = "passed"
        elif max_score >= 1.5:
            confidence = 0.72
            abstention = "abstained"
        else:
            best_category = TicketCategory.OTHER
            confidence = 0.40
            abstention = "abstained"

        raw_scores_str = {cat.value: val for cat, val in scores.items()}

        return System1Prediction(
            category=best_category,
            confidence=round(confidence, 4),
            abstention=abstention,
            raw_scores=raw_scores_str,
            version="rules-v1" if self.legacy_rules else "rules-v2",
        )
