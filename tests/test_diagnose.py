from __future__ import annotations

from pathlib import Path

import pytest

from oracli.db import ExecutionError
from oracli.diagnose import diagnose
from oracli.schema import ColumnInfo, SchemaSnapshot, TableInfo
from tests.test_engine import FakeDB, advisor_with_store, make_engine, out


def _schema() -> SchemaSnapshot:
    snapshot = SchemaSnapshot(owner="HR", loaded=True)
    snapshot.add_table(
        TableInfo(name="EMPLOYEES", columns=(ColumnInfo("ENAME"), ColumnInfo("SALARY")))
    )
    return snapshot


@pytest.mark.parametrize(
    ("code", "raw", "statement", "expected"),
    [
        ("ORA-00942", "ORA-00942: table or view does not exist",
         "select * from employes", "Did you mean EMPLOYEES?"),
        ("ORA-00904", 'ORA-00904: "ENAM": invalid identifier',
         "select enam from employees", "Did you mean ENAME?"),
        ("ORA-00904", 'ORA-00904: "ASHA": invalid identifier',
         "select * from employees where ename = asha", "single quotes"),
        ("ORA-00933", "ORA-00933: SQL command not properly ended",
         "select * from employees limit 5", "FETCH FIRST"),
        ("ORA-00936", "ORA-00936: missing expression",
         "select ename, from employees", "Remove the last comma"),
        ("ORA-00937", "ORA-00937: not a single-group group function",
         "select ename, count(*) from employees", "GROUP BY ename"),
        ("ORA-00900", "ORA-00900: invalid SQL statement", "selec 1 from dual", "SELECT"),
    ],
)
def test_diagnose_reads_the_statement(code: str, raw: str, statement: str, expected: str) -> None:
    causes = diagnose(code, raw, statement, _schema())
    assert causes, code
    assert expected.lower() in f"{causes[0].why} {causes[0].fix}".lower()


def test_report_records_the_latest_error_and_demotes_it(tmp_path: Path) -> None:
    db = FakeDB()
    statement = "select * from employees limit 5"
    db.errors[statement] = ExecutionError("ORA-00933: SQL command not properly ended")
    advisor = advisor_with_store(tmp_path)
    engine, captured = make_engine(tmp_path, db, advisor=advisor)

    engine.run_interactive("$report")
    assert "No error to report yet." in out(captured)

    engine.run_interactive(statement + ";")
    assert "Oracle has no LIMIT clause" in out(captured)
    engine.run_interactive("$report")
    engine.run_interactive("$report")
    assert "Reported the explanation for ORA-00933" in out(captured)
    assert "already reported" in out(captured)
    assert advisor.store.report_counts()[("ORA-00933", "limit")] == 1

    for _ in range(2):
        engine.run_interactive(statement + ";")
        engine.run_interactive("$report")
    captured.clear()
    engine.run_interactive(statement + ";")
    assert "Oracle has no LIMIT clause" not in out(captured)
    assert "ORA-00933" in out(captured)


def test_clear_screen_in_a_script_is_ignored(tmp_path: Path) -> None:
    engine, captured = make_engine(tmp_path, FakeDB())
    engine.run_interactive("clear screen")
    assert "not support" not in out(captured)


def test_unknown_first_word_is_explained(tmp_path: Path) -> None:
    engine, captured = make_engine(tmp_path, FakeDB(), advisor=advisor_with_store(tmp_path))
    engine.run_interactive("selec 1 from dual;")
    assert "Did you mean SELECT?" in out(captured)


def test_column_advice_describes_the_table_after_the_failure(tmp_path: Path) -> None:
    db = FakeDB()
    statement = "select last_nam from employees"
    db.errors[statement] = ExecutionError('ORA-00904: "LAST_NAM": invalid identifier')
    engine, captured = make_engine(
        tmp_path, db, advisor=advisor_with_store(tmp_path), load_schema=True
    )
    snapshot = SchemaSnapshot(owner="HR", loaded=True)
    snapshot.add_table(TableInfo(name="EMPLOYEES"))
    engine.schema_cache.update(snapshot)

    engine.run_interactive(statement + ";")

    assert "Did you mean LAST_NAME?" in out(captured)
