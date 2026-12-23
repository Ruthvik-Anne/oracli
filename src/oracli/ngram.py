"""Interpolated Kneser-Ney n-gram counts, with journaling for persistence.

One instance models a sequence of tokens. The SQL model keeps two: one over the
words themselves, and one over word *classes*, where every name that is not SQL
vocabulary becomes ``<ID>``. The class model learns that ``WHERE <ID> LIKE`` is
normal once, and applies it to every table and column a user will ever name.
"""

from __future__ import annotations

from collections import Counter
from typing import Callable, Sequence

__all__ = ["NgramKN", "JournalEntry"]

# (kind, key1, key2, key3, increment). Kinds are the letters given to NgramKN.
JournalEntry = tuple[str, str, str, str, int]

_DISCOUNT = 0.75


class NgramKN:
    def __init__(
        self,
        kinds: tuple[str, str, str],
        emit: Callable[[JournalEntry], None] | None = None,
    ) -> None:
        self._kinds = kinds
        self._emit = emit
        self.unigrams: Counter[str] = Counter()
        self.bigrams: Counter[tuple[str, str]] = Counter()
        self.trigrams: Counter[tuple[str, str, str]] = Counter()
        self.total = 0
        self.max_unigram = 1
        self._bigram_totals: Counter[str] = Counter()
        self._tri_total: Counter[tuple[str, str]] = Counter()
        self._tri_types: Counter[tuple[str, str]] = Counter()
        self._cont_bi: Counter[tuple[str, str]] = Counter()
        self._cont_total: Counter[str] = Counter()
        self._cont_types: Counter[str] = Counter()
        self._uni_cont: Counter[str] = Counter()
        self._uni_total = 0

    def copy_from(self, other: "NgramKN") -> None:
        """Replace this model's counts with a copy of another's (not journaled)."""
        for name in (
            "unigrams", "bigrams", "trigrams", "_bigram_totals", "_tri_total",
            "_tri_types", "_cont_bi", "_cont_total", "_cont_types", "_uni_cont",
        ):
            setattr(self, name, Counter(getattr(other, name)))
        self.total = other.total
        self.max_unigram = other.max_unigram
        self._uni_total = other._uni_total

    # -- counting ----------------------------------------------------------
    def observe(self, words: Sequence[str], *, journal: bool) -> None:
        for word in words:
            self.add_unigram(word, 1, journal)
        for left, right in zip(words, words[1:]):
            self.add_bigram(left, right, 1, journal)
        for a, b, c in zip(words, words[1:], words[2:]):
            self.add_trigram(a, b, c, 1, journal)

    def apply(self, kind: str, key1: str, key2: str, key3: str, count: int) -> bool:
        """Load one persisted count; returns False when the kind is not this model's."""
        if kind == self._kinds[0]:
            self.add_unigram(key1, count, False)
        elif kind == self._kinds[1]:
            self.add_bigram(key1, key2, count, False)
        elif kind == self._kinds[2]:
            self.add_trigram(key1, key2, key3, count, False)
        else:
            return False
        return True

    def add_unigram(self, word: str, count: int, journal: bool) -> None:
        self.unigrams[word] += count
        self.total += count
        self.max_unigram = max(self.max_unigram, self.unigrams[word])
        if journal and self._emit:
            self._emit((self._kinds[0], word, "", "", count))

    def add_bigram(self, left: str, right: str, count: int, journal: bool) -> None:
        if self.bigrams[(left, right)] == 0:
            self._uni_cont[right] += 1
            self._uni_total += 1
        self.bigrams[(left, right)] += count
        self._bigram_totals[left] += count
        if journal and self._emit:
            self._emit((self._kinds[1], left, right, "", count))

    def add_trigram(self, a: str, b: str, c: str, count: int, journal: bool) -> None:
        if self.trigrams[(a, b, c)] == 0:
            if self._cont_bi[(b, c)] == 0:
                self._cont_types[b] += 1
            self._cont_bi[(b, c)] += 1
            self._cont_total[b] += 1
            self._tri_types[(a, b)] += 1
        self.trigrams[(a, b, c)] += count
        self._tri_total[(a, b)] += count
        if journal and self._emit:
            self._emit((self._kinds[2], a, b, c, count))

    # -- queries -----------------------------------------------------------
    def bigram_total(self, left: str) -> int:
        return self._bigram_totals.get(left, 0)

    def probability(self, prev2: str | None, prev1: str | None, word: str) -> float:
        """Interpolated Kneser-Ney P(word | prev2 prev1), backing off to shorter contexts."""
        if prev1 is None:
            return self._unigram(word)
        if prev2 is None:
            return self._bigram(prev1, word)
        return self._trigram(prev2, prev1, word)

    def _unigram(self, word: str) -> float:
        if self._uni_total <= 0:
            return 0.0
        return self._uni_cont.get(word, 0) / self._uni_total

    def _bigram(self, left: str, word: str) -> float:
        lower = self._unigram(word)
        total = self._cont_total.get(left, 0)
        if total <= 0:
            return lower
        numerator = max(self._cont_bi.get((left, word), 0) - _DISCOUNT, 0.0)
        backoff = _DISCOUNT * self._cont_types.get(left, 0) / total
        return numerator / total + backoff * lower

    def _trigram(self, a: str, b: str, word: str) -> float:
        lower = self._bigram(b, word)
        total = self._tri_total.get((a, b), 0)
        if total <= 0:
            return lower
        numerator = max(self.trigrams.get((a, b, word), 0) - _DISCOUNT, 0.0)
        backoff = _DISCOUNT * self._tri_types.get((a, b), 0) / total
        return numerator / total + backoff * lower
