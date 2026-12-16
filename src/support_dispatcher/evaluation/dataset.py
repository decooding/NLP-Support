"""Privacy-aware dataset handling and overlap guards shared by training and evaluation."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from support_dispatcher.domain.models import TicketCategory
from support_dispatcher.privacy import mask_personal_data

Row = dict[str, Any]


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def canonical(text: str) -> str:
    cleaned = re.sub(r"\d+", "0", mask_personal_data(text).casefold().replace("ё", "е"))
    return " ".join(re.findall(r"\w+", cleaned))


def keys(row: Row) -> set[str]:
    result = {"text:" + digest(canonical(row["text"]))}
    for name in ("ticket_id", "group_id"):
        if row.get(name):
            result.add(name + ":" + digest(str(row[name])))
    return result


def read_jsonl(path: Path) -> list[Row]:
    items = []
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        if line.strip():
            row = json.loads(line)
            row["category"] = TicketCategory(row["category"]).value
            row["text"] = mask_personal_data(row["text"]).strip()
            if not canonical(row["text"]):
                raise ValueError(f"Empty training example in {path}")
            items.append(row)
    if not items:
        raise ValueError(f"Empty split: {path}")
    return items


def write_jsonl(path: Path, rows: list[Row]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n")


def describe(rows: list[Row]) -> Row:
    return {"count": len(rows), "classes": dict(Counter(r.get("category","unlabeled") for r in rows)),
            "sources": dict(Counter(r.get("label_source", "unknown") for r in rows)),
            "sha256": digest(json.dumps(rows, sort_keys=True, ensure_ascii=False))}


def separated(splits: dict[str, list[Row]]) -> set[str]:
    seen: set[str] = set()
    for name, samples in splits.items():
        current = {key for row in samples for key in keys(row)}
        if current & seen:
            raise ValueError(f"Overlapping ticket, template or group in {name}")
        seen.update(current)
    return seen


def merge_feedback(train: list[Row], feedback: list[Row], protected: set[str]) -> tuple[list[Row], int]:
    """One vote per template. Conflicting labels never win by majority or import order."""
    votes: dict[str, list[Row]] = defaultdict(list)
    for row in feedback:
        if not keys(row) & protected:
            votes[canonical(row["text"])].append(row)
    accepted = [group[-1] for group in votes.values() if len({r["category"] for r in group}) == 1]
    replaced = {key for row in accepted for key in keys(row) if not key.startswith("group_id:")}
    original = [r for r in train if not keys(r) & replaced]
    return original + accepted, len(accepted)
