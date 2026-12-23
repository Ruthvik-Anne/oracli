from __future__ import annotations

import pytest
from prompt_toolkit.completion import CompleteEvent
from prompt_toolkit.document import Document

from oracli.completion import SqlCompleter, query_position
from oracli.model import MiniSqlModel
from oracli.schema import SchemaSnapshot, TableInfo


@pytest.mark.parametrize(
    ("before", "clause", "after_table", "kind"),
    [
        ("", "start", False, "keyword"),
        ("select ", "select", False, "expression"),
        ("select a, ", "select", False, "expression"),
        ("select a from ", "from", False, "table"),
        ("select a from emp ", "from", True, "keyword"),
        ("select a from emp e join ", "join", False, "table"),
        ("select a from emp e join dept d on ", "on", False, "expression"),
        ("select a from emp where ", "where", False, "expression"),
        ("select a from emp group by ", "group", False, "expression"),
        ("select a from emp order by ", "order", False, "expression"),
        ("update emp set ", "set", False, "expression"),
        ("insert into emp (", "insert_cols", False, "expression"),
        ("select a from emp, ", "from", False, "table"),
    ],
)
def test_query_position_follows_the_clause(
    before: str, clause: str, after_table: bool, kind: str
) -> None:
    position = query_position(before)

    assert position.clause == clause
    assert position.after_table is after_table
    assert position.kind == kind


def test_kneser_ney_prefers_the_continuation_seen_in_the_same_context() -> None:
    model = MiniSqlModel(corpus=[])
    for _ in range(3):
        model.observe("SELECT ENAME FROM EMP")
    model.observe("SELECT ENAME FROM DEPT")

    assert model.kn_probability("ENAME", "FROM", "EMP") > model.kn_probability(
        "ENAME", "FROM", "DEPT"
    )
    assert 0.0 < model.kn_probability("ZZZ", "QQQ", "EMP") < 1.0


def test_completion_ranks_tables_by_what_follows_the_same_words(tmp_path) -> None:
    model = MiniSqlModel(corpus=[])
    for _ in range(5):
        model.observe("SELECT ENAME FROM DEPT")
    model.observe("SELECT ENAME FROM EMP")
    snapshot = SchemaSnapshot(owner="SCOTT", loaded=True)
    snapshot.add_table(TableInfo(name="EMP", owner="SCOTT"))
    snapshot.add_table(TableInfo(name="DEPT", owner="SCOTT"))
    completer = SqlCompleter(lambda: snapshot, model)

    names = [
        completion.text
        for completion in completer.get_completions(
            Document("select ename from ", len("select ename from ")),
            CompleteEvent(completion_requested=True),
        )
    ]

    assert "EMP" in names and "DEPT" in names
    assert names.index("DEPT") < names.index("EMP")
