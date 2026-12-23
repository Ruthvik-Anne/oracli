"""A small learned ranker shared by completion and autocorrect.

Each task (``complete`` and ``correct``) has a *head*: a weight per named feature.
A candidate's score is the dot product of its features and the weights, and the
candidates compete in a softmax, so scores become probabilities.

The initial weights are a *prior* that was trained offline on the seed corpus
(``python -m oracli.train_ranker``) and ships as ``data/ranker_prior.json``. At run
time the weights keep learning from what you accept (AdaGrad steps, pulled gently
back toward the prior so a few odd choices cannot wreck the model). Only the
difference from the prior is stored, so an improved prior still reaches everyone.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Sequence

__all__ = ["FEATURES", "HEADS", "Head", "Ranker", "PRIOR_PATH"]

FEATURES: tuple[str, ...] = (
    # context shared by both tasks
    "kn_word", "kn_class", "clause_kind", "first_word", "unigram",
    "accepted_here", "recent", "in_scope",
    # SQL grammar and data types
    "gram_ok", "gram_bad", "type_ok", "type_bad",
    # what the candidate is
    "k_keyword", "k_function", "k_type", "k_pseudo", "k_table", "k_column", "k_alias",
    # completion: how the candidate matches what was typed
    "prefix_exact", "prefix_start", "extra_len",
    # correction: how the typed word differs from the candidate
    "ed1", "ed2", "swap", "truncate", "kbd", "same_first", "same_last", "len_gap", "bigram",
    # correction: the hypothesis that the typed word is already right
    "null", "typed_count", "typed_len", "typed_ident",
)
HEADS: tuple[str, ...] = ("complete", "correct")
PRIOR_PATH = Path(__file__).with_name("data") / "ranker_prior.json"
_PRIOR_CACHE: dict[str, Any] | None = None


def load_prior_file(path: Path | None = None) -> dict[str, Any]:
    """The shipped prior, or an empty one before the ranker has been trained."""
    global _PRIOR_CACHE
    if path is not None:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
    if _PRIOR_CACHE is None:
        try:
            _PRIOR_CACHE = json.loads(PRIOR_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _PRIOR_CACHE = {}
    return _PRIOR_CACHE


class Head:
    """One softmax scoring head: weights over the named features."""

    def __init__(self, prior: dict[str, float] | None = None) -> None:
        given = prior or {}
        self.prior = {name: float(given.get(name, 0.0)) for name in FEATURES}
        self.weights = dict(self.prior)
        self._g = {name: 0.0 for name in FEATURES}

    def score(self, features: dict[str, float]) -> float:
        weights = self.weights
        return sum(weights[name] * value for name, value in features.items() if name in weights)

    def probabilities(self, rows: Sequence[dict[str, float]]) -> list[float]:
        scores = [self.score(row) for row in rows]
        top = max(scores)
        exps = [math.exp(min(50.0, score - top)) for score in scores]
        total = sum(exps)
        return [value / total for value in exps]

    def learn(
        self,
        rows: Sequence[dict[str, float]],
        chosen: int,
        *,
        lr: float = 0.3,
        l2: float = 0.02,
        anchor: bool = True,
    ) -> None:
        """One softmax step: raise the chosen row's features, lower what the others had.

        ``anchor`` pulls weights toward the prior (run-time learning); training
        passes ``anchor=False`` and a small ``l2`` to pull toward zero.
        """
        if not rows or not 0 <= chosen < len(rows):
            return
        probs = self.probabilities(rows)
        expected: dict[str, float] = {}
        for probability, row in zip(probs, rows):
            for name, value in row.items():
                expected[name] = expected.get(name, 0.0) + probability * value
        picked = rows[chosen]
        for name in set(expected) | set(picked):
            if name not in self.weights:
                continue
            gradient = picked.get(name, 0.0) - expected.get(name, 0.0)
            if l2:
                centre = self.prior[name] if anchor else 0.0
                gradient -= l2 * (self.weights[name] - centre)
            self._g[name] += gradient * gradient
            self.weights[name] += lr * gradient / (math.sqrt(self._g[name]) + 1e-8)


    def reject(self, rows: Sequence[dict[str, float]], index: int, *, lr: float = 0.1) -> None:
        """Negative feedback: make the row at ``index`` less likely."""
        if len(rows) < 2 or not 0 <= index < len(rows):
            return
        probs = self.probabilities(rows)
        if probs[index] >= 0.999:
            return
        expected: dict[str, float] = {}
        for probability, row in zip(probs, rows):
            for name, value in row.items():
                expected[name] = expected.get(name, 0.0) + probability * value
        scale = probs[index] / (1.0 - probs[index])
        for name in set(expected) | set(rows[index]):
            if name not in self.weights:
                continue
            gradient = -min(scale, 5.0) * (rows[index].get(name, 0.0) - expected.get(name, 0.0))
            self._g[name] += gradient * gradient
            self.weights[name] += lr * gradient / (math.sqrt(self._g[name]) + 1e-8)


class Ranker:
    """Both heads, plus the decision thresholds that were tuned during training."""

    def __init__(self, prior: dict[str, Any] | None = None) -> None:
        data = load_prior_file() if prior is None else prior
        weights = data.get("heads", {})
        self.heads: dict[str, Head] = {name: Head(weights.get(name)) for name in HEADS}
        self.thresholds: dict[str, float] = dict(data.get("thresholds", {}))

    def head(self, name: str) -> Head:
        return self.heads[name]

    def threshold(self, name: str, default: float = 0.75) -> float:
        return float(self.thresholds.get(name, default))

    def export_deltas(self) -> list[tuple[str, str, float, float]]:
        """``(head, feature, weight - prior, adagrad state)`` for everything that moved."""
        rows: list[tuple[str, str, float, float]] = []
        for head_name, head in self.heads.items():
            for name in FEATURES:
                delta = head.weights[name] - head.prior[name]
                if delta or head._g[name]:
                    rows.append((head_name, name, delta, head._g[name]))
        return rows

    def import_deltas(self, rows: Sequence[tuple[str, str, float, float]]) -> None:
        for head_name, name, delta, accumulated in rows:
            head = self.heads.get(head_name)
            if head is not None and name in head.weights:
                head.weights[name] = head.prior[name] + float(delta)
                head._g[name] = float(accumulated)

    def to_prior(self) -> dict[str, Any]:
        return {
            "version": 1,
            "heads": {
                name: {feature: round(head.weights[feature], 6) for feature in FEATURES}
                for name, head in self.heads.items()
            },
            "thresholds": dict(self.thresholds),
        }
