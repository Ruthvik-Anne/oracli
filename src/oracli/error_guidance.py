"""Parsing Oracle error text and choosing guidance for it."""

from __future__ import annotations

import re
from dataclasses import dataclass

from oracli.error_catalog import ErrorCatalog, ErrorEntry, format_guidance, normalize_code

__all__ = ["ParsedError", "guidance_for", "parse_error"]

_CODE_RE = re.compile(r"(?<![A-Za-z0-9])(ORA|PLS|SP2)-(\d+)(?!\d)", re.IGNORECASE)
_POSITION_RE = re.compile(r"\bline\s+(\d+),\s*column\s+(\d+)", re.IGNORECASE)
_DRIVER_HELP_PREFIX = "Help: https://docs.oracle.com/error-help/"


@dataclass(frozen=True)
class ParsedError:
    raw_text: str
    codes: tuple[str, ...]
    line_number: int | None = None
    column_number: int | None = None
    offset: int | None = None

    @property
    def primary_code(self) -> str | None:
        return self.codes[0] if self.codes else None

    def distinct_codes(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(self.codes))


def parse_error(
    error_text: str,
    *,
    statement: str | None = None,
    offset: int | None = None,
) -> ParsedError:
    """Extract codes and location information from an Oracle/driver error.

    ``offset`` is the one-based character position of a SQL parse error in
    ``statement``, which is how python-oracledb reports Oracle parse errors.
    """
    text = _strip_driver_help(error_text)
    codes: list[str] = []
    for match in _CODE_RE.finditer(text):
        canonical = normalize_code(match.group(0))
        if canonical:
            codes.append(canonical)

    line_number: int | None = None
    column_number: int | None = None

    if offset is not None and statement:
        index = max(0, min(int(offset) - 1, len(statement)))
        line_number = statement.count("\n", 0, index) + 1
        line_start = statement.rfind("\n", 0, index) + 1
        column_number = index - line_start + 1
    else:
        position = _POSITION_RE.search(text)
        if position:
            line_number = int(position.group(1))
            column_number = int(position.group(2))

    return ParsedError(
        raw_text=text,
        codes=tuple(codes),
        line_number=line_number,
        column_number=column_number,
        offset=offset,
    )


def _strip_driver_help(error_text: str) -> str:
    lines = [
        line
        for line in str(error_text).replace("\r\n", "\n").split("\n")
        if not line.strip().startswith(_DRIVER_HELP_PREFIX)
    ]
    return "\n".join(lines).strip()


# Generic wrapper codes that almost always have a more specific companion.
_WRAPPER_CODES = frozenset({"ORA-06550"})


def guidance_for(
    parsed: ParsedError,
    catalog: ErrorCatalog,
    *,
    full: bool = False,
) -> list[str]:
    """Pick the most useful catalog entry for a parsed error."""
    best: ErrorEntry | None = None
    for code in parsed.distinct_codes():
        if code in _WRAPPER_CODES:
            continue
        best = catalog.get(code)
        if best is not None:
            break
    if best is None:
        for code in parsed.distinct_codes():
            best = catalog.get(code)
            if best is not None:
                break
    if best is None:
        return []
    return format_guidance(best, full=full)
