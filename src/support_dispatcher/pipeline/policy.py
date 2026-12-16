"""Shared acceptance rules for inference, validation and threshold sweeps."""

from support_dispatcher.domain.models import TicketCategory


def accepted(category: TicketCategory, confidence: float, threshold: float,
             abstention: str = "passed") -> bool:
    return category != TicketCategory.OTHER and abstention == "passed" and threshold <= confidence <= 1
