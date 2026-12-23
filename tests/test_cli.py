from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from oracli import cli
from oracli.cli import Logon, main, parse_logon
from oracli.db import ExecutionError, ExecutionResult
from tests.test_engine import FakeDB


@pytest.fixture(autouse=True)
def isolated_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Never touch the real ~/.oracli history or encountered-error stores."""
    monkeypatch.setenv("ORACLI_HISTORY_DB", str(tmp_path / "history.db"))
    monkeypatch.setenv("ORACLI_ERRORS_DB", str(tmp_path / "errors.db"))
    monkeypatch.delenv("ORACLE_HOME", raising=False)


def write_script(tmp_path: Path, text: str, name: str = "run.sql") -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


# -- logon string parsing ----------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("scott/tiger@XE", Logon(user="scott", password="tiger", dsn="XE")),
        ("scott@XE", Logon(user="scott", dsn="XE")),
        ("scott", Logon(user="scott")),
        ("/", Logon(external=True)),
        ("/@XE", Logon(dsn="XE", external=True)),
        ("/ as sysdba", Logon(external=True, privilege="SYSDBA")),
        (
            "scott/tiger as sysdba",
            Logon(user="scott", password="tiger", privilege="SYSDBA"),
        ),
        ("scott/tiger as SYSOPER", Logon(user="scott", password="tiger", privilege="SYSOPER")),
        ("scott/'p@ss'@XE", Logon(user="scott", password="p@ss", dsn="XE")),
        ("scott/tiger@", Logon(user="scott", password="tiger", dsn=None)),
    ],
)
def test_parse_logon_forms(text: str, expected: Logon) -> None:
    assert parse_logon(text) == expected


def test_nolog_returns_none() -> None:
    assert parse_logon("/nolog") is None
    assert parse_logon("NOLOG") is None


@pytest.mark.parametrize("text", ["", "   ", "/ as bogus", "@XE"])
def test_malformed_logon_strings_are_rejected(text: str) -> None:
    with pytest.raises(ValueError):
        parse_logon(text)


# -- argument conflicts ------------------------------------------------------


def test_positional_and_flag_logon_together_is_an_error(capsys) -> None:
    with pytest.raises(SystemExit) as info:
        main(["scott/tiger", "-u", "other"])
    assert info.value.code == 2
    assert "either a logon string or --user" in capsys.readouterr().err


def test_connect_option_and_positional_together_is_an_error(capsys) -> None:
    with pytest.raises(SystemExit) as info:
        main(["--connect", "a/b", "c/d"])
    assert info.value.code == 2
    assert "not both" in capsys.readouterr().err


def test_password_without_user_is_an_error(capsys) -> None:
    with pytest.raises(SystemExit) as info:
        main(["-p", "secret"])
    assert info.value.code == 2
    assert "--user is required" in capsys.readouterr().err


def test_flag_logon_builds_logon_without_parsing_string(monkeypatch) -> None:
    seen: dict[str, Any] = {}

    def fake_script(args, logon):
        seen["logon"] = logon
        return 0

    monkeypatch.setattr(cli, "_run_script", fake_script)

    assert main(["-u", "scott", "-p", "tiger", "-d", "XE", "--script", "x.sql"]) == 0
    assert seen["logon"] == Logon(user="scott", password="tiger", dsn="XE")


# -- headless --script runs --------------------------------------------------


def test_missing_script_reports_sp2_0310(tmp_path: Path, capsys) -> None:
    code = main(["--script", str(tmp_path / "absent.sql")])

    assert code == 1
    assert 'SP2-0310: unable to open file' in capsys.readouterr().err


def test_script_runs_statements_and_returns_exit_code(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    db = FakeDB()
    monkeypatch.setattr(cli, "_connect_logon", lambda logon: db)
    script = write_script(tmp_path, "SELECT 1 FROM dual;\nEXIT 3\n")

    code = main(["scott/tiger@XE", "--script", str(script)])

    out = capsys.readouterr().out
    assert code == 3
    assert "1 row selected." in out
    assert db.closed is True


def test_script_without_exit_returns_zero(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(cli, "_connect_logon", lambda logon: FakeDB())
    script = write_script(tmp_path, "PROMPT hello from oracli\n")

    code = main(["scott/tiger@XE", "--script", str(script)])

    assert code == 0
    assert "hello from oracli" in capsys.readouterr().out


def test_script_error_prints_ora_code_and_guidance_switch_keeps_code(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    db = FakeDB()
    db.errors["SELECT * FROM missing_tbl"] = ExecutionError(
        "ORA-00942: table or view does not exist"
    )
    monkeypatch.setattr(cli, "_connect_logon", lambda logon: db)
    script = write_script(tmp_path, "SELECT * FROM missing_tbl;\nPROMPT after\n")

    code = main(["scott/tiger@XE", "--script", str(script)])
    out = capsys.readouterr().out
    assert code == 0
    assert "ORA-00942" in out
    assert "after" in out

    code = main(["scott/tiger@XE", "--script", str(script), "--no-guidance"])
    out = capsys.readouterr().out
    assert code == 0
    assert "ORA-00942" in out


def test_script_connect_failure_returns_one(tmp_path: Path, monkeypatch, capsys) -> None:
    def refuse(logon):
        raise ExecutionError("ORA-01017: invalid username/password; logon denied")

    monkeypatch.setattr(cli, "_connect_logon", refuse)
    script = write_script(tmp_path, "PROMPT never runs\n")

    code = main(["scott/wrong@XE", "--script", str(script)])

    assert code == 1
    assert "ORA-01017" in capsys.readouterr().err


def test_script_run_without_logon_reports_not_connected(tmp_path: Path, capsys) -> None:
    script = write_script(tmp_path, "SELECT 1 FROM dual;\n")

    code = main(["--script", str(script)])

    out = capsys.readouterr().out
    assert code == 0
    assert "SP2-0640: Not connected" in out


# -- Thick mode --------------------------------------------------------------


def test_thick_failure_returns_one(tmp_path: Path, monkeypatch, capsys) -> None:
    def no_client(lib_dir=None):
        raise ExecutionError("DPI-1047: Cannot locate a 64-bit Oracle Client library")

    monkeypatch.setattr(cli, "activate_thick_mode", no_client)
    script = write_script(tmp_path, "PROMPT x\n")

    code = main(["--thick", "--script", str(script)])

    assert code == 1
    err = capsys.readouterr().err
    assert "cannot enable Thick mode" in err
    assert "DPI-1047" in err


def test_lib_dir_implies_thick_mode(tmp_path: Path, monkeypatch) -> None:
    calls: list[Any] = []
    monkeypatch.setattr(cli, "activate_thick_mode", lambda lib_dir=None: calls.append(lib_dir))
    script = write_script(tmp_path, "PROMPT x\n")

    assert main(["--lib-dir", "C:/oracle/bin", "--script", str(script)]) == 0
    assert calls == ["C:/oracle/bin"]


# -- interactive launch ------------------------------------------------------


def test_interactive_launch_needs_a_terminal(capsys) -> None:
    code = main([])

    assert code == 2
    assert "interactive mode needs a terminal" in capsys.readouterr().err


class RecordingTui:
    instances: list["RecordingTui"] = []
    exit_code = 4

    def __init__(self, engine, **kwargs: Any) -> None:
        self.engine = engine
        self.kwargs = kwargs
        RecordingTui.instances.append(self)

    def notify_lookup_ready(self) -> None:
        pass

    def run(self) -> int:
        return RecordingTui.exit_code


@pytest.fixture
def tui_stub(monkeypatch: pytest.MonkeyPatch):
    import oracli.tui as tui_module

    RecordingTui.instances = []
    RecordingTui.exit_code = 4
    monkeypatch.setattr(tui_module, "OraCliTui", RecordingTui)
    monkeypatch.setattr(cli, "_is_interactive_terminal", lambda: True)
    return RecordingTui


def test_interactive_launch_applies_flags_and_returns_tui_code(tui_stub, monkeypatch) -> None:
    code = main(["--no-autocomplete", "--no-autocorrect", "--no-guidance"])

    assert code == 4
    tui = tui_stub.instances[0]
    assert tui.engine.settings.autocomplete is False
    assert tui.engine.settings.autocorrect is False
    assert tui.engine.show_guidance is False
    assert tui.kwargs.get("startup_error") is None


def test_interactive_launch_keeps_going_after_failed_logon(tui_stub, monkeypatch) -> None:
    def refuse(logon):
        raise ExecutionError("ORA-12541: TNS:no listener")

    monkeypatch.setattr(cli, "_connect_logon", refuse)

    code = main(["scott/tiger@NOWHERE"])

    assert code == 4
    tui = tui_stub.instances[0]
    assert tui.kwargs["startup_error"] == "ORA-12541: TNS:no listener"
    assert tui.engine.db is None


def test_interactive_launch_passes_connected_database(tui_stub, monkeypatch) -> None:
    db = FakeDB()
    monkeypatch.setattr(cli, "_connect_logon", lambda logon: db)

    assert main(["scott/tiger@XE"]) == 4

    tui = tui_stub.instances[0]
    assert tui.engine.db is db
    assert tui.kwargs["startup_error"] is None


def test_plain_oracli_logs_in_with_os_authentication_as_sysdba(
    tui_stub, monkeypatch
) -> None:
    seen: list[Logon] = []
    db = FakeDB()

    def fake_connect(logon):
        seen.append(logon)
        return db

    monkeypatch.setattr(cli, "_connect_logon", fake_connect)

    assert main([]) == 4

    assert seen == [Logon(external=True, privilege="SYSDBA")]
    assert tui_stub.instances[0].engine.db is db


def test_nolog_starts_disconnected_without_auto_logon(tui_stub, monkeypatch) -> None:
    monkeypatch.setattr(cli, "_connect_logon", lambda logon: pytest.fail("must not connect"))

    assert main(["/nolog"]) == 4

    assert tui_stub.instances[0].engine.db is None


def test_script_without_logon_does_not_auto_connect(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(cli, "_connect_logon", lambda logon: pytest.fail("must not connect"))
    script = write_script(tmp_path, "SELECT 1 FROM dual;\n")

    assert main(["--script", str(script)]) == 0

    assert "SP2-0640: Not connected" in capsys.readouterr().out
