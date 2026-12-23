from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any, Callable

import pytest
from prompt_toolkit.completion import CompleteEvent
from prompt_toolkit.document import Document

from oracli.completion import SqlCompleter
from oracli.corrector import AutoCorrector
from oracli.lookup import ColumnLookup
from oracli.schema import SchemaSnapshot, TableInfo
from tests.test_engine import FakeDB, make_engine


class StubConnection:
    def __init__(self, visible: tuple[str, ...] = ("ENAME",)) -> None:
        self.visible = set(visible)
        self.closed = False

    def describe(self, name: str) -> list[tuple[str, str, str]]:
        if name.upper() in ("EMP", "HR.EMP"):
            return [("EMPNO", "NOT NULL", "NUMBER(4)"), ("ENAME", "", "VARCHAR2(10)")]
        return []

    def query_rows(self, statement: str, binds: list | None = None) -> list[tuple]:
        if "all_tables" in statement:
            return [("HR", "EMPLOYEES"), ("HR", "JOBS")]
        if binds is None:
            return [(name,) for name in sorted(self.visible)]
        return [("EMP",)] if binds[0] in self.visible else []

    def close(self) -> None:
        self.closed = True


def _snapshot() -> SchemaSnapshot:
    snapshot = SchemaSnapshot(owner="SCOTT", loaded=True)
    snapshot.add_table(TableInfo(name="EMP", owner="SCOTT"))
    return snapshot


def _wait(predicate: Callable[[], bool], timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("timed out waiting for the background lookup")
        time.sleep(0.01)


def _wait_applied(engine, predicate: Callable[[], bool], timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while True:
        engine.apply_lookup_results()
        if predicate():
            return
        if time.monotonic() > deadline:
            raise AssertionError("timed out waiting for the background lookup")
        time.sleep(0.01)


def _collect(lookup: ColumnLookup, count: int) -> list[tuple[Any, str, str, Any]]:
    seen: list[tuple[Any, str, str, Any]] = []

    def done() -> bool:
        seen.extend(lookup.take_results())
        return len(seen) >= count

    _wait(done)
    return seen


def test_worker_answers_column_and_visibility_requests() -> None:
    lookup = ColumnLookup(lambda: StubConnection())
    snapshot = _snapshot()
    try:
        assert lookup.request(snapshot, "columns", "EMP") is True
        assert lookup.request(snapshot, "visible", "ENAME") is True
        results = {(kind, key): value for _, kind, key, value in _collect(lookup, 2)}
    finally:
        lookup.close()

    assert [c.name for c in results[("columns", "EMP")]] == ["EMPNO", "ENAME"]
    assert results[("visible", "ENAME")] is True


def test_duplicate_request_is_not_queued_twice() -> None:
    gate = threading.Event()

    class SlowConnection(StubConnection):
        def describe(self, name: str):
            gate.wait(3)
            return super().describe(name)

    lookup = ColumnLookup(lambda: SlowConnection())
    snapshot = _snapshot()
    try:
        assert lookup.request(snapshot, "columns", "EMP") is True
        assert lookup.request(snapshot, "columns", "EMP") is False
        gate.set()
        assert len(_collect(lookup, 1)) == 1
    finally:
        gate.set()
        lookup.close()


def test_failed_open_yields_empty_result_and_reopens_later() -> None:
    attempts: list[int] = []

    def opener() -> StubConnection:
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("ORA-12541: no listener")
        return StubConnection()

    lookup = ColumnLookup(opener)
    snapshot = _snapshot()
    try:
        lookup.request(snapshot, "columns", "EMP")
        first = _collect(lookup, 1)[0][3]
        lookup.request(snapshot, "columns", "EMP")
        second = _collect(lookup, 1)[0][3]
    finally:
        lookup.close()

    assert first == ()
    assert [c.name for c in second] == ["EMPNO", "ENAME"]
    assert len(attempts) == 2


def test_close_stops_the_worker_and_closes_its_connection() -> None:
    created: list[StubConnection] = []

    def opener() -> StubConnection:
        connection = StubConnection()
        created.append(connection)
        return connection

    lookup = ColumnLookup(opener)
    lookup.request(_snapshot(), "visible", "ENAME")
    _collect(lookup, 1)
    lookup.close()

    assert created and created[0].closed is True
    assert lookup.request(_snapshot(), "visible", "X") is False


def test_engine_queues_columns_without_blocking_and_applies_on_ui_side(
    tmp_path: Path,
) -> None:
    engine, _ = make_engine(tmp_path, FakeDB(), load_schema=True)
    snapshot = _snapshot()
    engine.schema_cache.update(snapshot)
    engine.enable_column_lookup(open_connection=lambda: StubConnection())
    try:
        started = time.monotonic()
        engine.ensure_table_columns("emp")
        assert time.monotonic() - started < 0.5
        _wait_applied(engine, lambda: bool(snapshot.tables["EMP"].columns))
    finally:
        engine.close()

    assert [c.name for c in snapshot.tables["EMP"].columns] == ["EMPNO", "ENAME"]


def test_engine_fetches_visible_columns_once_then_answers_immediately(tmp_path: Path) -> None:
    engine, _ = make_engine(tmp_path, FakeDB(), load_schema=True)
    snapshot = _snapshot()
    engine.schema_cache.update(snapshot)
    engine.enable_column_lookup(open_connection=lambda: StubConnection(("ENAME",)))
    try:
        _wait_applied(engine, lambda: snapshot.visible_columns is not None)
        # The very first question about a word is answered, not left pending.
        assert engine.column_is_visible("frm") is False
        assert engine.column_is_visible("ename") is True
    finally:
        engine.close()


def test_first_typo_is_corrected_with_the_background_lookup_on(tmp_path: Path) -> None:
    engine, _ = make_engine(tmp_path, FakeDB(), load_schema=True)
    snapshot = _snapshot()
    engine.schema_cache.update(snapshot)
    engine.enable_column_lookup(open_connection=lambda: StubConnection(("ENAME",)))
    try:
        _wait_applied(engine, lambda: snapshot.visible_columns is not None)
        corrector = AutoCorrector(
            engine.get_schema, engine.model, column_visible=engine.column_is_visible
        )
        correction = corrector.correct("select * from emp where ename lik")
    finally:
        engine.close()

    assert correction is not None and correction.replacement == "LIKE"


def test_results_for_a_replaced_snapshot_are_ignored(tmp_path: Path) -> None:
    engine, _ = make_engine(tmp_path, FakeDB(), load_schema=True)
    old = _snapshot()
    engine.schema_cache.update(old)
    engine.enable_column_lookup(open_connection=lambda: StubConnection())
    try:
        engine.ensure_table_columns("EMP")
        engine.schema_cache.update(_snapshot())  # refresh happens before the answer
        time.sleep(0.3)  # give the worker time to answer for the old snapshot
        engine.apply_lookup_results()
    finally:
        engine.close()

    assert old.tables["EMP"].columns == ()
    assert engine.get_schema().tables["EMP"].columns == ()


def test_disconnect_stops_the_lookup_thread(tmp_path: Path) -> None:
    engine, _ = make_engine(tmp_path, FakeDB(), load_schema=True)
    engine.schema_cache.update(_snapshot())
    engine.enable_column_lookup(open_connection=lambda: StubConnection())
    worker = engine._lookup._thread
    assert worker.is_alive()

    engine._stop_column_lookup()
    worker.join(2)

    assert not worker.is_alive()
    assert engine._lookup is None


def test_other_schemas_complete_as_owner_then_table(tmp_path: Path) -> None:
    engine, _ = make_engine(tmp_path, FakeDB(), load_schema=True)
    snapshot = _snapshot()
    engine.schema_cache.update(snapshot)
    engine.enable_column_lookup(open_connection=lambda: StubConnection())
    try:
        _wait_applied(engine, lambda: snapshot.foreign is not None)
        completer = SqlCompleter(
            engine.get_schema, engine.model, column_loader=engine.ensure_table_columns
        )

        def names(text: str) -> list[str]:
            return [c.text for c in completer.get_completions(Document(text, len(text)), CompleteEvent())]

        assert "HR" in names("select * from h")
        assert set(names("select * from hr.")) == {"EMPLOYEES", "JOBS"}
    finally:
        engine.close()
