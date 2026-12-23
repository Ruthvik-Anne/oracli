"""Keyboard-aware typo model, shared by training, evaluation and the corrector.

Typing errors are not uniform: fingers hit a neighbouring key, swap two letters,
drop a letter, or stop early. This module describes those errors so the
corrector can score "how likely is this typo for that word" and so training can
generate realistic mistakes.
"""

from __future__ import annotations

import random

__all__ = [
    "damerau_levenshtein",
    "keyboard_cost",
    "edit_profile",
    "typo_variants",
    "random_typo",
    "EditProfile",
]

_ROWS = ("qwertyuiop", "asdfghjkl", "zxcvbnm")
_POSITION = {ch: (r, c) for r, row in enumerate(_ROWS) for c, ch in enumerate(row)}
_NEIGHBOUR_OFFSETS = ((0, -1), (0, 1), (-1, 0), (-1, 1), (1, -1), (1, 0))


def _neighbours(ch: str) -> set[str]:
    base = _POSITION.get(ch.lower())
    if base is None:
        return set()
    found: set[str] = set()
    for dr, dc in _NEIGHBOUR_OFFSETS:
        key = (base[0] + dr, base[1] + dc)
        for letter, position in _POSITION.items():
            if position == key:
                found.add(letter)
    return found


_NEIGHBOURS = {ch: _neighbours(ch) for ch in _POSITION}


def keyboard_cost(typed: str, intended: str) -> float:
    """Cost of typing ``typed`` when ``intended`` was meant: 0 same, 0.5 adjacent key, 1 otherwise."""
    a, b = typed.lower(), intended.lower()
    if a == b:
        return 0.0
    return 0.5 if b in _NEIGHBOURS.get(a, ()) else 1.0


class EditProfile:
    """How a typed word differs from a candidate, in terms useful for scoring."""

    __slots__ = (
        "distance", "transposition", "truncation", "keyboard", "same_first",
        "same_last", "length_gap", "bigram",
    )

    def __init__(self, distance: int, transposition: bool, truncation: bool, keyboard: float,
                 same_first: bool, same_last: bool, length_gap: float, bigram: float) -> None:
        self.distance = distance
        self.transposition = transposition
        self.truncation = truncation
        self.keyboard = keyboard
        self.same_first = same_first
        self.same_last = same_last
        self.length_gap = length_gap
        self.bigram = bigram


def _bigrams(text: str) -> set[str]:
    padded = f" {text} "
    return {padded[i : i + 2] for i in range(len(padded) - 1)}


def edit_profile(typed: str, candidate: str, max_distance: int = 2) -> EditProfile | None:
    """Describe the edit from ``candidate`` to ``typed``; ``None`` when it is too far apart."""
    a, b = typed.upper(), candidate.upper()
    truncation = len(a) >= 3 and len(a) < len(b) and b.startswith(a)
    distance = damerau_levenshtein(a, b, max(max_distance, len(b) - len(a) if truncation else 0))
    if distance > max_distance and not truncation:
        return None
    transposition = distance == 1 and len(a) == len(b) and a != b and sorted(a) == sorted(b)
    keyboard = 0.0
    if len(a) == len(b) and not transposition:
        keyboard = sum(keyboard_cost(x, y) for x, y in zip(a, b)) / max(1, len(b))
    elif not truncation:
        keyboard = distance / max(1, len(b))
    left, right = _bigrams(a), _bigrams(b)
    overlap = len(left & right) / max(1, len(left | right))
    return EditProfile(
        distance=distance,
        transposition=transposition,
        truncation=truncation,
        keyboard=keyboard,
        same_first=a[:1] == b[:1],
        same_last=a[-1:] == b[-1:],
        length_gap=abs(len(a) - len(b)) / max(1, len(b)),
        bigram=overlap,
    )


def damerau_levenshtein(a: str, b: str, max_distance: int = 2) -> int:
    """Damerau-Levenshtein distance with an early cutoff (returns ``max_distance + 1`` past it)."""
    if a == b:
        return 0
    if abs(len(a) - len(b)) > max_distance:
        return max_distance + 1
    if not a:
        return len(b)
    if not b:
        return len(a)

    previous_previous: list[int] | None = None
    previous = list(range(len(b) + 1))
    for i, char_a in enumerate(a, start=1):
        current = [i] + [0] * len(b)
        row_min = current[0]
        for j, char_b in enumerate(b, start=1):
            cost = 0 if char_a == char_b else 1
            value = min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + cost)
            if (
                previous_previous is not None
                and i > 1
                and j > 1
                and char_a == b[j - 2]
                and a[i - 2] == char_b
            ):
                value = min(value, previous_previous[j - 2] + 1)
            current[j] = value
            row_min = min(row_min, value)
        if row_min > max_distance:
            return max_distance + 1
        previous_previous = previous
        previous = current
    return previous[-1]


def typo_variants(word: str) -> list[tuple[str, str]]:
    """Every single-edit typo of ``word`` as ``(typo, kind)``: delete, swap, key slip, double, stop early."""
    text = word.lower()
    found: dict[str, str] = {}

    def add(typo: str, kind: str) -> None:
        if typo and typo != text and len(typo) >= 2 and typo not in found:
            found[typo] = kind

    for i in range(len(text)):
        add(text[:i] + text[i + 1 :], "delete")
    for i in range(len(text) - 1):
        if text[i] != text[i + 1]:
            add(text[:i] + text[i + 1] + text[i] + text[i + 2 :], "swap")
    for i, ch in enumerate(text):
        for near in sorted(_NEIGHBOURS.get(ch, ())):
            add(text[:i] + near + text[i + 1 :], "slip")
        add(text[:i] + ch + text[i:], "double")
    for cut in range(3, len(text)):
        add(text[:cut], "stop")
    return [(typo, kind) for typo, kind in found.items()]


def random_typo(word: str, rng: random.Random) -> tuple[str, str] | None:
    variants = typo_variants(word)
    return rng.choice(variants) if variants else None
