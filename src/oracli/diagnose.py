"""Explain an Oracle error from the statement that caused it.

Oracle codes are broad: ORA-00942 covers a typo, a missing privilege and a table
in another schema. These rules look at the failing statement and the schema to
say which is likely. Each rule has a stable key; ``$report`` counts complaints
per (code, key), which pushes that explanation down and eventually hides it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable, Iterable, Mapping

from oracli.completion import extract_table_refs
from oracli.schema import SchemaSnapshot
from oracli.sql_lex import WORD_RE, code_words, strip_non_code
from oracli.sql_vocab import FUNCTIONS, KEYWORDS, PSEUDO_COLUMNS, TYPES
from oracli.typos import damerau_levenshtein

__all__ = ["Cause", "diagnose", "rank", "format_causes"]

_HIDE_AFTER = 3
_VOCAB = frozenset(w.upper() for w in (*KEYWORDS, *TYPES, *FUNCTIONS, *PSEUDO_COLUMNS))
_STARTERS = (
    "SELECT", "INSERT", "UPDATE", "DELETE", "MERGE", "CREATE", "ALTER", "DROP",
    "TRUNCATE", "BEGIN", "DECLARE", "COMMIT", "ROLLBACK", "GRANT", "REVOKE", "WITH",
)


@dataclass(frozen=True)
class Cause:
    key: str
    why: str
    fix: str
    score: float = 1.0


def _closest(word: str, names: Iterable[str]) -> str | None:
    upper = word.upper()
    limit = 1 if len(upper) <= 4 else 2
    best = min(
        ((damerau_levenshtein(upper, name.upper(), limit), name) for name in names),
        default=None,
    )
    return best[1] if best and 0 < best[0] <= limit else None


def _identifier(raw: str) -> str:
    """The name Oracle quotes in the message, e.g. ``"EMP"."ENAM": invalid identifier``."""
    quoted = re.findall(r'"([^"]+)"', raw)
    return quoted[-1] if quoted else ""


def _columns(statement: str, schema: SchemaSnapshot) -> list[str]:
    names: list[str] = []
    for ref in extract_table_refs(statement):
        table = schema.resolve(ref.name)
        if table is not None:
            names.extend(column.name for column in table.columns)
    return names


def diagnose(code: str, raw: str, statement: str, schema: SchemaSnapshot) -> list[Cause]:
    """Likely causes of ``code`` for this statement, best first."""
    rule = _RULES.get(code)
    if rule is None or not statement:
        return []
    return list(rule(raw, statement, strip_non_code(statement), schema))


def _missing_table(raw: str, statement: str, code: str, schema: SchemaSnapshot):
    for ref in extract_table_refs(statement):
        if schema.resolve(ref.name) is not None or ref.name.upper() == "DUAL":
            continue
        near = _closest(ref.name, schema.tables)
        if near:
            yield Cause("table-typo", f"There is no table or view called {ref.name.upper()}.",
                        f"Did you mean {near}?", 3.0)
        elif schema.loaded:
            yield Cause("table-absent", f"{ref.name.upper()} is not in your own schema.",
                        "If it belongs to someone else, write OWNER.TABLE; check ALL_TABLES. "
                        "Otherwise create it first.", 2.0)
    yield Cause("no-privilege", "Oracle gives this same error when you are not allowed to see a table.",
                "Ask the owner for SELECT on it.", 0.5)


def _bad_identifier(raw: str, statement: str, code: str, schema: SchemaSnapshot):
    name = _identifier(raw)
    upper = code.upper()
    if not name:
        return
    if re.search(rf"(=|<>|!=|\bLIKE)\s*{re.escape(name)}\b", upper, re.IGNORECASE):
        yield Cause("unquoted-text", f"{name} is being read as a column name.",
                    f"If it is a piece of text, put it in single quotes: '{name}'.", 3.0)
    near = _closest(name, _columns(statement, schema))
    if near:
        yield Cause("column-typo", f"None of the tables in this statement has a column {name}.",
                    f"Did you mean {near}?", 3.5)
    if re.search(rf"\bAS\s+{re.escape(name)}\b", upper, re.IGNORECASE) and re.search(r"\bWHERE\b", upper, re.IGNORECASE):
        yield Cause("alias-in-where", f"{name} is a column alias, and WHERE runs before aliases exist.",
                    "Repeat the expression in WHERE instead of the alias.", 3.0)
    if '"' in statement:
        yield Cause("quoted-case", "Double-quoted names are case-sensitive in Oracle.",
                    "Remove the double quotes unless the column was created with them.", 1.5)


def _syntax(raw: str, statement: str, code: str, schema: SchemaSnapshot):
    upper = code.upper()
    words = code_words(statement)
    if re.search(r"\bLIMIT\s+\d", upper):
        yield Cause("limit", "Oracle has no LIMIT clause.",
                    "Use FETCH FIRST 10 ROWS ONLY at the end.", 4.0)
    if re.search(r",\s*(FROM|WHERE|GROUP|ORDER|\))", upper):
        yield Cause("trailing-comma", "There is a comma with nothing after it.",
                    "Remove the last comma in that list.", 4.0)
    order, where = upper.find("ORDER BY"), upper.find("WHERE")
    if order != -1 and where > order:
        yield Cause("clause-order", "ORDER BY comes before WHERE.",
                    "The order is SELECT, FROM, WHERE, GROUP BY, HAVING, ORDER BY.", 4.0)
    if upper.count("(") != upper.count(")"):
        yield Cause("parens", f"There are {upper.count('(')} '(' and {upper.count(')')} ')'.",
                    "Add the missing bracket.", 3.5)
    for word in words:
        if word in _VOCAB or schema.is_known_word(word) or len(word) < 3:
            continue
        near = _closest(word, ("SELECT", "FROM", "WHERE", "GROUP", "ORDER", "HAVING", "JOIN"))
        if near:
            yield Cause("keyword-typo", f"{word} looks like a misspelled keyword.",
                        f"Did you mean {near}?", 3.0)
            break
    if words[:1] == ["SELECT"] and "FROM" not in words:
        yield Cause("no-from", "A SELECT needs a FROM clause.",
                    "Add FROM table_name (use FROM dual for a calculation).", 2.5)


def _not_a_statement(raw: str, statement: str, code: str, schema: SchemaSnapshot):
    words = code_words(statement)
    if words and words[0] not in _STARTERS:
        near = _closest(words[0], _STARTERS)
        yield Cause("first-word", f"{words[0]} does not start an SQL statement.",
                    f"Did you mean {near}?" if near else "Start with SELECT, INSERT, UPDATE, DELETE or CREATE.", 3.0)


def _group_by(raw: str, statement: str, code: str, schema: SchemaSnapshot):
    match = re.search(r"\bSELECT\b(.*?)\bFROM\b", code, re.IGNORECASE | re.DOTALL)
    if not match:
        return
    plain = [
        part.strip() for part in match.group(1).split(",")
        if "(" not in part and WORD_RE.search(part)
    ]
    if plain:
        listed = ", ".join(plain)
        yield Cause("group-by", "A column next to COUNT, SUM, AVG, MIN or MAX must be grouped.",
                    f"Add GROUP BY {listed}.", 3.0)


def _bad_number(raw: str, statement: str, code: str, schema: SchemaSnapshot):
    if "'" in statement:
        yield Cause("text-as-number", "Text is being compared with, or put into, a number column.",
                    "Remove the quotes around numbers, and check which column each value goes to.", 2.0)
    yield Cause("data-not-numeric", "A text column holds a value that is not a number.",
                "Compare it with text ('10') instead of a number.", 1.0)


def _fixed(key: str, why: str, fix: str) -> Callable[..., list[Cause]]:
    return lambda raw, statement, code, schema: [Cause(key, why, fix)]


_RULES: dict[str, Callable[..., Iterable[Cause]]] = {
    "ORA-00942": _missing_table,
    "ORA-00904": _bad_identifier,
    "ORA-00923": _syntax,
    "ORA-00933": _syntax,
    "ORA-00936": _syntax,
    "ORA-00907": _syntax,
    "ORA-03048": _syntax,
    "ORA-00900": _not_a_statement,
    "SP2-0734": _not_a_statement,
    "ORA-00937": _group_by,
    "ORA-00979": _group_by,
    "ORA-01722": _bad_number,
    "ORA-00001": _fixed("duplicate", "A row with this key value already exists.",
                        "Use a different value, or UPDATE the existing row."),
    "ORA-01400": _fixed("null", "A column that must have a value got none.",
                        "Include that column in your INSERT; DESC the table to see NOT NULL columns."),
    "ORA-01756": _fixed("quote", "A text value is missing its closing quote.",
                        "Close it with '. To write a quote inside text, type it twice ('')."),
}


def rank(code: str, causes: Iterable[Cause], reports: Mapping[tuple[str, str], int]) -> list[Cause]:
    """Order causes, pushing reported ones down and hiding often-reported ones."""
    kept = [c for c in causes if reports.get((code, c.key), 0) < _HIDE_AFTER]
    ordered = sorted(kept, key=lambda c: -c.score / (1 + 2 * reports.get((code, c.key), 0)))
    # A far weaker second guess next to a clear first one is only noise.
    return [c for c in ordered if c.score * 2 >= ordered[0].score]


def format_causes(causes: Iterable[Cause], *, limit: int = 2) -> list[str]:
    lines: list[str] = []
    for cause in list(causes)[:limit]:
        lines.append(f"  Likely: {cause.why}")
        lines.append(f"  Try:    {cause.fix}")
    return lines
