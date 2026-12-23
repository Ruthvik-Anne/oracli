"""Small SQL lexical helpers shared by completion, autocorrection and the model.

This is intentionally not a SQL parser. It only distinguishes code from
strings/comments and extracts identifier-like words, which is enough for a
useful inline editor.
"""

from __future__ import annotations

import re

__all__ = [
    "LexState",
    "state_at",
    "strip_non_code",
    "iter_code_words",
    "code_words",
    "word_before_cursor",
    "previous_code_word",
    "current_statement_text",
    "is_identifier",
    "WORD_RE",
]

WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_$#]*")
_Q_PREFIX_RE = re.compile(r"(?:n)?q'", re.IGNORECASE)
_Q_CLOSE = {"[": "]", "{": "}", "(": ")", "<": ">"}

LexState = str  # "code" | "string" | "comment" | "quoted"


def state_at(text: str, index: int) -> LexState:
    """Return the lexical state at ``index`` (0 <= index <= len(text))."""
    limit = max(0, min(int(index), len(text)))
    i = 0
    while i < limit:
        if text.startswith("--", i):
            newline = text.find("\n", i + 2)
            if newline == -1 or newline >= limit:
                return "comment"
            i = newline + 1
            continue
        if text.startswith("/*", i):
            end = text.find("*/", i + 2)
            if end == -1 or end + 2 > limit:
                return "comment"
            i = end + 2
            continue

        q_match = _Q_PREFIX_RE.match(text, i)
        if q_match and q_match.end() < len(text):
            opener = text[q_match.end()]
            closer = _Q_CLOSE.get(opener, opener)
            end = text.find(closer + "'", q_match.end() + 1)
            if end == -1 or end + 2 > limit:
                return "string"
            i = end + 2
            continue

        ch = text[i]
        if ch == "'":
            i += 1
            closed = False
            while i < limit:
                if text[i] == "'":
                    if i + 1 < limit and text[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    closed = True
                    break
                i += 1
            if not closed:
                return "string"
            continue

        if ch == '"':
            i += 1
            closed = False
            while i < limit:
                if text[i] == '"':
                    if i + 1 < limit and text[i + 1] == '"':
                        i += 2
                        continue
                    i += 1
                    closed = True
                    break
                i += 1
            if not closed:
                return "quoted"
            continue

        i += 1
    return "code"


def strip_non_code(text: str) -> str:
    """Replace strings and comments with spaces, preserving length/newlines."""
    out = list(text)
    i = 0
    n = len(text)
    while i < n:
        if text.startswith("--", i):
            newline = text.find("\n", i + 2)
            end = n if newline == -1 else newline
            for k in range(i, end):
                out[k] = " "
            i = end
            continue
        if text.startswith("/*", i):
            end = text.find("*/", i + 2)
            end = n if end == -1 else end + 2
            for k in range(i, end):
                if out[k] != "\n":
                    out[k] = " "
            i = end
            continue

        q_match = _Q_PREFIX_RE.match(text, i)
        if q_match:
            opener_index = q_match.end()
            if opener_index < n:
                opener = text[opener_index]
                closer = _Q_CLOSE.get(opener, opener)
                end = text.find(closer + "'", opener_index + 1)
                end = n if end == -1 else end + 2
                for k in range(i, end):
                    if out[k] != "\n":
                        out[k] = " "
                i = end
                continue

        ch = text[i]
        if ch == "'":
            start = i
            i += 1
            while i < n:
                if text[i] == "'":
                    if i + 1 < n and text[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            for k in range(start, i):
                if out[k] != "\n":
                    out[k] = " "
            continue

        if ch == '"':
            start = i
            i += 1
            while i < n:
                if text[i] == '"':
                    if i + 1 < n and text[i + 1] == '"':
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            for k in range(start, i):
                if out[k] != "\n":
                    out[k] = " "
            continue

        i += 1
    return "".join(out)


def iter_code_words(text: str):
    """Yield ``(word, start, end)`` for words outside strings/comments."""
    stripped = strip_non_code(text)
    for match in WORD_RE.finditer(stripped):
        yield match.group(0), match.start(), match.end()


def code_words(text: str) -> list[str]:
    return [word.upper() for word, _, _ in iter_code_words(text)]


def word_before_cursor(text: str) -> tuple[str, int]:
    """Return the identifier immediately before the end of ``text`` and its start."""
    if not text:
        return "", 0
    index = len(text)
    start = index
    while start > 0 and (text[start - 1].isalnum() or text[start - 1] in "_$#"):
        start -= 1
    word = text[start:index]
    if word and (word[0].isalpha() or word[0] == "_"):
        return word, start
    return "", index


def previous_code_word(text: str, *, before: int | None = None) -> str | None:
    limit = len(text) if before is None else max(0, min(before, len(text)))
    prefix = strip_non_code(text[:limit])
    words = WORD_RE.findall(prefix)
    return words[-1].upper() if words else None


def current_statement_text(text: str) -> str:
    """Return text after the last top-level semicolon."""
    stripped = strip_non_code(text)
    index = stripped.rfind(";")
    return text[index + 1 :] if index >= 0 else text


def is_identifier(word: str) -> bool:
    return bool(WORD_RE.fullmatch(word))
