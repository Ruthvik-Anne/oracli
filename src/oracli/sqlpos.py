"""Where the cursor sits in a SQL statement.

Both completion and correction need to know whether the next word is a statement
keyword, a column in a SELECT list, a table after FROM, a condition after WHERE,
and so on. This module answers that from the clause keywords typed so far. It
depends only on the lexer, so the learned model can use it too.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from oracli.sql_lex import WORD_RE, code_words, previous_code_word, strip_non_code

__all__ = [
    "QueryPosition",
    "TABLE_CLAUSES",
    "expected_kind",
    "query_position",
    "clause_key",
]

_TABLE_CONTEXT = {
    "FROM", "JOIN", "INTO", "UPDATE", "TABLE", "VIEW", "REFERENCES", "USING", "TRUNCATE",
}
_EXPRESSION_CONTEXT = {
    "SELECT", "WHERE", "ON", "HAVING", "SET", "AND", "OR", "BY", "GROUP", "ORDER",
    "WHEN", "THEN", "ELSE", "RETURNING", "VALUES", "DISTINCT", "ALL",
}
_TYPE_CONTEXT_RE = re.compile(
    r"\b(?:CAST|CONVERT|TO_CHAR|TO_DATE|TO_NUMBER)\s*\([^()]*\bAS\s*$",
    re.IGNORECASE,
)
_CREATE_TABLE_RE = re.compile(r"^\s*CREATE\s+(?:OR\s+REPLACE\s+)?TABLE\b", re.IGNORECASE)

# Clause keywords that change what a name at the cursor refers to.
_CLAUSE_WORDS = {
    "SELECT": "select", "UNION": "select", "INTERSECT": "select", "MINUS": "select",
    "RETURNING": "select",
    "FROM": "from", "JOIN": "join", "INTO": "into", "UPDATE": "update", "TABLE": "table",
    "ON": "on", "WHERE": "where", "AND": "where", "OR": "where",
    "HAVING": "having", "GROUP": "group", "ORDER": "order", "SET": "set",
    "VALUES": "values", "CONNECT": "connect", "START": "connect",
}
TABLE_CLAUSES = frozenset({"from", "join", "into", "update", "table"})
_EXPRESSION_CLAUSES = frozenset({
    "select", "where", "on", "having", "set", "connect", "group", "order", "insert_cols",
})


@dataclass(frozen=True)
class QueryPosition:
    """Where the cursor sits in the statement, from the clause keywords typed so far."""

    clause: str
    after_table: bool
    kind: str


def clause_key(position: QueryPosition) -> str:
    """The name under which statistics about this position are kept."""
    return "after_table" if position.after_table else position.clause


def expected_kind(sql_before_cursor: str) -> str:
    """Return ``table``, ``expression``, ``type`` or ``keyword``."""
    code = strip_non_code(sql_before_cursor).rstrip()
    if not code:
        return "keyword"
    if code.endswith("."):
        # ``alias.`` or ``schema.`` expects a column/object name.
        return "expression"
    if _TYPE_CONTEXT_RE.search(code):
        return "type"
    if _CREATE_TABLE_RE.search(code) and _inside_create_table_columns(code):
        # Inside a CREATE TABLE column list: after a column name comes a type.
        tail = code.rsplit("(", 1)[-1]
        tail = tail.split(",")[-1]
        if WORD_RE.search(tail):
            return "type"
        return "keyword"
    previous = previous_code_word(code)
    if previous is None:
        return "keyword"
    if previous in _TABLE_CONTEXT:
        return "table"
    if previous in _EXPRESSION_CONTEXT:
        return "expression"
    return "keyword"


def query_position(statement_before: str) -> QueryPosition:
    """Classify the cursor position: statement start, SELECT list, FROM/JOIN table,
    after a table reference, WHERE/ON conditions, GROUP/ORDER BY, VALUES, DDL types."""
    code = strip_non_code(statement_before).rstrip()
    words = code_words(code)
    if not words:
        return QueryPosition("start", False, "keyword")
    if expected_kind(statement_before) == "type":
        return QueryPosition("type", False, "type")
    clause = "other"
    clause_index = -1
    for index, word in enumerate(words):
        mapped = _CLAUSE_WORDS.get(word)
        if mapped is not None:
            clause, clause_index = mapped, index
    if clause == "into" and code.count("(") > code.count(")"):
        clause = "insert_cols"
    if clause == "other" and words[0] in ("CREATE", "ALTER", "DROP"):
        clause = "ddl"
    after_table = (
        clause in TABLE_CLAUSES
        and clause_index != -1
        and clause_index != len(words) - 1
        and not code.endswith(",")
    )
    if clause in TABLE_CLAUSES:
        kind = "keyword" if after_table else "table"
    elif clause in _EXPRESSION_CLAUSES:
        kind = "expression"
    else:
        kind = "keyword"
    return QueryPosition(clause, after_table, kind)


def _inside_create_table_columns(code: str) -> bool:
    open_index = code.find("(")
    if open_index == -1:
        return False
    close_index = code.rfind(")")
    return close_index == -1 or close_index < open_index
