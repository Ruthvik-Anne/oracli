from __future__ import annotations

import sys

import pytest

from oracli import terminal


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 console input stack")
def test_windows_console_input_stack_imports_and_builds() -> None:
    # Regression: DWORD lives in ctypes.wintypes. An ImportError here means the
    # real full-screen app cannot start on Windows, which the pipe-input tests
    # never exercise.
    terminal._create_windows_input()


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 console input stack")
def test_create_platform_input_uses_win32_when_attached_to_a_console(monkeypatch) -> None:
    monkeypatch.setattr(terminal.sys.stdin, "isatty", lambda: True, raising=False)
    created = terminal.create_platform_input()
    assert created is not None
    assert type(created).__name__ == "ShiftAwareWin32Input"
