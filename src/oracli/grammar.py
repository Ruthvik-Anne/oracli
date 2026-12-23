"""What Oracle SQL allows next, and which data type it wants.

This is a small grammar over the statement typed so far: not a full parser, but
enough to know that ``ORDER`` is followed by ``BY``, a ``SELECT`` list item by a
comma or ``FROM``, and ``sal >`` by something numeric. The answers are *evidence*
for the ranker (which learns how much to trust them), never a hard filter, so an
incomplete rule can lower a suggestion but cannot hide it.

``expect`` returns ``None`` where the grammar has no opinion.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Mapping

__all__ = ["Expectation", "expect", "type_family", "return_family"]

_TOKEN_RE = re.compile(
    r"--[^\n]*|/\*.*?\*/|'(?:[^']|'')*'|\"[^\"]*\"|\d+(?:\.\d+)?|[A-Za-z_][A-Za-z0-9_$#]*"
    r"|<>|!=|<=|>=|\|\||[=<>+\-*/(),;.]",
    re.DOTALL,
)
_COMPARE = frozenset({"=", "<>", "!=", "<", ">", "<=", ">="})
_ARITHMETIC = frozenset({"+", "-", "/", "*"})
_STARTERS = (
    "SELECT INSERT UPDATE DELETE MERGE CREATE ALTER DROP TRUNCATE WITH BEGIN DECLARE "
    "COMMIT ROLLBACK SAVEPOINT GRANT REVOKE"
)
_AFTER_TABLE = "WHERE JOIN INNER LEFT RIGHT FULL CROSS NATURAL GROUP ORDER UNION MINUS INTERSECT FETCH OFFSET CONNECT START HAVING"
_AFTER_PREDICATE = "AND OR GROUP ORDER UNION MINUS INTERSECT FETCH OFFSET JOIN INNER LEFT RIGHT FULL WHERE HAVING CONNECT"

# Words that are only ever followed by particular keywords.
_FOLLOWS = {
    "ORDER": "BY", "GROUP": "BY", "PARTITION": "BY", "CONNECT": "BY", "INSERT": "INTO",
    "DELETE": "FROM", "MERGE": "INTO", "INNER": "JOIN", "CROSS": "JOIN", "NATURAL": "JOIN",
    "LEFT": "JOIN OUTER", "RIGHT": "JOIN OUTER", "FULL": "JOIN OUTER", "OUTER": "JOIN",
    "UNION": "ALL SELECT", "MINUS": "SELECT", "INTERSECT": "SELECT", "IS": "NULL NOT",
    "CREATE": "TABLE VIEW INDEX SEQUENCE OR UNIQUE SYNONYM PROCEDURE FUNCTION TRIGGER PACKAGE TYPE USER",
    "ALTER": "TABLE SESSION INDEX SEQUENCE VIEW USER",
    "DROP": "TABLE VIEW INDEX SEQUENCE SYNONYM PROCEDURE FUNCTION TRIGGER PACKAGE TYPE USER COLUMN CONSTRAINT",
    "TRUNCATE": "TABLE", "PRIMARY": "KEY", "FOREIGN": "KEY", "NULLS": "FIRST LAST",
    "ROWS": "ONLY FETCH BETWEEN",
}

_NUMBER_FUNCTIONS = frozenset(
    "ABS AVG CEIL FLOOR MOD POWER ROUND SIGN SQRT SUM TRUNC LENGTH INSTR COUNT "
    "MONTHS_BETWEEN TO_NUMBER ROW_NUMBER RANK DENSE_RANK ROWNUM LEVEL".split()
)
_CHAR_FUNCTIONS = frozenset(
    "CONCAT INITCAP LOWER LPAD LTRIM REPLACE RPAD RTRIM SUBSTR TRANSLATE TRIM UPPER "
    "TO_CHAR LISTAGG USER".split()
)
_DATE_FUNCTIONS = frozenset(
    "ADD_MONTHS LAST_DAY NEXT_DAY SYSDATE SYSTIMESTAMP TO_DATE TO_TIMESTAMP "
    "CURRENT_DATE CURRENT_TIMESTAMP".split()
)
# What a function's first argument should be, where it has one clear type.
_ARGUMENT = {
    **dict.fromkeys("ABS AVG CEIL FLOOR MOD POWER SIGN SQRT SUM".split(), "number"),
    **dict.fromkeys("INITCAP LOWER LPAD LTRIM RPAD RTRIM SUBSTR UPPER INSTR TRIM".split(), "char"),
    **dict.fromkeys("ADD_MONTHS LAST_DAY NEXT_DAY MONTHS_BETWEEN".split(), "date"),
}


def type_family(data_type: str) -> str | None:
    """``number``, ``char`` or ``date`` for an Oracle data type name."""
    name = data_type.upper()
    if name.startswith(("NUMBER", "FLOAT", "INTEGER", "INT", "BINARY_", "DECIMAL", "NUMERIC", "SMALLINT")):
        return "number"
    if name.startswith(("VARCHAR", "NVARCHAR", "CHAR", "NCHAR", "CLOB", "NCLOB", "LONG")):
        return "char"
    if name.startswith(("DATE", "TIMESTAMP")):
        return "date"
    return None


def return_family(word: str) -> str | None:
    """The type family a built-in function or pseudo column returns."""
    upper = word.upper()
    if upper in _NUMBER_FUNCTIONS:
        return "number"
    if upper in _CHAR_FUNCTIONS:
        return "char"
    if upper in _DATE_FUNCTIONS:
        return "date"
    return None


@dataclass(frozen=True)
class Expectation:
    keywords: frozenset[str] = frozenset()
    values: bool = False  # a column, function, alias or literal can go here
    tables: bool = False
    types: bool = False  # a data type name
    family: str | None = None  # number, char or date wanted by the context

    def allows(self, word: str, kind: str) -> bool:
        upper = word.upper()
        if kind == "keyword":
            return upper in self.keywords
        if kind == "function":
            return self.values
        if kind == "pseudo":
            return self.values or upper in self.keywords
        if kind == "type":
            return self.types
        if kind in ("table", "view", "synonym", "cte"):
            return self.tables
        if kind in ("column", "alias"):
            return self.values
        return False


def _make(keywords: str = "", **flags) -> Expectation:
    return Expectation(frozenset(keywords.split()), **flags)


def _tokens(text: str) -> list[str]:
    return [t.upper() if t[0].isalpha() or t[0] == "_" else t
            for t in _TOKEN_RE.findall(text) if not t.startswith(("--", "/*"))]


def _operand_family(token: str, column_types: Mapping[str, str]) -> str | None:
    if token.startswith("'"):
        return "char"
    if token[0].isdigit():
        return "number"
    if token in column_types:
        return type_family(column_types[token])
    return return_family(token)


def expect(statement_before: str, column_types: Mapping[str, str] | None = None) -> Expectation | None:
    """What may follow ``statement_before`` (the text before the word being typed)."""
    types = column_types or {}
    tokens = _tokens(statement_before)
    if ";" in tokens:
        tokens = tokens[len(tokens) - tokens[::-1].index(";"):]
    if not tokens:
        return _make(_STARTERS)
    last = tokens[-1]

    # The innermost unclosed bracket, and the word that opened it.
    opened: list[int] = []
    for index, token in enumerate(tokens):
        if token == "(":
            opened.append(index)
        elif token == ")" and opened:
            opened.pop()
    caller = tokens[opened[-1] - 1] if opened and opened[-1] else ""

    # The clause: the latest clause word at the current bracket depth.
    clause, depth = "", 0
    for index in range(len(tokens) - 1, -1, -1):
        token = tokens[index]
        if token == ")":
            depth += 1
        elif token == "(":
            depth = max(0, depth - 1)
        elif depth == 0 and token in ("SELECT", "FROM", "WHERE", "HAVING", "ON", "SET", "BY",
                                      "JOIN", "INTO", "UPDATE", "TABLE", "VALUES"):
            clause = token
            break

    if tokens[0] in ("CREATE", "ALTER") and "TABLE" in tokens[:4] and "SELECT" not in tokens:
        definition = _table_definition(tokens)
        if definition is not None:
            return definition
    if last in _FOLLOWS and not (last in ("LEFT", "RIGHT") and len(tokens) > 1 and tokens[-2] in ("SELECT", ",")):
        return _make(_FOLLOWS[last])

    wanted = _wanted_family(tokens, caller, types)
    if last == "(":
        if caller in ("IN", "EXISTS", "ANY", "ALL", "FROM"):
            return _make("SELECT", values=caller != "FROM", family=wanted)
        if clause == "INTO" or clause == "VALUES":
            return _make("", values=True)
        return _make("DISTINCT CASE SELECT", values=True, family=wanted)
    if last == "SELECT":
        return _make("DISTINCT ALL CASE", values=True)
    if last in ("DISTINCT", "BY") or (last == "," and clause in ("SELECT", "BY", "VALUES", "INTO", "SET")):
        return _make("CASE", values=True, family=wanted)
    if last in ("FROM", "JOIN", "INTO", "UPDATE", "TABLE") or (last == "," and clause == "FROM"):
        return _make("", tables=True)
    if last in ("WHERE", "AND", "OR", "ON", "HAVING", "WHEN", "THEN", "ELSE", "SET", "PRIOR"):
        return _make("NOT EXISTS CASE PRIOR", values=True, family=wanted)
    if last == "NOT":
        return _make("NULL IN LIKE BETWEEN EXISTS", values=True)
    if last in _COMPARE or last in _ARITHMETIC and clause != "SELECT" or last in ("LIKE", "BETWEEN", "||"):
        return _make("CASE ANY ALL PRIOR NULL", values=True, family=wanted)
    if last == "IN":
        return _make("")
    return _after_operand(tokens, clause, caller, last)


def _after_operand(tokens: list[str], clause: str, caller: str, last: str) -> Expectation | None:
    """A complete name, literal or ``)`` was just typed: what continues it?"""
    previous = tokens[-2] if len(tokens) > 1 else ""
    if caller and clause != "VALUES":
        return _make("FROM AS OVER WHERE AND OR")
    if clause == "SELECT":
        return _make("FROM AS OVER END WHEN THEN ELSE")
    if clause in ("FROM", "JOIN"):
        if clause == "JOIN":
            return _make("ON USING " + _AFTER_TABLE)
        return _make(_AFTER_TABLE)
    if clause in ("WHERE", "ON", "HAVING"):
        since = tokens[_last_index(tokens, {"WHERE", "ON", "HAVING", "AND", "OR"}) + 1:]
        compared = any(t in _COMPARE or t in ("LIKE", "IN", "BETWEEN", "IS", "EXISTS") for t in since)
        if "BETWEEN" in since and "AND" not in since:
            return _make("AND")
        if compared:
            return _make(_AFTER_PREDICATE)
        return _make("IS IN LIKE BETWEEN NOT AND OR")
    if clause == "BY":
        return _make("ASC DESC NULLS HAVING ORDER FETCH OFFSET UNION MINUS INTERSECT")
    if clause == "SET":
        return _make("WHERE") if "=" in tokens[_last_index(tokens, {"SET", ","}) + 1:] else _make("")
    if clause == "UPDATE":
        return _make("SET")
    if clause == "INTO":
        return _make("VALUES SELECT")
    if clause == "VALUES":
        return _make("")
    if previous == "FETCH" or last == "FIRST":
        return _make("ROWS ROW FIRST NEXT")
    return None


def _wanted_family(tokens: list[str], caller: str, types: Mapping[str, str]) -> str | None:
    last = tokens[-1]
    if last == "||":
        return "char"
    if last == "LIKE":
        return "char"
    if (last in _COMPARE or last in _ARITHMETIC or last in ("BETWEEN", ",")) and len(tokens) > 1:
        if last != ",":
            return _operand_family(tokens[-2], types)
    if last == "AND" and "BETWEEN" in tokens[-4:]:
        return _operand_family(tokens[-2], types)
    if caller in _ARGUMENT and last == "(":
        return _ARGUMENT[caller]
    return None


def _table_definition(tokens: list[str]) -> Expectation | None:
    """Inside ``CREATE TABLE t (...)`` or after ``ALTER TABLE t``."""
    last = tokens[-1]
    if tokens[0] == "ALTER":
        verbs = [t for t in tokens if t in ("ADD", "MODIFY", "DROP", "RENAME")]
        if not verbs:
            if last in ("ALTER", "TABLE"):
                return None
            return _make("ADD MODIFY DROP RENAME")
        if verbs[-1] in ("DROP", "RENAME"):
            return _make("COLUMN CONSTRAINT TO", values=True)
    if "(" not in tokens and tokens[0] == "CREATE":
        return _make("AS") if last not in ("CREATE", "TABLE") else None
    if last in ("(", ",", "ADD", "MODIFY"):
        return _make("CONSTRAINT PRIMARY FOREIGN UNIQUE CHECK")
    if last[0].isalpha() and len(tokens) > 1 and tokens[-2] in ("(", ",", "ADD", "MODIFY"):
        return _make("", types=True)
    if last in _FOLLOWS:
        return _make(_FOLLOWS[last])
    return _make("NOT NULL PRIMARY UNIQUE DEFAULT REFERENCES CHECK CONSTRAINT")


def _last_index(tokens: list[str], words: set[str]) -> int:
    for index in range(len(tokens) - 1, -1, -1):
        if tokens[index] in words:
            return index
    return -1
