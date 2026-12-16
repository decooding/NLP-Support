"""Local, operator-labelled imports for historical fitting and later, untouched evaluation."""

from __future__ import annotations

import csv
import json
import random
from collections import Counter, defaultdict
from collections.abc import Iterable
from datetime import date, datetime
from importlib import import_module
from pathlib import Path
from typing import Any

from support_dispatcher.evaluation.dataset import Row, canonical, digest, keys, separated
from support_dispatcher.privacy import mask_personal_data
from support_dispatcher.system1.linear import LABELS

CATEGORIES = {
    **{name: name for name in LABELS},
    "СЭД": "SED",
    "ДКА": "DKA",
    "ТЕХНИЧЕСКАЯ ОШИБКА": "TECHNICAL_BUG",
    "ДОРАБОТКА": "FEATURE_REQUEST",
    "КОНСУЛЬТАЦИЯ": "GENERAL_INQUIRY",
    "ПРОЧЕЕ": "OTHER",
}


def _records(path: Path) -> Iterable[Row]:
    ext = path.suffix.lower()
    if ext == ".xlsx":
        load_workbook = import_module("openpyxl").load_workbook

        book = load_workbook(path, read_only=True, data_only=True, keep_links=False)
        try:
            values = book.active.values
            headers = next(values)
            for row in values:
                yield dict(zip(headers, row, strict=True))
        finally:
            book.close()
        return
    with path.open(encoding="utf-8-sig", newline="") as f:
        if ext == ".csv":
            sample = f.read(8192)
            f.seek(0)
            yield from csv.DictReader(f, dialect=csv.Sniffer().sniff(sample, delimiters=",;\t"))
        elif ext == ".jsonl":
            for line in f:
                if line.strip():
                    yield json.loads(line)
        elif ext == ".json":
            data = json.load(f)
            if isinstance(data, list):
                yield from data
            elif isinstance(data, dict):
                for key, obj in data.items():
                    if not isinstance(obj, dict):
                        raise ValueError("Expected a JSON list or an ID-to-ticket object")
                    yield {"ticket_id": key, **obj}
            else:
                raise ValueError("Unsupported JSON structure")
        else:
            raise ValueError("Expected JSON, JSONL, CSV or XLSX")


def _field(row: Row, *fields: str) -> str:
    for key in fields:
        value = row.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def _date(value: str) -> date:
    for fmt in ("%Y-%m-%d", "%d.%m.%Y"):
        try:
            return datetime.strptime(value[:10], fmt).date()
        except ValueError:
            pass
    raise ValueError("Use ISO date or DD.MM.YYYY for each ticket when splitting by date")


def _clean(row: Row, verified: bool) -> Row | None:
    source = _field(row, "label_source").casefold()
    tid = _field(row, "ticket_id", "id", "номер заявки")
    if (
        source in {"synthetic", "demo", "mock"}
        or tid.upper().startswith(("SYN-", "PILOT-"))
        or _field(row, "synthetic").casefold() in {"true", "1", "да"}
    ):
        raise ValueError("Synthetic or pilot data cannot be used as real tickets")
    if _field(row, "feedback").casefold() in {"transfer", "uncertain", "dispute"}:
        return None
    confirmation = _field(row, "confirmed", "specialist_confirmed", "подтверждено").casefold()
    if confirmation in {"false", "нет", "0"}:
        return None
    final = _field(
        row,
        "confirmed_category",
        "final_category",
        "подтверждённая категория",
        "подтвержденная категория",
        "итоговая категория",
        "adjudicated_category",
    )
    label = final or _field(row, "category", "категория")
    if (
        source in {"weak", "rule", "rules", "gemini", "model", "mock", "system1", "system2"}
        and not final
    ):
        return None
    if not (
        final
        or source in {"expert", "operator", "confirmed"}
        or confirmation in {"true", "да", "1"}
        or verified
    ):
        return None
    text = mask_personal_data(
        _field(row, "text", "o_description", "описание", "текст", "текст заявки")
    )
    if not label or not canonical(text) or text == "[СКРЫТО]":
        return None
    cat = CATEGORIES.get(label.upper())
    if not cat:
        raise ValueError("Unknown confirmed category. Map it to a dispatcher category explicitly.")
    group = _field(row, "group_id", "thread_id", "id группы")
    # Keep re-identifying fields, free-form notes and replies out of model inputs.
    return dict(
        text=text,
        category=cat,
        ticket_id=digest(tid or canonical(text)),
        group_id=digest(group or canonical(text)),
        label_source=source if source in {"operator", "expert"} else "confirmed",
    )


def _split_groups(rows: list[Row], seed: int) -> tuple[list[Row], list[Row], list[Row]]:
    groups: dict[str, list[Row]] = defaultdict(list)
    for r in rows:
        groups[r["group_id"]].append(r)
    by_class: dict[str, list[str]] = defaultdict(list)
    for g, batch in sorted(groups.items()):
        by_class[Counter(r["category"] for r in batch).most_common(1)[0][0]].append(g)
    rng = random.Random(seed)
    train: list[Row] = []
    cal: list[Row] = []
    val: list[Row] = []
    for c in LABELS:
        ids = by_class[c]
        rng.shuffle(ids)
        k = max(1, round(len(ids) * 0.1)) if len(ids) >= 3 else 0
        for i, g in enumerate(ids):
            dest = cal if i < k else val if i < 2 * k else train
            dest.extend(groups[g])
    if not train or not cal or not val or len({r["category"] for r in train}) < 2:
        raise ValueError("Too few independent labelled groups for training and tuning")
    return train, cal, val


def prepare_history(
    history: Path, new: Path | None, cutoff: str | None, seed: int = 42, *, verified: bool = False
) -> tuple[list[Row], list[Row], list[Row], list[Row], dict[str, Any]]:
    """Deduplicate without moving historical examples into the final test."""
    if cutoff and new:
        raise ValueError("Use either a second file or a date cutoff")
    boundary = _date(cutoff) if cutoff else None
    audit: Counter[str] = Counter()
    periods: dict[str, list[Row]] = {"history": [], "new": []}
    for path, default in [(history, "history"), (new, "new")]:
        if not path:
            continue
        for item in _records(path):
            audit["input_rows"] += 1
            row = {str(k).strip().casefold(): v for k, v in item.items()}
            split = _field(row, "split", "period", "период").casefold()
            part = default
            if boundary:
                when = _date(_field(row, "created_at", "date", "дата", "дата создания"))
                part = "new" if when >= boundary else "history"
            elif split:
                if split in {"history", "old", "старая", "архив", "train"}:
                    part = "history"
                elif split in {"new", "stream", "новая", "test"}:
                    part = "new"
                else:
                    raise ValueError("Unsupported period, use history or new")
                if new and part != default:
                    raise ValueError("Conflicting file and period indicators")
            cleaned = _clean(row, verified)
            if cleaned is None:
                audit["unconfirmed_or_empty"] += 1
                continue
            periods[part].append(cleaned)
    if not periods["history"]:
        raise ValueError("Missing verified historical categories, no model trained")
    separated(periods)
    # Quarantine ambiguous labels, keep at most one copy of each text or ID.
    for period, rows in periods.items():
        labels: dict[str, set[str]] = defaultdict(set)
        for row in rows:
            for k in keys(row):
                if not k.startswith("group_id:"):
                    labels[k].add(row["category"])
        unique = []
        seen: set[str] = set()
        for row in rows:
            ids = {k for k in keys(row) if not k.startswith("group_id:")}
            if any(len(labels[k]) > 1 for k in ids):
                audit["conflicting_labels"] += 1
            elif ids & seen:
                audit["duplicates"] += 1
            else:
                unique.append(row)
                seen.update(ids)
        periods[period] = unique
    train, cal, val = _split_groups(periods["history"], seed)
    audit["verified_history"] = len(periods["history"])
    audit["verified_new"] = len(periods["new"])
    return train, cal, val, periods["new"], dict(audit)
