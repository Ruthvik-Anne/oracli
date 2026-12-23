"""Features for the learned ranker, shared by completion and autocorrect.

Both tasks ask the same question about a candidate word: how well does it fit
here? ``ContextFeatures`` answers it once (word and class n-gram probabilities,
what usually appears in this clause, what you accepted here before, whether it
is a column of a table already in the statement). Completion adds how the
candidate matches the typed prefix; correction adds how the typed word differs
from the candidate and the "already correct" hypothesis.
"""

from __future__ import annotations

import math
from typing import Collection, Mapping

from oracli.grammar import expect, return_family, type_family
from oracli.model import MiniSqlModel, name_role, word_class
from oracli.sql_lex import code_words
from oracli.sqlpos import QueryPosition, clause_key, query_position
from oracli.typos import EditProfile

__all__ = ["ContextFeatures", "log_probability", "edit_features"]

_KIND_FEATURE = {
    "keyword": "k_keyword",
    "function": "k_function",
    "type": "k_type",
    "pseudo": "k_pseudo",
    "table": "k_table",
    "view": "k_table",
    "synonym": "k_table",
    "cte": "k_table",
    "column": "k_column",
    "alias": "k_alias",
}
# Candidate kinds map to the token kinds that clause statistics are kept for.
_STAT_KIND = {"view": "table", "synonym": "table", "cte": "table", "alias": "other"}


def log_probability(probability: float) -> float:
    """Squash a probability to 0..1 on a log scale (1e-6 -> 0, 1 -> 1)."""
    return 1.0 + math.log10(max(probability, 1e-6)) / 6.0


class ContextFeatures:
    """Context features for the position right after ``statement_before``."""

    def __init__(
        self,
        model: MiniSqlModel,
        statement_before: str,
        *,
        scope: Collection[str] = (),
        position: QueryPosition | None = None,
        column_types: Mapping[str, str] | None = None,
    ) -> None:
        self.column_types = column_types or {}
        self.expected = expect(statement_before, self.column_types)
        self.model = model
        self.position = position or query_position(statement_before)
        self.clause = clause_key(self.position)
        words = code_words(statement_before)
        self.prev1 = words[-1] if words else None
        self.prev2 = words[-2] if len(words) > 1 else None
        self.at_start = self.position.clause == "start"
        self.scope = scope

    def candidate(self, word: str, kind: str) -> dict[str, float]:
        upper = word.upper()
        model = self.model
        features = {
            "kn_word": log_probability(model.kn_probability(self.prev2, self.prev1, upper)),
            "kn_class": log_probability(
                model.class_probability(self.prev2, self.prev1, word_class(upper))
            ),
            "clause_kind": log_probability(
                model.clause_kind_probability(self.clause, _STAT_KIND.get(kind, kind))
            ),
            "unigram": model.prior(upper),
            "accepted_here": min(1.0, model.accept_count(self.clause, upper) / 3.0),
            "recent": model.recency(upper),
        }
        if self.at_start:
            # There is no previous word: the context is "a statement begins here",
            # so how often a word occurs elsewhere says nothing about it.
            start = log_probability(model.first_word_probability(upper))
            features["kn_word"] = features["kn_class"] = features["first_word"] = start
        if kind == "column" and upper in self.scope:
            features["in_scope"] = 1.0
        features.update(self.syntax(upper, kind))
        feature = _KIND_FEATURE.get(kind)
        if feature is not None:
            features[feature] = 1.0
        return features

    def syntax(self, word: str, kind: str) -> dict[str, float]:
        """Does SQL grammar allow this word here, and is its data type the wanted one?"""
        expected = self.expected
        if expected is None:
            return {}
        features = {"gram_ok" if expected.allows(word, kind) else "gram_bad": 1.0}
        if expected.family:
            if kind == "column":
                family = type_family(self.column_types.get(word, ""))
            else:
                family = return_family(word)
            if family:
                features["type_ok" if family == expected.family else "type_bad"] = 1.0
        return features

    @staticmethod
    def match(prefix: str, word: str) -> dict[str, float]:
        """How a completion candidate lines up with what has been typed (upper case)."""
        extra = min(max(len(word) - len(prefix), 0), 20) / 20.0
        if not prefix:
            return {"extra_len": extra}
        if word == prefix:
            return {"prefix_exact": 1.0, "extra_len": 0.0}
        return {"prefix_start": 1.0 if word.startswith(prefix) else 0.0, "extra_len": extra}

    def null(self, typed: str) -> dict[str, float]:
        """The hypothesis that ``typed`` is a name the user meant, not a typo."""
        role = name_role(self.clause)
        features = {
            "null": 1.0,
            "kn_class": log_probability(
                self.model.class_probability(self.prev2, self.prev1, word_class(typed))
            ),
            "clause_kind": log_probability(self.model.clause_kind_probability(self.clause, role)),
            "typed_count": min(1.0, math.log1p(self.model.unigram_count(typed)) / 3.0),
            "typed_len": min(len(typed), 12) / 12.0,
        }
        if self.expected is not None:
            # A new name is grammatical wherever a value or a table may go.
            fits = self.expected.values or self.expected.tables
            features["gram_ok" if fits else "gram_bad"] = 1.0
        if self.at_start:
            features["kn_class"] = log_probability(self.model.first_word_probability(typed))
        if any(ch.isdigit() or ch in "_$#" for ch in typed):
            features["typed_ident"] = 1.0
        return features


def edit_features(profile: EditProfile) -> dict[str, float]:
    """How a typed word differs from a candidate, as ranker features."""
    features = {
        "kbd": profile.keyboard,
        "len_gap": profile.length_gap,
        "bigram": profile.bigram,
    }
    if profile.truncation:
        features["truncate"] = 1.0
    elif profile.transposition:
        features["swap"] = 1.0
    elif profile.distance == 1:
        features["ed1"] = 1.0
    elif profile.distance == 2:
        features["ed2"] = 1.0
    if profile.same_first:
        features["same_first"] = 1.0
    if profile.same_last:
        features["same_last"] = 1.0
    return features
