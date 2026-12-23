"""Colours chosen from the terminal's background by WCAG contrast.

The background is found, in order, from ``ORACLI_BACKGROUND`` (``light``,
``dark`` or ``#rrggbb``), the terminal's answer to the OSC 11 query, the Windows
console colour table (only outside Windows Terminal, where that table is not the
real theme), ``COLORFGBG``, and finally "dark".

Each colour role has a preferred hue. The colour used is the xterm-256 palette
entry nearest to that hue which also reaches the role's contrast ratio against
the background, so it stays readable and is shown exactly on 256-colour output.
"""

from __future__ import annotations

import os
import re
import sys
import time

__all__ = [
    "RGB",
    "contrast_ratio",
    "detect_background",
    "parse_background",
    "pick",
    "style_rules",
]

RGB = tuple[int, int, int]

DARK_DEFAULT: RGB = (12, 12, 12)
LIGHT_DEFAULT: RGB = (255, 255, 255)
_TEXT = 4.5  # WCAG AA for normal-size text

_LEVELS = (0, 95, 135, 175, 215, 255)
# 16-231 is the colour cube, 232-255 the greys. 0-15 are themeable, so unused.
_PALETTE: tuple[RGB, ...] = tuple(
    (r, g, b) for r in _LEVELS for g in _LEVELS for b in _LEVELS
) + tuple((8 + 10 * i,) * 3 for i in range(24))

_ROLES: dict[str, RGB] = {
    "green": (60, 190, 90),
    "yellow": (215, 175, 40),
    "red": (230, 60, 60),
    "cyan": (40, 185, 200),
    "blue": (70, 140, 230),
    "magenta": (190, 95, 215),
    "orange": (235, 140, 50),
    "pink": (225, 100, 150),
    "purple": (150, 120, 230),
    "dim": (128, 128, 128),
}


def _linear(channel: int) -> float:
    value = channel / 255
    return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4


def luminance(color: RGB) -> float:
    r, g, b = (_linear(c) for c in color)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast_ratio(a: RGB, b: RGB) -> float:
    high, low = sorted((luminance(a), luminance(b)), reverse=True)
    return (high + 0.05) / (low + 0.05)


def _oklab(color: RGB) -> tuple[float, float, float]:
    """Perceptual colour space, so "nearest hue" matches what the eye sees."""
    r, g, b = (_linear(c) for c in color)
    l = (0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b) ** (1 / 3)
    m = (0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b) ** (1 / 3)
    s = (0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b) ** (1 / 3)
    return (
        0.2104542553 * l + 0.7936177850 * m - 0.0040720468 * s,
        1.9779984951 * l - 2.4285922050 * m + 0.4505937099 * s,
        0.0259040371 * l + 0.7827717662 * m - 0.8086757660 * s,
    )


def _distance(a: RGB, b: RGB) -> float:
    la, aa, ba = _oklab(a)
    lb, ab, bb = _oklab(b)
    # Hue and chroma matter more than lightness: a darker green is still green.
    return 0.25 * (la - lb) ** 2 + (aa - ab) ** 2 + (ba - bb) ** 2


def pick(preferred: RGB, background: RGB, minimum: float = _TEXT) -> RGB:
    """The palette colour nearest ``preferred`` with at least ``minimum`` contrast."""
    readable = [c for c in _PALETTE if contrast_ratio(c, background) >= minimum]
    if not readable:  # a mid-grey background: take the strongest contrast there is
        return max((0, 0, 0), (255, 255, 255), key=lambda c: contrast_ratio(c, background))
    return min(readable, key=lambda c: _distance(c, preferred))


def _hex(color: RGB) -> str:
    return "#%02x%02x%02x" % color


def _blend(a: RGB, b: RGB, share: float) -> RGB:
    """The palette colour closest to ``a`` moved ``share`` of the way toward ``b``."""
    mixed = tuple(round(x + (y - x) * share) for x, y in zip(a, b))
    return min(
        _PALETTE,
        key=lambda c: sum((x - y) ** 2 for x, y in zip(c, mixed)),
    )


def style_rules(background: RGB) -> dict[str, str]:
    """prompt_toolkit style rules readable on ``background``."""
    dark = luminance(background) < 0.18
    ink: RGB = (255, 255, 255) if dark else (0, 0, 0)
    color = {name: _hex(pick(rgb, background)) for name, rgb in _ROLES.items()}

    # Popup surfaces sit a little off the background; text on them is picked
    # against the surface, not the terminal.
    menu = _blend(background, ink, 0.10)
    if menu == background:
        menu = _blend(background, ink, 0.20)
    current = pick((30, 110, 190), background, 3.0)
    on_menu = {name: _hex(pick(rgb, menu)) for name, rgb in _ROLES.items()}
    menu_text = _hex(pick(ink, menu, 7.0))
    current_text = _hex(pick((255, 255, 255), current))
    if contrast_ratio(pick((255, 255, 255), current), current) < _TEXT:
        current_text = "#000000"

    rules = {
        "prompt": f"fg:{color['green']} bold",
        "prompt-cont": f"fg:{color['dim']}",
        "prompt-label": f"fg:{color['yellow']} bold",
        "editor-pane": "",
        "transcript": "",
        "prompt-row": "",
        "completion-menu": f"bg:{_hex(menu)} {menu_text}",
        "completion-menu.completion": f"bg:{_hex(menu)} {menu_text}",
        "completion-menu.completion.current": f"noreverse bg:{_hex(current)} {current_text}",
        "completion-menu.meta.completion": f"bg:{_hex(menu)} {on_menu['dim']}",
        "completion-menu.meta.completion.current": f"bg:{_hex(current)} {current_text}",
        "scrollbar.background": f"bg:{_hex(menu)}",
        "scrollbar.button": f"bg:{_hex(pick((128, 128, 128), menu, 3.0))}",
        "completion-keyword": f"fg:{on_menu['blue']} bold",
        "completion-type": f"fg:{on_menu['yellow']}",
        "completion-function": f"fg:{on_menu['green']}",
        "completion-table": f"fg:{on_menu['orange']}",
        "completion-column": f"fg:{on_menu['purple']}",
        "completion-alias": f"fg:{on_menu['pink']}",
        "pygments.keyword": f"fg:{color['blue']} bold",
        "pygments.operator": "",
        "pygments.operator.word": f"fg:{color['blue']} bold",
        "pygments.name.builtin": f"fg:{color['cyan']}",
        "pygments.literal.string": f"fg:{color['green']}",
        "pygments.literal.number": f"fg:{color['magenta']}",
        "pygments.comment": f"fg:{color['dim']} italic",
        "out-dim": f"fg:{color['dim']}",
        "out-prose": "",
        "selected": "reverse",
        "out-heading": f"fg:{color['cyan']} bold",
        "out-label": f"fg:{color['cyan']}",
    }
    for name in ("green", "yellow", "red", "cyan", "blue", "magenta"):
        rules[f"out-{name}"] = f"fg:{color[name]}"
    return rules


# -- finding the background ---------------------------------------------------


def parse_background(value: str) -> RGB | None:
    """``light``, ``dark``, ``#rrggbb`` or an OSC ``rgb:RRRR/GGGG/BBBB`` reply."""
    text = value.strip().lower()
    if text == "dark":
        return DARK_DEFAULT
    if text == "light":
        return LIGHT_DEFAULT
    match = re.fullmatch(r"#([0-9a-f]{6})", text)
    if match:
        digits = match.group(1)
        return tuple(int(digits[i : i + 2], 16) for i in (0, 2, 4))  # type: ignore[return-value]
    match = re.search(r"rgb:([0-9a-f]{1,4})/([0-9a-f]{1,4})/([0-9a-f]{1,4})", text)
    if match:
        return tuple(  # type: ignore[return-value]
            round(int(part, 16) * 255 / (16 ** len(part) - 1)) for part in match.groups()
        )
    return None


def detect_background(*, query: bool = True) -> RGB:
    """The terminal's background colour; ``query`` allows talking to the console."""
    override = parse_background(os.environ.get("ORACLI_BACKGROUND", ""))
    if override:
        return override
    if query and sys.platform == "win32":
        found = _query_windows()
        if found is None and not os.environ.get("WT_SESSION"):
            found = _windows_console_table()
        if found:
            return found
    parts = os.environ.get("COLORFGBG", "").split(";")
    if parts[-1].isdigit():
        return LIGHT_DEFAULT if int(parts[-1]) in (7, 15) else DARK_DEFAULT
    return DARK_DEFAULT


def _query_windows(timeout: float = 0.3) -> RGB | None:
    """Send OSC 11 and read the reply.

    A device-attributes request follows it: every VT terminal answers that one,
    so we know when to stop and leave no reply behind to appear as typed text.
    """
    try:
        import ctypes
        import msvcrt
        from ctypes.wintypes import DWORD

        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            return None
        kernel = ctypes.windll.kernel32
        stdin, stdout = kernel.GetStdHandle(-10), kernel.GetStdHandle(-11)
        in_mode, out_mode = DWORD(), DWORD()
        if not kernel.GetConsoleMode(stdin, ctypes.byref(in_mode)):
            return None
        if not kernel.GetConsoleMode(stdout, ctypes.byref(out_mode)):
            return None
        # VT processing on output, or the query would be printed as text.
        if not kernel.SetConsoleMode(stdout, out_mode.value | 0x0004):
            return None
        try:
            if not kernel.SetConsoleMode(stdin, 0x0200):  # raw VT input
                return None
            sys.stdout.write("\x1b]11;?\x07\x1b[c")
            sys.stdout.flush()
            reply = ""
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if not msvcrt.kbhit():
                    time.sleep(0.005)
                    continue
                reply += msvcrt.getwch()
                if re.search(r"\x1b\[\?[0-9;]*c", reply):
                    break
            return parse_background(reply) if "rgb:" in reply.lower() else None
        finally:
            kernel.SetConsoleMode(stdin, in_mode.value)
            kernel.SetConsoleMode(stdout, out_mode.value)
    except (AttributeError, OSError, ImportError, ValueError):
        return None


def _windows_console_table() -> RGB | None:
    """The background from the legacy console's own colour table."""
    try:
        import ctypes
        from ctypes import wintypes

        class Info(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.ULONG),
                ("dwSize", wintypes._COORD),
                ("dwCursorPosition", wintypes._COORD),
                ("wAttributes", wintypes.WORD),
                ("srWindow", wintypes.SMALL_RECT),
                ("dwMaximumWindowSize", wintypes._COORD),
                ("wPopupAttributes", wintypes.WORD),
                ("bFullscreenSupported", wintypes.BOOL),
                ("ColorTable", wintypes.DWORD * 16),
            ]

        info = Info()
        info.cbSize = ctypes.sizeof(Info)
        kernel = ctypes.windll.kernel32
        if not kernel.GetConsoleScreenBufferInfoEx(kernel.GetStdHandle(-11), ctypes.byref(info)):
            return None
        value = info.ColorTable[(info.wAttributes >> 4) & 0x0F]  # 0x00BBGGRR
        return (value & 0xFF, (value >> 8) & 0xFF, (value >> 16) & 0xFF)
    except (AttributeError, OSError, ImportError):
        return None
