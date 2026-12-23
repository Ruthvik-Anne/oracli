"""SQL*Plus-style statement and command splitting.

The splitter is lexical, not a SQL parser. It understands the pieces that
matter for SQL*Plus input:

* SQL statements end with a semicolon outside strings and comments.
* PL/SQL blocks (anonymous blocks and procedural CREATE statements) end with a
  line containing only ``/``.
* ``/`` on its own line also executes the current SQL buffer.
* SQL*Plus commands are line-oriented and are recognized only when no SQL
  buffer is open.
* A line that is neither a SQL*Plus command nor the start of a SQL/PLSQL
  statement raises ``UnknownCommandError`` (SQL*Plus ``SP2-0734``).

Substitution variables are deliberately handled later, by the script runner,
so this module stays deterministic and easy to test.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable, Iterator, Union


@dataclass(frozen=True)
class SqlStatement:
    """One SQL or PL/SQL statement, ready for ``cursor.execute``."""

    text: str
    line: int
    is_plsql: bool = False


@dataclass(frozen=True)
class PlusCommand:
    """A SQL*Plus command line such as ``SET SERVEROUTPUT ON``."""

    name: str
    argument: str
    raw: str
    line: int


@dataclass(frozen=True)
class Slash:
    """A bare slash on a line: rerun the previous SQL buffer."""

    line: int


@dataclass(frozen=True)
class UnknownCommand:
    """A line that is neither a SQL*Plus command nor SQL (``SP2-0734``).

    The splitter yields it so a script can report the problem and continue
    with the next line, as SQL*Plus does.
    """

    raw: str
    line: int

    @property
    def message(self) -> str:
        excerpt = self.raw.strip()
        shown = excerpt[:10] + ("..." if len(excerpt) > 10 else "")
        return f'SP2-0734: unknown command beginning "{shown}" - rest of line ignored.'


ScriptItem = Union[SqlStatement, PlusCommand, Slash, UnknownCommand]


class IncompleteStatementError(ValueError):
    """A script ended with an unterminated SQL or PL/SQL statement."""

    def __init__(self, line: int, text: str) -> None:
        self.line = line
        self.text = text
        excerpt = text.strip().splitlines()[0] if text.strip() else ""
        super().__init__(
            f"unterminated statement starting at line {line}: {excerpt!r}"
        )


_COMMAND_ALIASES: dict[str, str] = {
    "CONNECT": "CONNECT",
    "CONN": "CONNECT",
    "DISCONNECT": "DISCONNECT",
    "DISC": "DISCONNECT",
    "EXIT": "EXIT",
    "QUIT": "EXIT",
    "DESCRIBE": "DESCRIBE",
    "DESC": "DESCRIBE",
    "DEFINE": "DEFINE",
    "DEF": "DEFINE",
    "UNDEFINE": "UNDEFINE",
    "UNDEF": "UNDEFINE",
    "SPOOL": "SPOOL",
    "SPO": "SPOOL",
    "WHENEVER": "WHENEVER",
    "WHENE": "WHENEVER",
    "PROMPT": "PROMPT",
    "PRO": "PROMPT",
    "REMARK": "REMARK",
    "REM": "REMARK",
    "SHOW": "SHOW",
    "SHO": "SHOW",
    "HELP": "HELP",
    "HEL": "HELP",
    "START": "START",
    "STA": "START",
    "ACCEPT": "ACCEPT",
    "ACC": "ACCEPT",
    "SET": "SET",
    "EXECUTE": "EXECUTE",
    "EXEC": "EXECUTE",
    # Recognized so the runner can give a useful "not supported" message
    # instead of sending a SQL*Plus command to Oracle as SQL.
    "COLUMN": "COLUMN",
    "COL": "COLUMN",
    "BREAK": "BREAK",
    "BRE": "BREAK",
    "COMPUTE": "COMPUTE",
    "COMP": "COMPUTE",
    "TTITLE": "TTITLE",
    "TTI": "TTITLE",
    "BTITLE": "BTITLE",
    "BTI": "BTITLE",
    "CLEAR": "CLEAR",
    "CL": "CLEAR",
    "VARIABLE": "VARIABLE",
    "VAR": "VARIABLE",
    "PRINT": "PRINT",
    "PRI": "PRINT",
    "RUN": "RUN",
    "R": "RUN",
    "LIST": "LIST",
    "L": "LIST",
    "HOST": "HOST",
    "PAUSE": "PAUSE",
    "STORE": "STORE",
    "SAVE": "SAVE",
    "GET": "GET",
    "EDIT": "EDIT",
}

# SET followed by one of these words is a SQL statement, not SQL*Plus SET.
_SQL_SET_CONTEXTS = {"TRANSACTION", "ROLE", "CONSTRAINTS", "CONSTRAINT"}

# First words that begin SQL or PL/SQL input. Anything else at the start of a
# line (when no SQL buffer is open) is treated like SQL*Plus SP2-0734.
_SQL_STARTERS = {
    "SELECT",
    "WITH",
    "INSERT",
    "UPDATE",
    "DELETE",
    "MERGE",
    "CREATE",
    "ALTER",
    "DROP",
    "TRUNCATE",
    "GRANT",
    "REVOKE",
    "COMMENT",
    "RENAME",
    "ANALYZE",
    "EXPLAIN",
    "LOCK",
    "CALL",
    "FLASHBACK",
    "PURGE",
    "AUDIT",
    "NOAUDIT",
    "BEGIN",
    "DECLARE",
    "SET",  # only the SQL forms (SET TRANSACTION, SET ROLE, ...)
}

_PLSQL_START_RE = re.compile(
    r"""^\s*(?:
        DECLARE\b
        | BEGIN\b
        | CREATE\s+(?:OR\s+REPLACE\s+)?(?:(?:NON)?EDITIONABLE\s+)?
          (?:
              FUNCTION\b
              | PROCEDURE\b
              | PACKAGE(?:\s+BODY)?\b
              | TRIGGER\b
              | TYPE(?:\s+BODY)?\b
          )
    )""",
    re.IGNORECASE | re.VERBOSE,
)

_Q_QUOTE_PREFIX_RE = re.compile(r"(?:n)?q'", re.IGNORECASE)

_CLOSING_Q_DELIMITER = {
    "[": "]",
    "{": "}",
    "(": ")",
    "<": ">",
}


def split_script(
    text: str, *, allow_unterminated_final: bool = False
) -> list[ScriptItem]:
    """Split SQL*Plus script text into executable items.

    With ``allow_unterminated_final=True`` the final SQL or PL/SQL buffer is
    emitted even without its normal terminator. Interactive editor input uses
    that mode because Enter/F5 submits the whole buffer. Script files leave it
    off so missing terminators are reported instead of silently dropped.
    """
    return list(iter_script(text, allow_unterminated_final=allow_unterminated_final))


def iter_script(
    text: str, *, allow_unterminated_final: bool = False
) -> Iterator[ScriptItem]:
    """Yield script items as they complete, raising at the end if incomplete.

    Yielding lazily means earlier statements of a script still run before a
    later unterminated statement is reported, matching SQL*Plus.
    """
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.splitlines()

    buffer: list[str] = []
    start_line: int | None = None
    in_plsql = False
    leading_block_comment = False

    def finish_buffer(statement_text: str, plsql: bool) -> Iterator[ScriptItem]:
        nonlocal buffer, start_line, in_plsql
        stripped = statement_text.strip()
        if stripped and start_line is not None:
            yield SqlStatement(stripped, line=start_line, is_plsql=plsql)
        buffer = []
        start_line = None
        in_plsql = False

    for lineno, line in enumerate(lines, start=1):
        if not buffer:
            code, leading_block_comment, started_in_block = _consume_leading_comments(
                line, leading_block_comment
            )
            if leading_block_comment:
                # We are still inside a leading /* ... */ comment.
                continue
            if not code.strip():
                continue

            command = _parse_command(code, lineno)
            if command is not None:
                if command.name != "REMARK":
                    yield command
                continue

            if code.strip() == "/":
                yield Slash(line=lineno)
                continue

            if not _looks_like_sql_start(code):
                yield UnknownCommand(raw=line, line=lineno)
                continue

            buffer = [code if started_in_block else line]
            start_line = lineno
            in_plsql = _looks_like_plsql(code)
            if not in_plsql and _has_terminating_semicolon("\n".join(buffer)):
                yield from finish_buffer(_strip_sql_terminator("\n".join(buffer)), False)
            continue

        # A SQL or PL/SQL buffer is open.
        if line.strip() == "/":
            yield from finish_buffer("\n".join(buffer), in_plsql)
            continue

        buffer.append(line)
        if not in_plsql and _has_terminating_semicolon("\n".join(buffer)):
            yield from finish_buffer(_strip_sql_terminator("\n".join(buffer)), False)

    if buffer:
        pending = "\n".join(buffer).strip()
        if allow_unterminated_final:
            yield from finish_buffer(pending, in_plsql)
        else:
            raise IncompleteStatementError(start_line or 1, pending)


def split_interactive(text: str) -> list[ScriptItem]:
    """Split an editor buffer into statements, accepting a final un-terminated one."""
    return split_script(text, allow_unterminated_final=True)


def iter_interactive(text: str) -> Iterator[ScriptItem]:
    return iter_script(text, allow_unterminated_final=True)


def _looks_like_sql_start(code: str) -> bool:
    stripped = code.lstrip()
    if stripped.startswith("("):
        return True
    match = re.match(r"[A-Za-z]+", stripped)
    if not match:
        return False
    word = match.group(0).upper()
    if word not in _SQL_STARTERS:
        return False
    if word == "SET":
        # SQL forms of SET were already allowed through _parse_command.
        rest = stripped[match.end() :].lstrip()
        second = re.match(r"[A-Za-z]+", rest)
        return bool(second and second.group(0).upper() in _SQL_SET_CONTEXTS)
    return True


def _looks_like_plsql(code: str) -> bool:
    # Remove a leading self-contained block comment for the classification.
    candidate = code.lstrip()
    while candidate.startswith("/*"):
        end = candidate.find("*/", 2)
        if end == -1:
            return False
        candidate = candidate[end + 2 :].lstrip()
    return bool(_PLSQL_START_RE.match(candidate))


def _parse_command(code: str, line: int) -> PlusCommand | None:
    stripped = code.strip()
    if not stripped:
        return None

    # @file and @@file are commands with no separating space.
    if stripped.startswith("@@"):
        argument = stripped[2:].strip()
        return PlusCommand(name="@@", argument=argument, raw=stripped, line=line)
    if stripped.startswith("@"):
        argument = stripped[1:].strip()
        return PlusCommand(name="@", argument=argument, raw=stripped, line=line)

    # "$" marks oracli's own commands (for example $SET AUTOCORRECT OFF).
    if stripped.startswith("$"):
        parts = stripped[1:].split(None, 1)
        word = parts[0].upper() if parts else ""
        argument = parts[1].strip() if len(parts) > 1 else ""
        return PlusCommand(name=f"${word}", argument=argument, raw=stripped, line=line)

    parts = stripped.split(None, 1)
    word = parts[0].upper()
    canonical = _COMMAND_ALIASES.get(word)
    if canonical is None:
        return None
    argument = parts[1].strip() if len(parts) > 1 else ""

    if canonical == "SET":
        second = argument.split(None, 1)[0].upper() if argument else ""
        if second in _SQL_SET_CONTEXTS:
            return None

    return PlusCommand(name=canonical, argument=argument, raw=stripped, line=line)


def _consume_leading_comments(
    line: str, in_block: bool
) -> tuple[str, bool, bool]:
    """Strip leading whitespace/comments from a line when no SQL buffer is open.

    Returns ``(remaining_code, still_in_block_comment, started_in_block)``.
    ``started_in_block`` tells the caller that the line began inside a block
    comment carried over from a previous line, so only the code after the
    closing ``*/`` should be used (the original line is not valid SQL alone).
    """
    started_in_block = in_block
    i = 0
    n = len(line)
    while i < n:
        if in_block:
            end = line.find("*/", i)
            if end == -1:
                return "", True, started_in_block
            i = end + 2
            in_block = False
            continue
        while i < n and line[i].isspace():
            i += 1
        if i >= n:
            return "", False, started_in_block
        if line.startswith("--", i):
            return "", False, started_in_block
        if line.startswith("/*", i):
            in_block = True
            i += 2
            continue
        return line[i:], False, started_in_block
    return "", in_block, started_in_block


def _scan_last_significant(text: str) -> tuple[int | None, str | None]:
    """Return ``(index, char)`` of the last non-comment/non-whitespace token.

    The index points at the first character of the last significant token for
    tokens such as q-quoted strings, and at the character itself otherwise.
    A terminating semicolon is only recognized when it is that last token.
    """
    i = 0
    n = len(text)
    last: tuple[int | None, str | None] = (None, None)
    while i < n:
        ch = text[i]
        if ch.isspace():
            i += 1
            continue
        if text.startswith("--", i):
            newline = text.find("\n", i + 2)
            if newline == -1:
                break
            i = newline + 1
            continue
        if text.startswith("/*", i):
            end = text.find("*/", i + 2)
            if end == -1:
                break
            i = end + 2
            continue

        q_match = _Q_QUOTE_PREFIX_RE.match(text, i)
        if q_match:
            start = i
            delimiter_index = q_match.end()
            if delimiter_index >= n:
                last = (start, "q")
                break
            opener = text[delimiter_index]
            closer = _CLOSING_Q_DELIMITER.get(opener, opener)
            close_sequence = closer + "'"
            end = text.find(close_sequence, delimiter_index + 1)
            last = (start, "q")
            if end == -1:
                break
            i = end + 2
            continue

        if ch == "'":
            start = i
            last = (start, "'")
            i += 1
            while i < n:
                if text[i] == "'":
                    if i + 1 < n and text[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue

        if ch == '"':
            last = (i, '"')
            i += 1
            while i < n:
                if text[i] == '"':
                    if i + 1 < n and text[i + 1] == '"':
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue

        last = (i, ch)
        i += 1

    return last


def _has_terminating_semicolon(text: str) -> bool:
    _, ch = _scan_last_significant(text)
    return ch == ";"


def _strip_sql_terminator(text: str) -> str:
    index, ch = _scan_last_significant(text)
    if ch == ";" and index is not None:
        return text[:index].strip()
    return text.strip()


def iter_script_text(text: str) -> Iterable[ScriptItem]:
    """Convenience iterable alias."""
    yield from iter_script(text)
