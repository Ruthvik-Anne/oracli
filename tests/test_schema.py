from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from prompt_toolkit.completion import CompleteEvent
from prompt_toolkit.document import Document

import oracli.engine as engine_mod
from oracli.completion import SqlCompleter
from oracli.corrector import AutoCorrector
from oracli.schema import ColumnInfo, SchemaSnapshot, TableInfo, load_table_columns
from tests.test_engine import FakeDB, make_engine


class DescribeStub:
    def __init__(self) -> None:
        self.seen: list[str] = []

    def describe(self, name: str) -> list[tuple[str, str, str]]:
        self.seen.append(name)
        if name.upper() in ("EMP", "HR.EMP"):
            return [("EMPNO", "NOT NULL", "NUMBER(4)"), ("ENAME", "", "VARCHAR2(10)")]
        return []


class LookupStub(FakeDB):
    def __init__(self, visible: set[str]) -> None:
        super().__init__()
        self.visible = visible
        self.lookups: list[str] = []

    def query_rows(self, statement: str, binds: list | None = None) -> list[tuple]:
        word = (binds or [""])[0]
        self.lookups.append(word)
        return [("EMP",)] if word in self.visible else []


def _large_snapshot(count: int = 500) -> SchemaSnapshot:
    snapshot = SchemaSnapshot(owner="SCOTT", loaded=True)
    for index in range(count):
        snapshot.add_table(TableInfo(name=f"T{index:03d}", kind="table", owner="SCOTT"))
    return snapshot


def test_load_table_columns_uses_describe_and_maps_nullability() -> None:
    stub = DescribeStub()

    columns = load_table_columns(stub, "emp")

    assert columns == (
        ColumnInfo(name="EMPNO", data_type="NUMBER(4)", nullable=False),
        ColumnInfo(name="ENAME", data_type="VARCHAR2(10)", nullable=True),
    )
    assert stub.seen == ["emp"]


def test_set_columns_keeps_snapshot_and_marks_table_loaded() -> None:
    snapshot = _large_snapshot(3)
    snapshot.set_columns("t001", (ColumnInfo(name="ID"),))

    assert [c.name for c in snapshot.tables["T001"].columns] == ["ID"]
    assert snapshot.tables["T000"].columns == ()
    assert snapshot.column_loaded == {"T001"}


def test_columns_load_on_demand_beyond_the_old_400_table_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def fake_loader(db: Any, name: str) -> tuple[ColumnInfo, ...]:
        calls.append(name)
        return (ColumnInfo(name="ID", data_type="NUMBER", nullable=False),)

    monkeypatch.setattr(engine_mod, "load_table_columns", fake_loader)
    engine, _ = make_engine(tmp_path, FakeDB(), load_schema=True)
    engine.schema_cache.update(_large_snapshot(500))

    engine.ensure_table_columns("t499")
    engine.ensure_table_columns("T499")

    assert calls == ["T499"]
    assert [c.name for c in engine.get_schema().tables["T499"].columns] == ["ID"]


def test_qualified_table_outside_the_schema_is_described_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def fake_loader(db: Any, name: str) -> tuple[ColumnInfo, ...]:
        calls.append(name)
        return (ColumnInfo(name="EMPNO"),)

    monkeypatch.setattr(engine_mod, "load_table_columns", fake_loader)
    engine, _ = make_engine(tmp_path, FakeDB(), load_schema=True)
    engine.schema_cache.update(_large_snapshot(2))

    engine.ensure_table_columns("hr.employees")
    engine.ensure_table_columns("HR.EMPLOYEES")

    assert calls == ["HR.EMPLOYEES"]
    table = engine.get_schema().resolve("HR.EMPLOYEES")
    assert table is not None
    assert [c.name for c in table.columns] == ["EMPNO"]


def test_synonym_columns_fill_the_target_and_the_synonym(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def fake_loader(db: Any, name: str) -> tuple[ColumnInfo, ...]:
        calls.append(name)
        return (ColumnInfo(name="ENAME"),)

    monkeypatch.setattr(engine_mod, "load_table_columns", fake_loader)
    snapshot = SchemaSnapshot(owner="SCOTT", loaded=True)
    snapshot.add_table(TableInfo(name="EMP", owner="SCOTT"))
    snapshot.add_table(TableInfo(name="E", kind="synonym", owner="SCOTT"))
    snapshot.synonyms["E"] = "EMP"
    engine, _ = make_engine(tmp_path, FakeDB(), load_schema=True)
    engine.schema_cache.update(snapshot)

    engine.ensure_table_columns("e")

    assert calls == ["EMP"]
    assert [c.name for c in snapshot.tables["E"].columns] == ["ENAME"]
    assert [c.name for c in snapshot.tables["EMP"].columns] == ["ENAME"]


def test_failed_column_read_is_not_retried_until_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def failing(db: Any, name: str) -> tuple[ColumnInfo, ...]:
        calls.append(name)
        raise RuntimeError("ORA-01031: insufficient privileges")

    monkeypatch.setattr(engine_mod, "load_table_columns", failing)
    engine, _ = make_engine(tmp_path, FakeDB(), load_schema=True)
    engine.schema_cache.update(_large_snapshot(2))

    engine.ensure_table_columns("T001")
    engine.ensure_table_columns("T001")

    assert calls == ["T001"]


def test_no_column_reads_without_a_connection_or_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        engine_mod,
        "load_table_columns",
        lambda db, name: pytest.fail("no connection, so no column read"),
    )
    engine, _ = make_engine(tmp_path, FakeDB(), load_schema=True)
    engine.db = None
    engine.schema_cache.update(_large_snapshot(1))
    engine.ensure_table_columns("T000")

    engine_off, _ = make_engine(tmp_path, FakeDB(), load_schema=False)
    engine_off.schema_cache.update(_large_snapshot(1))
    engine_off.ensure_table_columns("T000")


def test_column_visibility_lookup_is_cached_per_word(tmp_path: Path) -> None:
    engine, _ = make_engine(tmp_path, LookupStub({"ENAME"}), load_schema=True)
    engine.schema_cache.update(_large_snapshot(1))

    assert engine.column_is_visible("ename") is True
    assert engine.column_is_visible("ENAME") is True
    assert engine.column_is_visible("frm") is False
    assert engine.column_is_visible("frm") is False
    assert engine.db.lookups == ["ENAME", "FRM"]


def test_completion_loads_columns_for_the_alias_before_suggesting(
    tmp_path: Path,
) -> None:
    snapshot = SchemaSnapshot(owner="SCOTT", loaded=True)
    snapshot.add_table(TableInfo(name="EMP", owner="SCOTT"))
    loaded: list[str] = []

    def loader(name: str) -> None:
        loaded.append(name)
        snapshot.set_columns(name, (ColumnInfo(name="ENAME"), ColumnInfo(name="EMPNO")))

    completer = SqlCompleter(lambda: snapshot, column_loader=loader)
    text = "select e. from emp e"
    document = Document(text, len("select e."))

    names = [
        completion.text
        for completion in completer.get_completions(document, CompleteEvent())
    ]

    assert "emp" in loaded
    assert "ENAME" in names and "EMPNO" in names


def test_corrector_asks_for_the_statement_tables_first() -> None:
    snapshot = _large_snapshot(2)
    loaded: list[str] = []
    corrector = AutoCorrector(lambda: snapshot, column_loader=loaded.append)

    corrector.correct("select * from T001 slect")

    assert loaded == ["T001"]


def test_corrector_leaves_words_that_are_real_columns_alone() -> None:
    snapshot = _large_snapshot(1)
    plain = AutoCorrector(lambda: snapshot)
    verified = AutoCorrector(lambda: snapshot, column_visible=lambda w: w.upper() == "FRM")

    assert plain.correct("select * frm").replacement == "FROM"
    assert verified.correct("select * frm") is None


def test_oracli_dollar_commands_are_not_autocorrected() -> None:
    corrector = AutoCorrector(lambda: _large_snapshot(1))

    assert corrector.correct("$slect") is None
    assert corrector.correct("$autocorrect") is None
    assert corrector.correct("select $autocomplt") is None
