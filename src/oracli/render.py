"""SQL*Plus-flavoured rendering of result sets and feedback messages."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, Sequence

from oracli.settings import Settings

Line = tuple[str, "str | None"]

STYLE_HEADER = "bold"
STYLE_RULE = "dim"
STYLE_FEEDBACK = "cyan"
STYLE_ERROR = "bold red"
STYLE_GUIDANCE = "prose"
STYLE_GUIDANCE_HEAD = "heading"
STYLE_TIMING = "dim"
STYLE_WARNING = "yellow"

_LOB_DISPLAY_LIMIT = 4000

_DML_PAST = {
    "INSERT": "created",
    "UPDATE": "updated",
    "DELETE": "deleted",
    "MERGE": "merged",
}


def format_scalar(value: Any, *, null_text: str = "") -> str:
    """Format one Oracle value for a SQL*Plus-style cell."""
    if value is None:
        return null_text
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, datetime):
        return value.isoformat(sep=" ")
    if isinstance(value, (date, time)):
        return value.isoformat()
    if isinstance(value, timedelta):
        return str(value)
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex().upper()
    if hasattr(value, "read") and callable(value.read):
        # CLOB / BLOB locators returned by python-oracledb.
        try:
            data = value.read()
        except Exception:
            return str(value)
        text = data.hex().upper() if isinstance(data, (bytes, bytearray)) else str(data)
        return _sanitize_cell(text)
    return _sanitize_cell(str(value))


def _sanitize_cell(text: str) -> str:
    text = text.replace("\r\n", "\\n").replace("\r", "\\r").replace("\n", "\\n")
    text = text.replace("\t", "    ")
    if len(text) > _LOB_DISPLAY_LIMIT:
        return text[:_LOB_DISPLAY_LIMIT] + "…"
    return text


def _is_numeric(value: Any) -> bool:
    return isinstance(value, (int, float, Decimal)) and not isinstance(value, bool)


def render_table(
    columns: Sequence[str],
    rows: Sequence[Sequence[Any]],
    *,
    numeric: Sequence[bool] | None = None,
    heading: bool = True,
    pagesize: int = 14,
    null_text: str = "",
    max_width: int | None = None,
    continuous: bool = False,
) -> list[Line]:
    """Render rows as a SQL*Plus-style table with dashed underlines.

    Column widths are derived from the data so values are never truncated.
    When ``max_width`` is given and the natural table is wider, columns are
    narrowed and cell contents wrap onto continuation lines until the table
    fits. ``pagesize`` follows SQL*Plus semantics: 0 disables headings and
    page breaks; otherwise the header repeats after ``pagesize - 3`` data rows
    (SQL*Plus reserves lines for the heading, underline, and trailing blank).
    ``continuous`` is used by the full-screen transcript, which scrolls on its
    own and therefore never needs repeating page headings: ``heading`` still
    controls the header, but ``pagesize`` does not insert breaks.
    """
    if not rows:
        return []

    width_count = len(columns)
    cells: list[list[str]] = []
    for row in rows:
        values = list(row)
        if len(values) < width_count:
            values.extend([None] * (width_count - len(values)))
        cells.append([format_scalar(v, null_text=null_text) for v in values[:width_count]])

    if numeric is None:
        numeric_flags = []
        for index in range(width_count):
            values = [row[index] for row in rows if len(row) > index]
            numeric_flags.append(any(_is_numeric(v) for v in values))
    else:
        numeric_flags = [bool(flag) for flag in numeric][:width_count]
        numeric_flags.extend([False] * (width_count - len(numeric_flags)))

    headers = [str(col) for col in columns]
    natural = [
        max(len(headers[index]), max((len(row[index]) for row in cells), default=0), 1)
        for index in range(width_count)
    ]
    if max_width is not None:
        spanned = sum(natural) + max(0, width_count - 1)
        widths = natural if spanned <= max_width else _fit_widths(natural, max_width)
    else:
        widths = natural

    def layout_row(values: Sequence[str], *, numeric_align: bool) -> list[str]:
        chunks = [_chunk_text(str(value), widths[i]) for i, value in enumerate(values)]
        height = max((len(chunk) for chunk in chunks), default=1)
        result: list[str] = []
        for line_no in range(height):
            parts: list[str] = []
            for index, chunk in enumerate(chunks):
                text = chunk[line_no] if line_no < len(chunk) else ""
                if numeric_align and numeric_flags[index] and line_no == 0:
                    parts.append(text.rjust(widths[index]))
                else:
                    parts.append(text.ljust(widths[index]))
            result.append(" ".join(parts).rstrip())
        return result

    data_rows = [layout_row(row, numeric_align=True) for row in cells]
    header_lines = layout_row(headers, numeric_align=False)
    rule_line = " ".join("-" * width for width in widths)

    show_heading = bool(heading) and (continuous or pagesize != 0)
    if not show_heading:
        return [(text, None) for lines in data_rows for text in lines]

    if continuous or pagesize <= 0:
        result_lines: list[Line] = [(text, STYLE_HEADER) for text in header_lines]
        result_lines.append((rule_line, STYLE_RULE))
        result_lines.extend((text, None) for lines in data_rows for text in lines)
        return result_lines

    max_data_lines = max(1, pagesize - 3)
    pages: list[list[str]] = []
    current: list[str] = []
    for row_lines in data_rows:
        if current and len(current) + len(row_lines) > max_data_lines:
            pages.append(current)
            current = []
        current.extend(row_lines)
    if current:
        pages.append(current)

    lines: list[Line] = []
    for page_index, page in enumerate(pages):
        if page_index:
            lines.append(("", None))
        lines.extend((text, STYLE_HEADER) for text in header_lines)
        lines.append((rule_line, STYLE_RULE))
        lines.extend((text, None) for text in page)
    return lines


def render_describe(
    rows: Sequence[tuple[str, str, str]] | Sequence[Sequence[Any]],
) -> list[Line]:
    """Render ``(name, null_text, type_text)`` rows like SQL*Plus ``DESC``.

    SQL*Plus uses fixed minimum columns (41 for the object name, 8 for
    ``Null?`` and 28 for the data type) with a leading space; wider names or
    type descriptions expand their column instead of being cut off.
    """
    normalized: list[tuple[str, str, str]] = []
    for row in rows:
        values = list(row)
        values.extend([""] * (3 - len(values)))
        normalized.append((str(values[0]), str(values[1] or ""), str(values[2])))

    name_width = max([41, *(len(name) for name, _, _ in normalized)])
    null_width = 8
    type_width = max([28, *(len(type_text) for _, _, type_text in normalized)])

    header = (
        " "
        + "Name".ljust(name_width)
        + " "
        + "Null?".ljust(null_width)
        + " "
        + "Type"
    )
    rule = (
        " "
        + "-" * name_width
        + " "
        + "-" * null_width
        + " "
        + "-" * type_width
    )
    lines: list[Line] = [(header, STYLE_HEADER), (rule, STYLE_RULE)]
    for name, null_text, type_text in normalized:
        text = (
            " "
            + name.ljust(name_width)
            + " "
            + null_text.ljust(null_width)
            + " "
            + type_text.ljust(type_width)
        ).rstrip()
        lines.append((text, None))
    return lines


def _fit_widths(widths: list[int], max_width: int) -> list[int]:
    """Shrink natural column widths so the table fits ``max_width`` columns."""
    count = len(widths)
    if count == 1:
        return [max(1, max_width)]
    available = max(count, max_width - (count - 1))
    target = list(widths)
    # Small columns keep their full width until larger ones have shrunk;
    # every column may go down to one character if space is really tight.
    lower = [min(width, 4) for width in widths]
    while sum(target) > available:
        candidates = [i for i in range(count) if target[i] > lower[i]]
        if candidates:
            index = max(candidates, key=lambda i: (target[i] - lower[i], target[i]))
        else:
            index = max(range(count), key=lambda i: target[i])
            if target[index] <= 1:
                break
        target[index] -= 1
    return target


def _chunk_text(text: str, width: int) -> list[str]:
    width = max(1, int(width))
    if not text:
        return [""]
    return [text[start : start + width] for start in range(0, len(text), width)]


def query_feedback(row_count: int, settings: Settings) -> str | None:
    if row_count == 0:
        return "no rows selected." if settings.feedback > 0 else None
    if not settings.feedback_visible(row_count):
        return None
    noun = "row" if row_count == 1 else "rows"
    return f"{row_count} {noun} selected."


def dml_feedback(verb: str, row_count: int, settings: Settings) -> str | None:
    count = max(int(row_count), 0)
    if not settings.feedback_visible(count):
        return None
    noun = "row" if count == 1 else "rows"
    action = _DML_PAST.get(verb.upper(), "affected")
    return f"{count} {noun} {action}."


def completion_feedback(completion_text: str | None, settings: Settings) -> str | None:
    if not completion_text or settings.feedback <= 0:
        return None
    return completion_text


def format_elapsed(seconds: float, *, prefix: str = "Elapsed: ") -> str:
    centis = max(0, int(round(seconds * 100)))
    hours, centis = divmod(centis, 360000)
    minutes, centis = divmod(centis, 6000)
    secs, centis = divmod(centis, 100)
    return f"{prefix}{hours:02d}:{minutes:02d}:{secs:02d}.{centis:02d}"


@dataclass(frozen=True)
class ErrorExcerpt:
    """The echoed statement excerpt SQL*Plus shows above an error."""

    lines: list[str]


def render_error_excerpt(
    statement: str,
    line_number: int | None,
    column_number: int | None,
) -> list[str]:
    """Return the statement echo with a ``*`` marker, SQL*Plus style.

    Only the reported source line (and its marker) is shown, which keeps long
    multiline statements readable. Returns an empty list when location
    information is missing.
    """
    if not statement or line_number is None or line_number < 1:
        return []
    source_lines = statement.split("\n")
    if line_number > len(source_lines):
        return []
    source = source_lines[line_number - 1]
    excerpt = [source]
    if column_number is not None and column_number >= 1:
        excerpt.append(" " * (column_number - 1) + "*")
    return excerpt


def render_error_header(
    line_number: int | None,
    column_number: int | None = None,
) -> str:
    if line_number is None:
        return "ERROR:"
    return f"ERROR at line {line_number}:"
