"""SQL-aware completion for the inline editor.

The result is fed to prompt_toolkit's completion menu, which renders a real
dropdown list. Suggestions include keywords, data types, built-in functions,
tables/views, aliases and columns from the live schema snapshot.

Candidates are *generated* here and *ranked* by the learned ranker: each gets the
shared context features (``oracli.scoring``) plus how well it matches what was
typed, and the ``complete`` head turns those into a score. Accepting a completion
teaches the ranker.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable, Iterable

from prompt_toolkit.completion import CompleteEvent, Completer, Completion
from prompt_toolkit.document import Document

from oracli.model import MiniSqlModel
from oracli.schema import SchemaSnapshot, TableInfo, normalize_object_name
from oracli.scoring import ContextFeatures
from oracli.sql_lex import (
    WORD_RE,
    current_statement_text,
    state_at,
    strip_non_code,
    word_before_cursor,
)
from oracli.sql_vocab import FUNCTIONS, KEYWORDS, PSEUDO_COLUMNS, TYPES
from oracli.sqlpos import QueryPosition, expected_kind, query_position

__all__ = [
    "SqlCompleter",
    "CompletionCandidate",
    "extract_table_refs",
    "expected_kind",
    "query_position",
    "QueryPosition",
    "TableRef",
]

_CLAUSE_STOP = {
    "WHERE", "GROUP", "ORDER", "HAVING", "CONNECT", "START", "UNION",
    "INTERSECT", "MINUS", "ON", "USING", "SET", "VALUES", "RETURNING",
    "JOIN", "INNER", "LEFT", "RIGHT", "FULL", "CROSS", "NATURAL", "AS",
    "FETCH", "OFFSET", "FOR", "WHEN", "THEN", "ELSE", "END", "AND", "OR",
}
_WITH_CTE_RE = re.compile(
    r"(?:\bWITH|,)\s*([A-Za-z_][A-Za-z0-9_$#]*)\s+AS\s*\(",
    re.IGNORECASE,
)
_SHOWN_WITHOUT_PREFIX = 20
_SHOWN_WITH_PREFIX = 40
_SHOWN_WHEN_REQUESTED = 60


@dataclass(frozen=True)
class TableRef:
    name: str
    alias: str | None = None

    @property
    def key(self) -> str:
        return normalize_object_name(self.name)


@dataclass(frozen=True)
class CompletionCandidate:
    text: str
    kind: str
    score: float
    detail: str = ""


class SqlCompleter(Completer):
    """Schema-aware completer with learned, context-aware ranking."""

    def __init__(
        self,
        schema_provider: Callable[[], SchemaSnapshot],
        model: MiniSqlModel | None = None,
        *,
        column_loader: Callable[[str], None] | None = None,
    ) -> None:
        self._schema_provider = schema_provider
        self._column_loader = column_loader
        self.model = model or MiniSqlModel()
        self._last_clause = "other"
        self._last_rows: list[tuple[str, dict[str, float]]] = []
        # What was offered when the current word was first typed (widest choice).
        self._first_rows: list[tuple[str, dict[str, float]]] = []
        self._first_clause = "other"
        self._word_key: str | None = None

    # -- prompt_toolkit API ------------------------------------------------
    def get_completions(
        self, document: Document, complete_event: CompleteEvent
    ) -> Iterable[Completion]:
        text = document.text_before_cursor
        if state_at(text, len(text)) != "code":
            return
        prefix, start = word_before_cursor(text)
        before_prefix = text[:start]
        qualifier = None
        if before_prefix.endswith("."):
            qualifier, _ = word_before_cursor(before_prefix[:-1])
            if not qualifier:
                qualifier = None

        statement = current_statement_text(text)
        statement_before = current_statement_text(before_prefix)
        # Use the whole current statement (including text after the cursor)
        # for table/alias discovery, so "SELECT e. FROM employees e" can
        # suggest columns even though FROM is later in the buffer.
        full_statement = current_statement_text(document.text)
        refs = extract_table_refs(full_statement or statement)
        foreign = self._schema_provider().foreign or {}
        owner = qualifier.upper() if qualifier and qualifier.upper() in foreign else None
        if self._column_loader is not None:
            for ref in refs:
                if ref.name.upper() not in foreign:
                    self._column_loader(ref.name)
            if qualifier and owner is None:
                self._column_loader(qualifier)
        schema = self._schema_provider()
        aliases: dict[str, TableInfo] = {}
        for ref in refs:
            table = schema.resolve(ref.name)
            if table is None:
                continue
            aliases[table.name.upper()] = table
            if ref.alias:
                aliases[ref.alias.upper()] = table

        position = query_position(statement_before)
        context = position.kind
        requested = bool(complete_event.completion_requested)
        if not prefix and not qualifier and not requested and context == "keyword":
            return

        found: dict[str, tuple[str, str, str]] = {}

        def add(word: str, kind: str, detail: str = "") -> None:
            if word:
                found.setdefault(word.upper(), (word, kind, detail))

        scope = _scope_columns(schema, refs)
        if owner is not None:
            for name in foreign[owner]:
                add(name, "table", f"table ? {owner}")
        elif qualifier:
            table = aliases.get(qualifier.upper()) or schema.resolve(qualifier)
            if table is None:
                return
            scope = {column.name.upper() for column in table.columns}
            for column in table.columns:
                add(column.name, "column", _column_tag(column, table.name))
        else:
            for name in schema.table_names():
                table = schema.tables[name]
                add(table.name, table.kind, f"{table.kind} · {schema.owner}")
            for ref in refs:
                table = schema.resolve(ref.name)
                if ref.alias:
                    add(ref.alias, "alias")
                if table is None:
                    continue
                for column in table.columns:
                    add(column.name, "column", _column_tag(column, table.name))
            # If the clause expects a column but no table has been referenced
            # yet, fall back to the whole current schema (bounded).
            if context == "expression" and not refs:
                for column in schema.search_columns(prefix, limit=80):
                    add(column.name, "column", "column · schema")
            if context == "table" and prefix:
                for other in foreign:
                    add(other, "schema", "schema (then type a dot)")
            for cte in _cte_names(full_statement or statement):
                add(cte, "cte", "CTE")
            for word in KEYWORDS:
                add(word, "keyword")
            for word in TYPES:
                add(word, "type")
            for word in FUNCTIONS:
                add(word, "function")
            for word in PSEUDO_COLUMNS:
                add(word, "pseudo")

        upper_prefix = prefix.upper()
        if (
            not upper_prefix
            and not qualifier
            and not requested
            and context not in ("table", "expression", "type")
        ):
            return

        features = ContextFeatures(
            self.model, statement_before, scope=scope, position=position,
            column_types=_column_types(schema, refs, qualifier),
        )
        head = self.model.ranker.head("complete")
        scored: list[tuple[float, str, str, str, dict[str, float]]] = []
        for key, (word, kind, detail) in found.items():
            if upper_prefix and not key.startswith(upper_prefix):
                continue
            row = features.candidate(word, kind)
            row.update(features.match(upper_prefix, key))
            scored.append((head.score(row), word, kind, detail, row))
        scored.sort(key=lambda item: (-item[0], len(item[1]), item[1]))

        if requested:
            limit = _SHOWN_WHEN_REQUESTED
        else:
            limit = _SHOWN_WITH_PREFIX if upper_prefix else _SHOWN_WITHOUT_PREFIX
        shown = scored[:limit]
        self._last_clause = features.clause
        self._last_rows = [(word.upper(), row) for _, word, _, _, row in shown]
        if before_prefix != self._word_key or len(self._last_rows) > len(self._first_rows):
            self._word_key = before_prefix
            self._first_rows = self._last_rows
            self._first_clause = features.clause
        for _, word, kind, detail, _ in shown:
            yield Completion(
                word,
                start_position=-len(prefix),
                display=word,
                display_meta=detail or kind,
                style=_STYLE_FOR_KIND.get(kind, ""),
            )

    def choice(self, text: str) -> tuple[list[dict[str, float]], int, str] | None:
        """``(feature rows, index of text, clause)`` for what was offered, if ``text`` was."""
        key = text.upper()
        for offered, clause in (
            (self._first_rows, self._first_clause),
            (self._last_rows, self._last_clause),
        ):
            keys = [row_key for row_key, _ in offered]
            if key in keys and len(keys) > 1:
                return [row for _, row in offered], keys.index(key), clause
        return None

    def top_choice(self) -> tuple[list[dict[str, float]], str, str] | None:
        """``(feature rows, top word, clause)`` of the list currently shown."""
        if len(self._last_rows) < 2:
            return None
        return [row for _, row in self._last_rows], self._last_rows[0][0], self._last_clause


def _column_types(
    schema: SchemaSnapshot, refs: list[TableRef], qualifier: str | None
) -> dict[str, str]:
    """``COLUMN -> data type`` for the tables this statement can see."""
    types: dict[str, str] = {}
    names = [ref.name for ref in refs] + ([qualifier] if qualifier else [])
    for name in names:
        table = schema.resolve(name)
        if table is not None:
            for column in table.columns:
                if column.data_type:
                    types[column.name.upper()] = column.data_type
    return types


def _column_tag(column: object, table: str) -> str:
    """The dropdown's tag for a column: its type, then its table."""
    data_type = getattr(column, "data_type", "")
    return f"{data_type or 'column'} · {table}"


def _scope_columns(schema: SchemaSnapshot, refs: list[TableRef]) -> set[str]:
    """Upper-case column names of the tables this statement references."""
    names: set[str] = set()
    for ref in refs:
        table = schema.resolve(ref.name)
        if table is not None:
            names.update(column.name.upper() for column in table.columns)
    return names


_STYLE_FOR_KIND = {
    "keyword": "class:completion-keyword",
    "type": "class:completion-type",
    "function": "class:completion-function",
    "table": "class:completion-table",
    "view": "class:completion-table",
    "synonym": "class:completion-table",
    "column": "class:completion-column",
    "alias": "class:completion-alias",
    "pseudo": "class:completion-column",
    "cte": "class:completion-table",
}


def extract_table_refs(sql: str) -> list[TableRef]:
    """Extract table references and aliases from FROM/JOIN/UPDATE/INTO clauses."""
    code = strip_non_code(sql)
    refs: list[TableRef] = []
    seen: set[tuple[str, str | None]] = set()

    for match in re.finditer(
        r"\b(FROM|JOIN|UPDATE|INTO|USING|REFERENCES|TABLE)\b", code, re.IGNORECASE
    ):
        index = match.end()
        while True:
            index = _skip_space(code, index)
            if index >= len(code) or code[index] == "(":
                break
            name_match = WORD_RE.match(code, index)
            if not name_match:
                break
            name = name_match.group(0)
            index = name_match.end()
            # schema.table
            dot = _skip_space(code, index)
            if dot < len(code) and code[dot] == ".":
                next_match = WORD_RE.match(code, _skip_space(code, dot + 1))
                if next_match:
                    name = next_match.group(0)
                    index = next_match.end()
            alias = None
            after = _skip_space(code, index)
            alias_match = WORD_RE.match(code, after)
            if alias_match:
                candidate = alias_match.group(0)
                upper = candidate.upper()
                if upper == "AS":
                    alias_match = WORD_RE.match(code, _skip_space(code, alias_match.end()))
                    if alias_match:
                        candidate = alias_match.group(0)
                        upper = candidate.upper()
                        if upper not in _CLAUSE_STOP:
                            alias = candidate
                            index = alias_match.end()
                elif upper not in _CLAUSE_STOP:
                    alias = candidate
                    index = alias_match.end()
            key = (name.upper(), alias.upper() if alias else None)
            if key not in seen:
                seen.add(key)
                refs.append(TableRef(name=name, alias=alias))
            # Continue only for comma-separated FROM lists.
            comma = _skip_space(code, index)
            if comma < len(code) and code[comma] == ",":
                index = comma + 1
                continue
            break
    return refs


def _cte_names(sql: str) -> list[str]:
    return [match.group(1) for match in _WITH_CTE_RE.finditer(strip_non_code(sql))]


def _skip_space(text: str, index: int) -> int:
    while index < len(text) and text[index].isspace():
        index += 1
    return index
