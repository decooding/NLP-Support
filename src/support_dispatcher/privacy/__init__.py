"""Redaction of common personal data formats in Russian support tickets."""

import re

_PATTERNS = (
    re.compile(r"(?i)(?:\bиин\s*[:№-]?\s*)?(?<!\d)\d{12}(?!\d)"),
    re.compile(r"(?i)\b[\w.+-]+@[\w.-]+\.[a-zа-я]{2,}\b"),
    re.compile(r"(?<!\d)(?:\+?7|8)[ ()-]*\d{3}[ )-]*\d{3}[ -]*\d{2}[ -]*\d{2}(?!\d)"),
    re.compile(r"(?<!\d)\d{3}[ -]?\d{3}[ -]?\d{3}[ -]?\d{2}(?!\d)"),
    re.compile(r"(?i)\b(?:табельный номер|таб\.?\s*номер|таб\.?\s*№)\s*[:№-]?\s*[\w-]*\d[\w-]*"),
    re.compile(r"(?i)\bпаспорт\s*[:№-]?\s*(?:серия\s+)?\d{2}[ ]?\d{2}\s*(?:номер\s*|№\s*)?\d{6}\b"),
    re.compile(
        r"\b(?:ФИО|[Сс]отрудник)\s*:?\s+[А-ЯЁ][а-яё-]+\s+[А-ЯЁ][а-яё-]+(?:\s+[А-ЯЁ][а-яё-]+)?"
    ),
    re.compile(r"\b[А-ЯЁ][а-яё-]+ [А-ЯЁ][а-яё-]+ [А-ЯЁ][а-яё-]+(?:вич|вна|ична|оглы|кызы)\b"),
    re.compile(r"\b[А-ЯЁ][а-яё-]+ [А-ЯЁ]\.\s?[А-ЯЁ]\."),
)


def mask_personal_data(text: str) -> str:
    """Replace recognized personal data with a neutral marker."""
    for pattern in _PATTERNS:
        text = pattern.sub("[СКРЫТО]", text)
    return text
