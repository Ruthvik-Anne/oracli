"""Text clipboard: the Windows clipboard, or an in-memory one elsewhere."""

from __future__ import annotations

import sys
import time

__all__ = ["MemoryClipboard", "WindowsClipboard", "system_clipboard"]

_CF_UNICODETEXT = 13
_GMEM_MOVEABLE = 0x0002


class MemoryClipboard:
    def __init__(self, text: str = "") -> None:
        self.text = text

    def get(self) -> str:
        return self.text

    def set(self, text: str) -> None:
        self.text = text


class WindowsClipboard:
    """CF_UNICODETEXT through the Win32 API. Failures are ignored: copying is a
    convenience and must never crash the session."""

    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes

        self._ctypes = ctypes
        self._user = ctypes.WinDLL("user32")
        self._kernel = ctypes.WinDLL("kernel32")
        # Handles are pointer-sized; without these they are truncated on 64-bit.
        self._user.OpenClipboard.argtypes = [wintypes.HWND]
        self._user.GetClipboardData.argtypes = [wintypes.UINT]
        self._user.GetClipboardData.restype = wintypes.HANDLE
        self._user.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
        self._user.SetClipboardData.restype = wintypes.HANDLE
        self._kernel.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
        self._kernel.GlobalAlloc.restype = wintypes.HGLOBAL
        self._kernel.GlobalLock.argtypes = [wintypes.HGLOBAL]
        self._kernel.GlobalLock.restype = ctypes.c_void_p
        self._kernel.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
        self._kernel.GlobalFree.argtypes = [wintypes.HGLOBAL]

    def _open(self) -> bool:
        for _ in range(10):  # another program may hold it for a moment
            if self._user.OpenClipboard(None):
                return True
            time.sleep(0.01)
        return False

    def get(self) -> str:
        if not self._open():
            return ""
        try:
            handle = self._user.GetClipboardData(_CF_UNICODETEXT)
            if not handle:
                return ""
            pointer = self._kernel.GlobalLock(handle)
            if not pointer:
                return ""
            try:
                return self._ctypes.wstring_at(pointer)
            finally:
                self._kernel.GlobalUnlock(handle)
        finally:
            self._user.CloseClipboard()

    def set(self, text: str) -> None:
        data = text.replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-16-le") + b"\0\0"
        if not self._open():
            return
        try:
            handle = self._kernel.GlobalAlloc(_GMEM_MOVEABLE, len(data))
            if not handle:
                return
            pointer = self._kernel.GlobalLock(handle)
            if not pointer:
                self._kernel.GlobalFree(handle)
                return
            self._ctypes.memmove(pointer, data, len(data))
            self._kernel.GlobalUnlock(handle)
            self._user.EmptyClipboard()
            if not self._user.SetClipboardData(_CF_UNICODETEXT, handle):
                self._kernel.GlobalFree(handle)  # ownership not taken
        finally:
            self._user.CloseClipboard()


def system_clipboard() -> MemoryClipboard | WindowsClipboard:
    if sys.platform == "win32":
        try:
            return WindowsClipboard()
        except (OSError, AttributeError):
            pass
    return MemoryClipboard()
