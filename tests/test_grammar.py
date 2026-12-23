from __future__ import annotations

import pytest
from prompt_toolkit.completion import CompleteEvent
from prompt_toolkit.document import Document

from oracli.completion import SqlCompleter
from oracli.grammar import expect, type_family
from oracli.schema import ColumnInfo, SchemaSnapshot, TableInfo

TYPES = {"SAL": "NUMBER(8,2)", "ENAME": "VARCHAR2(10)", "HIREDATE": "DATE"}


@pytest.mark.parametrize(
    ("before", "keyword"),
    [
        ("", "SELECT"),
        ("select * from emp order ", "BY"),
        ("select * from emp left ", "JOIN"),
        ("insert ", "INTO"),
        ("delete ", "FROM"),
        ("select ename ", "FROM"),
        ("select * from emp ", "WHERE"),
        ("select * from emp join dept ", "ON"),
        ("select * from emp where ename ", "LIKE"),
        ("select * from emp where comm is ", "NULL"),
        ("select * from emp where sal > 10 ", "AND"),
        ("select * from emp where sal between 1 ", "AND"),
        ("update emp ", "SET"),
        ("create table t (id number ", "PRIMARY"),
        ("alter table t ", "ADD"),
    ],
)
def test_grammar_knows_which_keyword_can_follow(before: str, keyword: str) -> None:
    expected = expect(before, TYPES)
    assert expected is not None and expected.allows(keyword, "keyword"), before


def test_grammar_knows_where_tables_values_and_types_go() -> None:
    assert expect("select * from ").tables and not expect("select * from ").values
    assert expect("select * from emp where ").values
    assert expect("create table t (id ").types
    assert not expect("select * from emp order ").allows("WHERE", "keyword")


@pytest.mark.parametrize(
    ("before", "family"),
    [
        ("select * from emp where sal > ", "number"),
        ("select * from emp where ename = ", "char"),
        ("select * from emp where hiredate < ", "date"),
        ("select * from emp where ename like ", "char"),
        ("select sum(", "number"),
        ("select upper(", "char"),
    ],
)
def test_grammar_knows_which_type_is_wanted(before: str, family: str) -> None:
    assert expect(before, TYPES).family == family


def test_type_family_reads_oracle_type_names() -> None:
    assert type_family("TIMESTAMP(6)") == "date"
    assert type_family("NVARCHAR2(5)") == "char"
    assert type_family("BLOB") is None


def _complete(text: str) -> list:
    snapshot = SchemaSnapshot(owner="HR", loaded=True)
    snapshot.add_table(
        TableInfo(
            name="EMP",
            columns=tuple(ColumnInfo(name, data_type) for name, data_type in TYPES.items()),
        )
    )
    completer = SqlCompleter(lambda: snapshot)
    return list(
        completer.get_completions(
            Document(text, len(text)), CompleteEvent(completion_requested=True)
        )
    )


def test_dropdown_shows_the_data_type_and_prefers_the_matching_one() -> None:
    text = "select * from emp where sal > emp."
    tags = {c.text: c.display_meta_text for c in _complete(text)}
    assert tags["SAL"] == "NUMBER(8,2) · EMP"

    snapshot_names = [c.text for c in _complete("select * from emp where sal > ")]
    assert snapshot_names.index("SAL") < snapshot_names.index("ENAME")


def test_dropdown_puts_the_grammatical_keyword_first() -> None:
    assert _complete("select * from emp order ")[0].text == "BY"
    assert _complete("select * from emp left ")[0].text in ("JOIN", "OUTER")
