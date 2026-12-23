"""Platform input helpers.

prompt_toolkit 3.0.x has no distinct Shift+Enter key. On Windows we use the
Win32 console input records directly so Shift+Enter can be distinguished from a
plain Enter, then translate it to an internal sentinel (F23) that the editor
binds to "insert newline".

The Win32 console API exposes Shift state in KEY_EVENT_RECORD.ControlKeyState.
ReadConsoleInputW returns those records even inside Windows Terminal. The VT
input mode used by prompt_toolkit's "VT100 console reader" only reads
UnicodeChar and therefore drops the Shift modifier for Enter.
"""

from __future__ import annotations

import sys
from typing import Any, ContextManager

from prompt_toolkit.keys import Keys

# Internal sentinel for a Shift+Enter keypress. It is bound in tui.py to
# Buffer.newline. F23 is not otherwise used by the application.
SHIFT_ENTER_KEY = Keys.F23

__all__ = ["SHIFT_ENTER_KEY", "create_platform_input"]


def create_platform_input() -> Any | None:
    """Return a non-default input for an interactive Windows console.

    Returns ``None`` so prompt_toolkit can choose its normal input everywhere
    else. When stdin is redirected (tests, pipes) prompt_toolkit's pipe input
    should be used instead.
    """
    if sys.platform != "win32":
        return None
    try:
        if not sys.stdin.isatty():
            return None
    except (AttributeError, ValueError):
        return None
    return _create_windows_input()


def _create_windows_input() -> Any:
    # Imported lazily so non-Windows and non-interactive runs never touch the
    # Win32 input stack.
    from ctypes import byref, pointer
    from ctypes.wintypes import DWORD
    from prompt_toolkit.input.win32 import (
        ConsoleInputReader,
        ENABLE_VIRTUAL_TERMINAL_INPUT,
        STD_INPUT_HANDLE,
        Win32Input,
        windll,
    )
    from prompt_toolkit.key_binding.key_processor import KeyPress

    class ShiftAwareConsoleInputReader(ConsoleInputReader):
        def _event_to_key_presses(self, ev: Any) -> list[KeyPress]:
            ctrl = self.LEFT_CTRL_PRESSED | self.RIGHT_CTRL_PRESSED
            alt = self.LEFT_ALT_PRESSED | self.RIGHT_ALT_PRESSED
            shift = bool(ev.ControlKeyState & self.SHIFT_PRESSED)
            has_other_modifier = bool(ev.ControlKeyState & (ctrl | alt))
            key_is_enter = ev.VirtualKeyCode == 13 or ev.uChar.UnicodeChar in (
                "\r",
                "\n",
            )
            if shift and not has_other_modifier and key_is_enter:
                return [KeyPress(SHIFT_ENTER_KEY, "")]
            return super()._event_to_key_presses(ev)

    class _NoVtRawMode(ContextManager[None]):
        """Raw console mode using Win32 input records, never VT sequences."""

        def __init__(self) -> None:
            self.handle = None
            self.original_mode = None

        def __enter__(self) -> None:
            from ctypes.wintypes import HANDLE

            handle = HANDLE(windll.kernel32.GetStdHandle(STD_INPUT_HANDLE))
            original = DWORD()
            windll.kernel32.GetConsoleMode(handle, pointer(original))
            self.handle = handle
            self.original_mode = original
            new_mode = original.value & ~(
                0x0004  # ENABLE_ECHO_INPUT
                | 0x0002  # ENABLE_LINE_INPUT
                | 0x0001  # ENABLE_PROCESSED_INPUT
                | ENABLE_VIRTUAL_TERMINAL_INPUT
                | 0x0040  # ENABLE_QUICK_EDIT_MODE: it would swallow the mouse
            )
            new_mode |= 0x0080 | 0x0010  # ENABLE_EXTENDED_FLAGS, ENABLE_MOUSE_INPUT
            windll.kernel32.SetConsoleMode(handle, new_mode)
            return None

        def __exit__(self, *exc: Any) -> None:
            if self.handle is not None and self.original_mode is not None:
                windll.kernel32.SetConsoleMode(self.handle, self.original_mode)

    class ShiftAwareWin32Input(Win32Input):
        def __init__(self) -> None:
            # Avoid Win32Input.__init__ selecting the VT reader. Set the
            # fields it expects before using the same reader construction.
            super().__init__()
            old_reader = self.console_input_reader
            self._use_virtual_terminal_input = False
            self.console_input_reader = ShiftAwareConsoleInputReader()
            try:
                old_reader.close()
            except Exception:
                pass

        def raw_mode(self) -> ContextManager[None]:
            return _NoVtRawMode()

        def cooked_mode(self) -> ContextManager[None]:
            # Restore cooked mode through the original implementation.
            from prompt_toolkit.input.win32 import cooked_mode

            return cooked_mode()

    # Keep byref imported for the Windows runtime path; it is used by older
    # prompt_toolkit versions' input helpers and costs nothing.
    _ = byref
    return ShiftAwareWin32Input()
