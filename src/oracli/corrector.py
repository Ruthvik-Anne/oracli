"""Typo correction and keyword autocapitalization for the SQL editor.

Keywords, types and functions are always safe to autocapitalize. Anything else is
corrected only when the learned ranker is confident.

The decision is a noisy-channel choice. For the word just typed there are
competing explanations: it is a typo of one of the nearby vocabulary words or
schema names, or it is a name the user meant (the "already correct" hypothesis).
Each explanation is scored by the ``correct`` head of the ranker from

* how the typo differs from the candidate (keyboard slips, swaps, a dropped or
  doubled letter, stopping early), and
* how well the candidate fits here, using exactly the context features that
  completion uses (word and class n-grams, the clause, past accepts, the schema).

Scores become probabilities in a softmax; a correction is applied only when the
best candidate's probability reaches the threshold tuned during training.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from oracli.completion import _column_types, extract_table_refs
from oracli.feedback import KEEP
from oracli.model import MiniSqlModel
from oracli.schema import SchemaSnapshot
from oracli.scoring import ContextFeatures, edit_features
from oracli.sql_lex import current_statement_text, state_at, word_before_cursor
from oracli.sql_vocab import (
    CAPITALIZABLE_SET,
    FUNCTIONS,
    KEYWORDS,
    PSEUDO_COLUMNS,
    TYPES,
)
from oracli.typos import damerau_levenshtein, edit_profile

__all__ = [
    "Correction",
    "AutoCorrector",
    "bigram_similarity",
    "damerau_levenshtein",
    "trigram_similarity",
]

_MIN_LENGTH = 3
_MAX_TRUNCATED = 4


@dataclass(frozen=True)
class Correction:
    original: str
    replacement: str
    kind: str  # capitalize | keyword | type | function | table | column
    score: float = 1.0
    distance: int = 0

    @property
    def changed(self) -> bool:
        return self.original != self.replacement


@dataclass(frozen=True)
class _Word:
    word: str
    kind: str
    upper: str


class AutoCorrector:
    """Suggest or apply a correction for the word just before the cursor."""

    def __init__(
        self,
        schema_provider: Callable[[], SchemaSnapshot],
        model: MiniSqlModel | None = None,
        *,
        autocap: bool = True,
        autocorrect: bool = True,
        min_score: float | None = None,
        column_loader: Callable[[str], None] | None = None,
        column_visible: Callable[[str], bool] | None = None,
    ) -> None:
        self._schema_provider = schema_provider
        self._column_loader = column_loader
        self._column_visible = column_visible
        self.model = model or MiniSqlModel()
        self.autocap = autocap
        self.autocorrect = autocorrect
        # ``None`` uses the threshold tuned when the ranker was trained.
        self.min_score = min_score
        # Feature rows and chosen row of the latest correction, for feedback.
        self.last_decision: tuple[list[dict[str, float]], int] | None = None
        self._vocabulary_cache_key: tuple[int, int, int, int] | None = None
        self._vocabulary: list[_Word] = []

    def correct(self, text: str) -> Correction | None:
        """Return the correction to apply to the word before the cursor."""
        if not text:
            return None
        if state_at(text, len(text)) != "code":
            return None
        word, start = word_before_cursor(text)
        if not word:
            return None
        if start > 0 and text[start - 1] in (".", "&", ":", "$"):
            return None
        if not (word[0].isalpha() or word[0] == "_"):
            return None

        upper = word.upper()
        if self.autocap and upper in CAPITALIZABLE_SET:
            if word != upper:
                return Correction(word, upper, "capitalize")
            return None

        if not self.autocorrect or len(word) < _MIN_LENGTH:
            return None

        if self.model.accept_count(KEEP, word):
            return None  # The user undid a correction of this word before.

        refs = extract_table_refs(text)
        if self._column_loader is not None:
            for ref in refs:
                self._column_loader(ref.name)
        schema = self._schema_provider()
        if schema.is_known_word(word):
            return None
        if self._column_visible is not None and self._column_visible(word):
            return None
        if upper in {ref.alias.upper() for ref in refs if ref.alias} or upper == "DUAL":
            return None

        built = self.candidate_rows(text, word, start, schema, refs)
        if built is None:
            return None
        rows, options = built
        if not options:
            return None
        probabilities = self.model.ranker.head("correct").probabilities(rows)
        best = max(range(len(options)), key=lambda index: probabilities[index + 1])
        confidence = probabilities[best + 1]
        threshold = (
            self.min_score
            if self.min_score is not None
            else self.model.ranker.threshold("correct")
        )
        if confidence < threshold:
            return None
        chosen, distance = options[best]
        self.last_decision = (rows, best + 1)
        kind = "column" if chosen.kind == "pseudo" else chosen.kind
        return Correction(
            original=word,
            replacement=chosen.word,
            kind=kind,
            score=confidence,
            distance=distance,
        )

    def candidate_rows(
        self,
        text: str,
        word: str,
        start: int,
        schema: SchemaSnapshot,
        refs: list,
    ) -> tuple[list[dict[str, float]], list[tuple[_Word, int]]] | None:
        """Feature rows for ``typed is already right`` (row 0) and each candidate.

        Returns ``None`` when the word is itself a known vocabulary word. Training
        uses this same method, so it learns exactly what run time scores.
        """
        upper = word.upper()
        scope: set[str] = set()
        for ref in refs:
            table = schema.resolve(ref.name)
            if table is not None:
                scope.update(column.name.upper() for column in table.columns)
        features = ContextFeatures(
            self.model, current_statement_text(text[:start]), scope=scope,
            column_types=_column_types(schema, refs, None),
        )
        max_distance = 1 if len(word) <= 4 else 2
        rows = [features.null(upper)]
        options: list[tuple[_Word, int]] = []
        for candidate in self._vocabulary_for(schema):
            target = candidate.upper
            if target == upper:
                return None
            gap = len(target) - len(upper)
            if gap > _MAX_TRUNCATED or gap < -max_distance:
                continue
            if gap > max_distance and not target.startswith(upper):
                continue
            profile = edit_profile(word, candidate.word, max_distance)
            if profile is None:
                continue
            row = features.candidate(candidate.word, candidate.kind)
            row.update(edit_features(profile))
            rows.append(row)
            options.append((candidate, profile.distance))
        return rows, options

    # -- vocabulary --------------------------------------------------------
    def _vocabulary_for(self, schema: SchemaSnapshot) -> list[_Word]:
        key = (
            id(schema),
            len(schema.tables),
            len(schema.column_loaded),
            len(schema.remote),
        )
        if self._vocabulary_cache_key == key:
            return self._vocabulary
        words: dict[str, _Word] = {}

        def add(word: str, kind: str, *, prefer: bool = False) -> None:
            upper = word.upper()
            # "DBMS_OUTPUT.PUT_LINE" is not a single word anyone can mistype into.
            if not upper or "." in upper:
                return
            if prefer or upper not in words:
                words[upper] = _Word(word, kind, upper)

        for word in KEYWORDS:
            add(word, "keyword")
        for word in TYPES:
            add(word, "type")
        for word in FUNCTIONS:
            add(word, "function")
        for word in PSEUDO_COLUMNS:
            add(word, "pseudo")
        for table in schema.tables.values():
            add(table.name, table.kind, prefer=True)
            for column in table.columns:
                add(column.name, "column", prefer=True)
        self._vocabulary = list(words.values())
        self._vocabulary_cache_key = key
        return self._vocabulary


def _ngram_jaccard(a: str, b: str, size: int) -> float:
    def grams(text: str) -> set[str]:
        padded = f" {text} "
        return {padded[i : i + size] for i in range(len(padded) - size + 1)}

    left = grams(a)
    right = grams(b)
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


def trigram_similarity(a: str, b: str) -> float:
    return _ngram_jaccard(a, b, 3)


def bigram_similarity(a: str, b: str) -> float:
    return _ngram_jaccard(a, b, 2)
