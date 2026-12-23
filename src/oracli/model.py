"""Learned statistics about SQL, kept between sessions.

The model counts word sequences twice: over the words themselves, and over word
*classes* where every name that is not SQL vocabulary becomes ``<ID>``. It also
counts which kinds of token (keyword, function, table, column...) appear in each
clause, which words start statements, which completions the user accepted, and
which words were used recently.

The built-in seed statements are counted once per process and copied into each
model; they are a prior, not user data, and are never saved. Everything learned
from the user is journaled, so ``oracli.model_store`` can persist just the
increments and load them again at start-up.
"""

from __future__ import annotations

import math
from collections import Counter
from typing import Any, Iterable

from oracli.ngram import JournalEntry, NgramKN
from oracli.ranker import Ranker
from oracli.seed_corpus import TRAIN_STATEMENTS
from oracli.sql_lex import WORD_RE, code_words, current_statement_text, strip_non_code
from oracli.sql_vocab import FUNCTIONS, KEYWORDS, PSEUDO_COLUMNS, TYPES
from oracli.sqlpos import TABLE_CLAUSES, clause_key, query_position

__all__ = [
    "MiniSqlModel",
    "DEFAULT_CORPUS",
    "ID_CLASS",
    "JournalEntry",
    "TOKEN_KINDS",
    "name_role",
    "token_kind",
    "word_class",
]

ID_CLASS = "<ID>"
TOKEN_KINDS: tuple[str, ...] = (
    "keyword", "function", "type", "pseudo", "table", "column", "other",
)
_KIND_SMOOTHING = 0.5
_RECENCY_HALF_LIFE = 8.0

_FUNCTIONS = frozenset(word.upper() for word in FUNCTIONS)
_PSEUDO = frozenset(word.upper() for word in PSEUDO_COLUMNS)
_TYPES = frozenset(word.upper() for word in TYPES)
_KEYWORDS = frozenset(word.upper() for word in KEYWORDS)
_VOCAB = _FUNCTIONS | _PSEUDO | _TYPES | _KEYWORDS

# Keyword-only sequences. Kept for anyone who wants them as an explicit corpus; the
# default prior uses the full statements in ``seed_corpus`` instead.
DEFAULT_CORPUS: tuple[str, ...] = (
    "SELECT FROM WHERE GROUP BY ORDER BY HAVING",
    "SELECT DISTINCT ALL",
    "CREATE OR REPLACE",
    "MERGE INTO USING ON WHEN MATCHED THEN UPDATE SET",
    "DECLARE BEGIN EXCEPTION WHEN OTHERS THEN END",
    "EXECUTE IMMEDIATE",
)


def word_class(word: str) -> str:
    """The word itself when it is SQL vocabulary, otherwise ``<ID>``."""
    upper = word.upper()
    return upper if upper in _VOCAB else ID_CLASS


def token_kind(word: str, schema: Any = None, clause: str | None = None) -> str:
    """Classify a word: keyword, function, type, pseudo, table, column or other.

    A name the schema does not know is classified by its role: a table where a
    table is expected, an alias after a table reference, otherwise a column.
    """
    upper = word.upper()
    if upper in _FUNCTIONS:
        return "function"
    if upper in _PSEUDO:
        return "pseudo"
    if upper in _TYPES:
        return "type"
    if upper in _KEYWORDS:
        return "keyword"
    if schema is not None:
        if schema.resolve(word) is not None:
            return "table"
        if schema.is_known_word(word):
            return "column"
    return name_role(clause)


def name_role(clause: str | None) -> str:
    """What an unknown name is in this clause: table, alias ("other") or column."""
    if clause is None:
        return "other"
    if clause in TABLE_CLAUSES:
        return "table"
    if clause == "after_table":
        return "other"
    return "column"


_BASE: "MiniSqlModel | None" = None


def _base_model() -> "MiniSqlModel":
    global _BASE
    if _BASE is None:
        _BASE = MiniSqlModel(corpus=TRAIN_STATEMENTS)
    return _BASE


class MiniSqlModel:
    """Counts behind completion ranking and typo correction, with bounded scoring helpers."""

    def __init__(self, corpus: Iterable[str] | None = None) -> None:
        self._journal: list[JournalEntry] = []
        self.words = NgramKN(("u", "b", "t"), self._journal.append)
        self.classes = NgramKN(("U", "B", "T"), self._journal.append)
        self._clause_kind: Counter[tuple[str, str]] = Counter()
        self._clause_total: Counter[str] = Counter()
        self._first_words: Counter[str] = Counter()
        self._first_total = 0
        self._accepts: Counter[tuple[str, str]] = Counter()
        self._recent: dict[str, int] = {}
        self._tick = 0
        self.ranker = Ranker()
        if corpus is None:
            self._copy_counts_from(_base_model())
        else:
            for statement in corpus:
                self.learn(statement, journal=False)

    def _copy_counts_from(self, other: "MiniSqlModel") -> None:
        self.words.copy_from(other.words)
        self.classes.copy_from(other.classes)
        self._clause_kind = Counter(other._clause_kind)
        self._clause_total = Counter(other._clause_total)
        self._first_words = Counter(other._first_words)
        self._first_total = other._first_total

    # -- compatibility views ----------------------------------------------
    @property
    def unigrams(self) -> Counter[str]:
        return self.words.unigrams

    @property
    def bigrams(self) -> Counter[tuple[str, str]]:
        return self.words.bigrams

    @property
    def trigrams(self) -> Counter[tuple[str, str, str]]:
        return self.words.trigrams

    # -- learning ----------------------------------------------------------
    def learn(self, sql: str, schema: Any = None, *, journal: bool = True) -> None:
        """Learn from one statement: word and class sequences, clause statistics, recency."""
        words = code_words(sql)
        if not words:
            return
        self.words.observe(words, journal=journal)
        self.classes.observe([word_class(word) for word in words], journal=journal)
        if journal:
            self._touch(words)
        code = strip_non_code(sql)
        matches = list(WORD_RE.finditer(code))
        if not matches:
            return
        self._inc_first(matches[0].group(0), 1, journal)
        for match in matches:
            clause = clause_key(query_position(current_statement_text(code[: match.start()])))
            self._inc_clause(clause, token_kind(match.group(0), schema, clause), 1, journal)

    def observe(self, sql: str) -> None:
        """Count only the word sequences of a statement (no clause statistics)."""
        words = code_words(sql)
        if not words:
            return
        self.words.observe(words, journal=True)
        self.classes.observe([word_class(word) for word in words], journal=True)
        self._touch(words)

    def observe_many(self, statements: Iterable[str]) -> None:
        for statement in statements:
            self.observe(statement)

    def observe_clause_kind(self, clause: str, kind: str) -> None:
        self._inc_clause(clause, kind, 1, journal=True)

    def observe_first_word(self, word: str) -> None:
        self._inc_first(word, 1, journal=True)

    def observe_accept(self, clause: str, word: str) -> None:
        """Count a completion the user accepted in this clause."""
        self._inc_accept(clause, word, 1, journal=True)

    def accept_count(self, clause: str, word: str) -> int:
        return self._accepts.get((clause, word.upper()), 0)

    def drain_journal(self) -> list[JournalEntry]:
        """Return the increments not yet persisted and clear the journal."""
        entries = list(self._journal)
        self._journal.clear()
        return entries

    def apply_count(self, kind: str, key1: str, key2: str, key3: str, count: int) -> None:
        """Add a persisted count back into the model at start-up (not journaled)."""
        if count <= 0:
            return
        if self.words.apply(kind, key1, key2, key3, count):
            return
        if self.classes.apply(kind, key1, key2, key3, count):
            return
        if kind == "c":
            self._inc_clause(key1, key2, count, journal=False)
        elif kind == "f":
            self._inc_first(key1, count, journal=False)
        elif kind == "a":
            self._inc_accept(key1, key2, count, journal=False)

    def _touch(self, words: Iterable[str]) -> None:
        self._tick += 1
        for word in set(words):
            self._recent[word] = self._tick

    def _inc_clause(self, clause: str, kind: str, count: int, journal: bool) -> None:
        self._clause_kind[(clause, kind)] += count
        self._clause_total[clause] += count
        if journal:
            self._journal.append(("c", clause, kind, "", count))

    def _inc_accept(self, clause: str, word: str, count: int, journal: bool) -> None:
        self._accepts[(clause, word.upper())] += count
        if journal:
            self._journal.append(("a", clause, word.upper(), "", count))

    def _inc_first(self, word: str, count: int, journal: bool) -> None:
        self._first_words[word.upper()] += count
        self._first_total += count
        if journal:
            self._journal.append(("f", word.upper(), "", "", count))

    # -- queries -----------------------------------------------------------
    def unigram_count(self, word: str) -> int:
        return self.words.unigrams.get(word.upper(), 0)

    def prior(self, word: str) -> float:
        """Return a 0..1 relative frequency for a word."""
        count = self.unigram_count(word)
        if count <= 0:
            return 0.0
        return min(1.0, math.log1p(count) / math.log1p(self.words.max_unigram))

    def recency(self, word: str) -> float:
        """1 for a word used in the last statement, fading to 0 over a few statements."""
        seen = self._recent.get(word.upper())
        if seen is None:
            return 0.0
        return math.exp(-(self._tick - seen) / _RECENCY_HALF_LIFE)

    def next_score(self, previous: str | None, word: str) -> float:
        """P(next word | previous word), smoothed to 0..1."""
        if not previous:
            return 0.0
        prev = previous.upper()
        total = self.words.bigram_total(prev)
        if total <= 0:
            return 0.0
        count = self.words.bigrams.get((prev, word.upper()), 0)
        return (count + 0.1) / (total + 0.1 * max(1, len(self.words.unigrams)))

    def next_candidates(self, previous: str, *, limit: int = 8) -> list[str]:
        prev = previous.upper()
        pairs = [
            (word, count)
            for (left, word), count in self.words.bigrams.items()
            if left == prev
        ]
        pairs.sort(key=lambda item: (-item[1], item[0]))
        return [word for word, _ in pairs[: max(1, limit)]]

    def confidence(self, previous: str | None, word: str) -> float:
        """Combined context + frequency score (kept for existing callers)."""
        return 0.7 * self.next_score(previous, word) + 0.3 * self.prior(word)

    def kn_probability(self, prev2: str | None, prev1: str | None, word: str) -> float:
        """Interpolated Kneser-Ney P(word | prev2 prev1) over the words themselves."""
        return self.words.probability(
            prev2.upper() if prev2 else None,
            prev1.upper() if prev1 else None,
            word.upper(),
        )

    def class_probability(self, prev2: str | None, prev1: str | None, word: str) -> float:
        """The same over word classes, so ``WHERE <ID> LIKE`` applies to any column name."""
        return self.classes.probability(
            word_class(prev2) if prev2 else None,
            word_class(prev1) if prev1 else None,
            word_class(word),
        )

    def clause_kind_probability(self, clause: str, kind: str) -> float:
        """Smoothed P(token kind | clause), learned from statements."""
        total = self._clause_total.get(clause, 0)
        count = self._clause_kind.get((clause, kind), 0)
        return (count + _KIND_SMOOTHING) / (total + _KIND_SMOOTHING * len(TOKEN_KINDS))

    def first_word_probability(self, word: str) -> float:
        """P(word starts a statement), learned from statements."""
        if self._first_total <= 0:
            return 0.0
        return self._first_words.get(word.upper(), 0) / self._first_total
