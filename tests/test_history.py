from __future__ import annotations

import sqlite3
from pathlib import Path

from oracli.history import SQLiteHistory, redact_statement
from tests.test_engine import FakeDB, make_engine


def test_history_round_trip_preserves_multiline_statements(tmp_path: Path) -> None:
    db_path = tmp_path / "history.db"
    history = SQLiteHistory(db_path)
    statement = "select employee_id,\n       last_name\nfrom employees;"

    history.append_string(statement)

    reloaded = SQLiteHistory(db_path)
    assert reloaded.get_strings() == [statement]
    assert list(reloaded.load_history_strings()) == [statement]


def test_history_yields_newest_first_for_prompt_toolkit(tmp_path: Path) -> None:
    history = SQLiteHistory(tmp_path / "history.db")
    history.append_string("select 1 from dual;")
    history.append_string("select 2\nfrom dual;")

    assert list(history.load_history_strings()) == [
        "select 2\nfrom dual;",
        "select 1 from dual;",
    ]
    assert history.get_strings()[0] == "select 1 from dual;"


def test_history_survives_new_instance(tmp_path: Path) -> None:
    db_path = tmp_path / "history.db"
    first = SQLiteHistory(db_path)
    first.append_string("select 'first'\nfrom dual;")

    second = SQLiteHistory(db_path)
    second.append_string("select 'second'\nfrom dual;")

    third = SQLiteHistory(db_path)
    assert third.get_strings() == [
        "select 'first'\nfrom dual;",
        "select 'second'\nfrom dual;",
    ]


def test_history_does_not_store_blank_statements(tmp_path: Path) -> None:
    history = SQLiteHistory(tmp_path / "history.db")
    history.append_string("   \n\t")
    history.append_string("")

    assert history.get_strings() == []
    with sqlite3.connect(tmp_path / "history.db") as conn:
        assert conn.execute("select count(*) from statement_history").fetchone()[0] == 0


def test_connect_password_is_masked_before_storage(tmp_path: Path) -> None:
    db_path = tmp_path / "history.db"
    history = SQLiteHistory(db_path)

    history.append_string("connect scott/tiger@XE")
    history.append_string("CONN hr/secret AS SYSDBA")
    history.append_string("select 1 from dual;")

    stored = SQLiteHistory(db_path).get_strings()
    assert stored == [
        "connect scott/********@XE",
        "CONN hr/******** AS SYSDBA",
        "select 1 from dual;",
    ]
    with sqlite3.connect(db_path) as conn:
        rows = [row[0] for row in conn.execute("select statement from statement_history")]
    assert not any("tiger" in row or "secret" in row for row in rows)


def test_redact_statement_leaves_other_text_alone() -> None:
    assert redact_statement("select 'connect a/b' from dual") == "select 'connect a/b' from dual"
    assert redact_statement("connect scott@XE") == "connect scott@XE"
    assert redact_statement("connect scott/tiger") == "connect scott/********"
    multi = "select 1\nfrom dual;\nconnect hr/pw@XE"
    assert redact_statement(multi).splitlines()[-1] == "connect hr/********@XE"


def test_store_string_also_redacts_and_ignores_blank_input(tmp_path: Path) -> None:
    db_path = tmp_path / "history.db"
    history = SQLiteHistory(db_path)

    history.store_string("connect scott/tiger@XE")
    history.store_string("   ")

    assert SQLiteHistory(db_path).get_strings() == ["connect scott/********@XE"]


def test_engine_record_history_false_does_not_store_twice(tmp_path: Path) -> None:
    history = SQLiteHistory(tmp_path / "history.db")
    engine, _ = make_engine(tmp_path, FakeDB(), history=history)

    engine.run_interactive("select 1 from dual;", record_history=False)

    assert history.get_strings() == []


def test_engine_records_redacted_connect_in_history(tmp_path: Path) -> None:
    history = SQLiteHistory(tmp_path / "history.db")
    engine, _ = make_engine(
        tmp_path,
        FakeDB(),
        history=history,
        connect_factory=lambda *a, **k: FakeDB("SCOTT"),
    )

    engine.run_interactive("connect scott/tiger@XE")

    assert history.get_strings() == ["connect scott/********@XE"]


def test_history_creates_parent_directory(tmp_path: Path) -> None:
    db_path = tmp_path / "nested" / "location" / "history.db"
    history = SQLiteHistory(db_path)
    history.append_string("select 1 from dual;")

    assert db_path.exists()
    assert SQLiteHistory(db_path).get_strings() == ["select 1 from dual;"]
