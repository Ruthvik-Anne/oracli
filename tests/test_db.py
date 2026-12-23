from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import oracli.db as db_mod
from oracli.db import (
    Database,
    ExecutionError,
    activate_thick_mode,
    connect,
    thick_library_dir,
)
from oracli.schema import load_schema_snapshot


@pytest.fixture
def thick_state(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state = {"active": False, "error": None}
    monkeypatch.setattr(db_mod, "_THICK_STATE", state)
    return state


class FakeConnection:
    def __init__(self, username: str = "scott") -> None:
        self.username = username
        self.version = "21.0.0.0.0"
        self.dsn = "XE"
        self.autocommit = True


class FakeConnectRecorder:
    def __init__(self, result: Any = None, error: Exception | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.result = result or FakeConnection()
        self.error = error

    def __call__(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return self.result


def test_plain_logon_uses_thin_mode_and_never_activates_thick(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorder = FakeConnectRecorder()
    monkeypatch.setattr(db_mod.oracledb, "connect", recorder)
    monkeypatch.setattr(
        db_mod,
        "activate_thick_mode",
        lambda *_a, **_k: pytest.fail("thick mode must stay off for plain logons"),
    )

    database = connect("scott", "tiger", "XE")

    assert recorder.calls == [{"user": "scott", "password": "tiger", "dsn": "XE"}]
    assert isinstance(database, Database)
    assert database.username == "scott"


def test_external_logon_activates_thick_and_omits_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorder = FakeConnectRecorder()
    activations: list[Any] = []
    monkeypatch.setattr(db_mod.oracledb, "connect", recorder)
    monkeypatch.setattr(db_mod, "thick_mode_available", lambda: False)
    monkeypatch.setattr(db_mod, "activate_thick_mode", lambda lib_dir=None: activations.append(lib_dir))

    connect(external=True, dsn="XE", lib_dir="C:/oracle")

    assert activations == ["C:/oracle"]
    assert recorder.calls == [{"externalauth": True, "dsn": "XE"}]


def test_external_logon_fails_when_thick_mode_cannot_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorder = FakeConnectRecorder()
    monkeypatch.setattr(db_mod.oracledb, "connect", recorder)
    monkeypatch.setattr(db_mod, "thick_mode_available", lambda: False)

    def boom(lib_dir=None):
        raise ExecutionError("DPI-1047: Cannot locate a 64-bit Oracle Client library")

    monkeypatch.setattr(db_mod, "activate_thick_mode", boom)

    with pytest.raises(ExecutionError, match="DPI-1047"):
        connect(external=True)
    assert recorder.calls == []


def test_privileged_password_logon_continues_when_thick_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorder = FakeConnectRecorder()
    monkeypatch.setattr(db_mod.oracledb, "connect", recorder)
    monkeypatch.setattr(db_mod, "thick_mode_available", lambda: False)

    def boom(lib_dir=None):
        raise ExecutionError("no client")

    monkeypatch.setattr(db_mod, "activate_thick_mode", boom)

    connect("sys", "pw", "XE", privilege="sysdba")

    assert recorder.calls == [
        {"user": "sys", "password": "pw", "dsn": "XE", "mode": db_mod.oracledb.AUTH_MODE_SYSDBA}
    ]


def test_privilege_mode_is_mapped_to_driver_constant(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = FakeConnectRecorder()
    monkeypatch.setattr(db_mod.oracledb, "connect", recorder)

    connect("sys", "pw", "XE", privilege="SYSOPER", auto_thick=False)

    assert recorder.calls[0]["mode"] == db_mod.oracledb.AUTH_MODE_SYSOPER


def test_unsupported_privilege_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = FakeConnectRecorder()
    monkeypatch.setattr(db_mod.oracledb, "connect", recorder)

    with pytest.raises(ExecutionError, match="Unsupported logon privilege"):
        connect("sys", "pw", None, privilege="SYSBOGUS", auto_thick=False)
    assert recorder.calls == []


def test_driver_error_becomes_execution_error_with_ora_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = db_mod.oracledb.Error("ORA-01017: invalid username/password; logon denied")
    monkeypatch.setattr(db_mod.oracledb, "connect", FakeConnectRecorder(error=error))

    with pytest.raises(ExecutionError) as info:
        connect("scott", "wrong", "XE")

    assert "ORA-01017" in str(info.value)


def test_activate_thick_mode_passes_library_dir_once(
    monkeypatch: pytest.MonkeyPatch, thick_state: dict[str, Any], tmp_path: Path
) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(db_mod.oracledb, "init_oracle_client", lambda **kw: calls.append(kw))

    activate_thick_mode(str(tmp_path))
    activate_thick_mode(str(tmp_path))

    assert calls == [{"lib_dir": str(tmp_path)}]
    assert thick_state["active"] is True
    assert thick_state["error"] is None


def test_activate_thick_mode_records_failure(
    monkeypatch: pytest.MonkeyPatch, thick_state: dict[str, Any]
) -> None:
    def fail(**_kw: Any) -> None:
        raise RuntimeError("DPI-1047: no client")

    monkeypatch.setattr(db_mod.oracledb, "init_oracle_client", fail)

    with pytest.raises(ExecutionError, match="DPI-1047"):
        activate_thick_mode("C:/missing")

    assert thick_state["active"] is False
    assert "DPI-1047" in thick_state["error"]


def test_thick_library_dir_prefers_bin_subdirectory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "bin").mkdir()
    monkeypatch.setenv("ORACLI_ORACLE_LIB_DIR", str(tmp_path))
    monkeypatch.delenv("ORACLE_HOME", raising=False)

    assert thick_library_dir() == str(tmp_path / "bin")


def test_thick_library_dir_accepts_plain_directory_and_missing_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ORACLI_ORACLE_LIB_DIR", str(tmp_path))
    assert thick_library_dir() == str(tmp_path)

    monkeypatch.setenv("ORACLI_ORACLE_LIB_DIR", str(tmp_path / "absent"))
    assert thick_library_dir() is None

    monkeypatch.delenv("ORACLI_ORACLE_LIB_DIR")
    monkeypatch.delenv("ORACLE_HOME", raising=False)
    assert thick_library_dir() is None


class FakeCursor:
    def __init__(self, responses: dict[str, tuple[list[str], list[tuple]]], fail: set[str]):
        self._responses = responses
        self._fail = fail
        self.description = None
        self._rows: list[tuple] = []
        self.rowcount = -1
        self.arraysize = 100

    def execute(self, statement: str, binds: list | None = None) -> None:
        for marker in self._fail:
            if marker in statement:
                raise RuntimeError(f"ORA-00942: table or view does not exist ({marker})")
        for marker, (names, rows) in self._responses.items():
            if marker in statement:
                self.description = [(name,) for name in names]
                self._rows = list(rows)
                return
        self.description = None
        self._rows = []

    def fetchall(self) -> list[tuple]:
        return list(self._rows)

    def close(self) -> None:
        pass


class FakeSchemaConnection(FakeConnection):
    def __init__(self, responses, fail=()) -> None:
        super().__init__("scott")
        self._responses = responses
        self._fail = set(fail)

    def cursor(self) -> FakeCursor:
        return FakeCursor(self._responses, self._fail)


def _schema_responses() -> dict[str, tuple[list[str], list[tuple]]]:
    return {
        "from user_tables": (["table_name"], [("EMP",)]),
        "from user_views": (["view_name"], [("DEPT_V",)]),
        "from user_synonyms": (
            ["synonym_name", "table_owner", "table_name"],
            [("E", "SCOTT", "EMP"), ("REMOTE", "OTHER", "THING")],
        ),
    }


def test_schema_snapshot_reads_only_user_dictionary_views() -> None:
    database = Database(FakeSchemaConnection(_schema_responses()))

    snapshot = load_schema_snapshot(database)

    assert snapshot.loaded is True
    assert snapshot.error is None
    assert snapshot.owner == "SCOTT"
    assert snapshot.tables["EMP"].kind == "table"
    assert snapshot.tables["EMP"].columns == ()
    assert snapshot.column_loaded == set()
    assert snapshot.tables["DEPT_V"].kind == "view"
    assert snapshot.synonyms["E"] == "EMP"
    assert snapshot.synonyms["REMOTE"] == "THING"


def test_schema_snapshot_records_partial_failure_without_raising() -> None:
    database = Database(
        FakeSchemaConnection(_schema_responses(), fail=("from user_views",))
    )

    snapshot = load_schema_snapshot(database)

    assert snapshot.loaded is True
    assert snapshot.error is not None and "ORA-00942" in snapshot.error
    assert "EMP" in snapshot.tables
    assert "DEPT_V" not in snapshot.tables
