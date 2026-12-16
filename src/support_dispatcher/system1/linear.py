"""Sparse multinomial logistic regression on normalized TF-IDF. No pickle or network."""

from __future__ import annotations

import hashlib
import json
import math
import random
import re
from collections import Counter
from pathlib import Path
from typing import Any

from support_dispatcher.domain.models import TicketCategory
from support_dispatcher.privacy import mask_personal_data

LABELS = [c.value for c in TicketCategory]
Vector = dict[str, float]


def features(text: str, kind: str) -> Counter[str]:
    words = re.findall(r"\w+", mask_personal_data(text).lower().replace("ё", "е"))
    counts: Counter[str] = Counter()
    if kind in {"word", "both"}:
        counts.update("w:" + token for token in words)
        counts.update(f"b:{a} {b}" for a, b in zip(words, words[1:]))
    if kind in {"char", "both"}:
        for word in words:
            padded = f" {word} "
            counts.update(
                "c:" + padded[i : i + n] for n in (3, 4, 5) for i in range(len(padded) - n + 1)
            )
    return counts


def softmax(logits: list[float], temperature: float) -> list[float]:
    peak = max(logits)
    values = [math.exp((v - peak) / temperature) for v in logits]
    total = sum(values)
    return [v / total for v in values]


class LinearModel:
    """Data-only, versioned inference artifact including calibration and acceptance policy."""

    def __init__(self, data: dict[str, Any]) -> None:
        self.data = data
        self.version = "tfidf-unsaved"
        self.kind: str = data["kind"]
        self.idf: Vector = data["idf"]
        self.weights: dict[str, list[float]] = data["weights"]
        self.bias: list[float] = data["bias"]
        if (
            self.kind not in {"word", "char", "both"}
            or data["schema"] != 1
            or data["labels"] != LABELS
            or len(self.bias) != len(LABELS)
            or self.weights.keys() != self.idf.keys()
            or not self.idf
            or any(len(w) != len(LABELS) for w in self.weights.values())
            or not 0 < data["temperature"] <= 100
            or not 0 <= data["threshold"] <= 1
        ):
            raise ValueError("Invalid classifier artifact")

    def digest(self) -> str:
        raw = json.dumps(self.data, sort_keys=True, allow_nan=False, separators=(",", ":"))
        return hashlib.sha256(raw.encode()).hexdigest()

    @classmethod
    def load(cls, path: str | Path) -> LinearModel:
        blob = json.loads(Path(path).read_text(encoding="utf-8"))
        model = cls(blob["model"])
        if model.digest() != blob["sha256"]:
            raise ValueError("Classifier checksum mismatch")
        model.version = "tfidf-" + blob["sha256"][:16]
        return model

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"model": self.data, "sha256": self.digest()}
        with path.open("x", encoding="utf8") as f:
            json.dump(payload, f, ensure_ascii=False, allow_nan=False)

    def vector(self, text: str) -> Vector:
        values = {
            k: (1 + math.log(n)) * self.idf[k]
            for k, n in features(text, self.kind).items()
            if k in self.idf
        }
        norm = math.sqrt(sum(x * x for x in values.values()))
        return {k: x / norm for k, x in values.items()}

    def logits(self, vector: Vector) -> list[float]:
        scores = self.bias.copy()
        for k, x in vector.items():
            for i, weight in enumerate(self.weights[k]):
                scores[i] += weight * x
        return scores

    def predict(self, text: str) -> tuple[dict[str, float], bool]:
        vector = self.vector(text)
        probs = softmax(self.logits(vector), self.data["temperature"])
        allowed = bool(vector) and self.data["enabled"] and max(probs) >= self.data["threshold"]
        return dict(zip(LABELS, probs)), allowed


def fit(
    rows: list[dict[str, Any]],
    kind: str,
    balanced: bool,
    seed: int,
    epochs: int = 12,
    *,
    sample_weights: list[float] | None = None,
    allow_missing: bool = False,
) -> LinearModel:
    """Cross-entropy SGD with a decaying step and optional inverse class frequencies."""
    counts = Counter(row["category"] for row in rows)
    if (
        not set(counts).issubset(LABELS)
        or len(counts) < 2
        or (not allow_missing and set(counts) != set(LABELS))
    ):
        raise ValueError("Training must contain all six classes")
    weights_per_row = sample_weights if sample_weights is not None else [1.0] * len(rows)
    if len(weights_per_row) != len(rows) or not all(
        math.isfinite(w) and w > 0 for w in weights_per_row
    ):
        raise ValueError("Expected a finite positive weight for every example")
    # Apply source weights to document frequency as well as to the gradient.
    total = math.fsum(weights_per_row)
    df: dict[str, float] = {}
    class_mass = dict.fromkeys(LABELS, 0.0)
    for row, mass in zip(rows, weights_per_row, strict=True):
        class_mass[row["category"]] += mass
        for term in features(row["text"], kind):
            df[term] = df.get(term, 0.0) + mass
    terms = sorted(df, key=lambda term: df[term], reverse=True)[:65000]
    idf = {k: 1 + math.log((1 + total) / (1 + df[k])) for k in terms}
    model = LinearModel(
        dict(
            schema=1,
            kind=kind,
            idf=idf,
            labels=LABELS,
            seed=seed,
            balanced=balanced,
            epochs=epochs,
            bias=[0.0 if c in counts else -1000.0 for c in LABELS],
            weights={k: [0.0] * len(LABELS) for k in idf},
            temperature=1.0,
            threshold=1.0,
            enabled=False,
        )
    )
    train = [
        (model.vector(r["text"]), LABELS.index(r["category"]), w)
        for r, w in zip(rows, weights_per_row, strict=True)
    ]
    rng = random.Random(seed)
    for epoch in range(epochs):
        rng.shuffle(train)
        for vec, target, mass in train:
            probs = softmax(model.logits(vec), 1)
            scale = total / (len(counts) * class_mass[LABELS[target]]) if balanced else 1.0
            step = 0.6 * mass * min(scale, 10) / math.sqrt(1 + epoch)
            delta = [step * (float(i == target) - prob) for i, prob in enumerate(probs)]
            for i, value in enumerate(delta):
                model.bias[i] += 0.1 * value
            for key, x in vec.items():
                weights = model.weights[key]
                for i, value in enumerate(delta):
                    weights[i] += x * value
    return model
