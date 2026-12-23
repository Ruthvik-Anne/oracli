"""SQL*Plus-style SET/SHOW session settings.

Defaults are tuned for a modern interactive terminal. They intentionally
differ from SQL*Plus in a few places (documented in the README): feedback is
shown from one row, substitution verification is off, and LINESIZE 0 means
"do not wrap table output".
"""

from __future__ import annotations

from dataclasses import dataclass, field

__all__ = [
    "Settings",
    "SettingsError",
    "apply_set",
    "apply_oracli_set",
    "show_setting",
    "SHOW_OPTIONS",
]


class SettingsError(ValueError):
    """Raised for an unknown SET option or bad SET value."""


def _on_off(value: str, option: str) -> bool:
    upper = value.upper()
    if upper in ("ON", "TRUE", "YES", "1"):
        return True
    if upper in ("OFF", "FALSE", "NO", "0"):
        return False
    raise SettingsError(f'Syntax error in SET {option}: expected ON or OFF, got "{value}"')


@dataclass
class Settings:
    serveroutput: bool = False
    echo: bool = False
    feedback: int = 1
    heading: bool = True
    pagesize: int = 14
    linesize: int = 0
    timing: bool = False
    verify: bool = False
    define: str | None = "&"
    autocommit: str = "OFF"  # OFF, ON, IMMEDIATE
    termout: bool = True
    trimout: bool = False
    trimspool: bool = False
    wrap: bool = True
    null_text: str = ""
    sqlblanklines: bool = True
    escape: bool = False
    # oracli extensions (not SQL*Plus options).
    autocorrect: bool = True
    autocomplete: bool = True
    extra: dict[str, str] = field(default_factory=dict)

    @property
    def automatic_commit(self) -> bool:
        return self.autocommit in ("ON", "IMMEDIATE")

    def feedback_visible(self, count: int) -> bool:
        """Whether row-count feedback (SELECT/DML) should be printed."""
        if self.feedback <= 0:
            return False
        if count == 0:
            return True
        return count >= self.feedback


_TOGGLES = {
    "SERVEROUTPUT": "serveroutput",
    "SERVEROUT": "serveroutput",
    "ECHO": "echo",
    "HEADING": "heading",
    "HEAD": "heading",
    "TIMING": "timing",
    "TIMI": "timing",
    "VERIFY": "verify",
    "VER": "verify",
    "TERMOUT": "termout",
    "TRIMOUT": "trimout",
    "TRIMSPOOL": "trimspool",
    "WRAP": "wrap",
    "SQLBLANKLINES": "sqlblanklines",
    "SQLBL": "sqlblanklines",
    "ESCAPE": "escape",
    "ESC": "escape",
}

# oracli-only options. They are set with ``$SET`` so plain ``SET`` stays SQL*Plus.
_ORACLI_TOGGLES = {
    "AUTOCORRECT": "autocorrect",
    "AUTOCORR": "autocorrect",
    "AUTOCOMPLETE": "autocomplete",
    "AUTOCOMP": "autocomplete",
}

SHOW_OPTIONS = (
    "serveroutput",
    "echo",
    "feedback",
    "heading",
    "pagesize",
    "linesize",
    "timing",
    "verify",
    "define",
    "autocommit",
    "termout",
    "trimout",
    "trimspool",
    "wrap",
    "null",
    "sqlblanklines",
    "escape",
)


def _int_value(value: str, option: str, *, minimum: int = 0) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise SettingsError(
            f'Syntax error in SET {option}: expected a number, got "{value}"'
        ) from exc
    if number < minimum:
        raise SettingsError(f"SET {option}: value must be at least {minimum}")
    return number


def _extract_quoted(argument: str) -> str:
    text = argument.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        return text[1:-1]
    return text


def apply_set(settings: Settings, argument: str) -> str | None:
    """Apply a ``SET`` command argument.

    Returns a one-line status when the command only *displays* an option
    (for example ``SET SERVEROUTPUT`` with no value), otherwise ``None``.
    """
    parts = argument.strip().split()
    if not parts:
        raise SettingsError("SET requires an option name (try HELP SET)")

    option = parts[0].upper()
    value = " ".join(parts[1:])

    if option in _ORACLI_TOGGLES:
        attr = _ORACLI_TOGGLES[option]
        raise SettingsError(
            f'SP2-0158: unknown SET option "{parts[0]}" '
            f"(oracli options use $SET, for example $SET {attr.upper()} OFF)"
        )

    # Options that display when no value is supplied.
    if option == "SERVEROUTPUT" or option == "SERVEROUT":
        if not value:
            return f"serveroutput {_yn(settings.serveroutput)}"
        tokens = value.upper().split()
        settings.serveroutput = _on_off(tokens[0], "SERVEROUTPUT")
        # Tolerate "SIZE n", "SIZE UNLIMITED" and "FORMAT WRAPPED|WORD_WRAPPED".
        return None

    if option in _TOGGLES:
        attr = _TOGGLES[option]
        if not value:
            return f"{attr} {_yn(getattr(settings, attr))}"
        setattr(settings, attr, _on_off(value, option))
        return None

    if option in ("FEEDBACK", "FEED"):
        if not value:
            return f"feedback {settings.feedback if settings.feedback else 'OFF'}"
        upper = value.upper()
        if upper == "ON":
            settings.feedback = 1
        elif upper == "OFF":
            settings.feedback = 0
        else:
            settings.feedback = _int_value(value, "FEEDBACK")
        return None

    if option in ("PAGESIZE", "PAGES", "PAGE"):
        if not value:
            return f"pagesize {settings.pagesize}"
        settings.pagesize = _int_value(value, "PAGESIZE")
        return None

    if option in ("LINESIZE", "LINES"):
        if not value:
            return f"linesize {settings.linesize}"
        settings.linesize = _int_value(value, "LINESIZE", minimum=1)
        return None

    if option in ("DEFINE", "DEF", "SCAN"):
        if not value:
            return f"define {_define_display(settings.define)}"
        upper = value.upper()
        if upper == "ON":
            settings.define = "&"
        elif upper == "OFF":
            settings.define = None
        else:
            char = _extract_quoted(value)
            if len(char) != 1:
                raise SettingsError(
                    "SET DEFINE expects ON, OFF, or a single substitution character"
                )
            settings.define = char
        return None

    if option == "AUTOCOMMIT" or option == "AUTO":
        if not value:
            return f"autocommit {settings.autocommit}"
        upper = value.upper()
        if upper in ("ON", "OFF", "IMMEDIATE"):
            settings.autocommit = upper
            return None
        raise SettingsError(
            f'Syntax error in SET AUTOCOMMIT: expected ON, OFF, or IMMEDIATE, got "{value}"'
        )

    if option == "NULL":
        if not parts[1:]:
            return f"null {_quote(settings.null_text)}"
        settings.null_text = _extract_quoted(value)
        return None

    raise SettingsError(f'SP2-0158: unknown SET option "{parts[0]}"')


def apply_oracli_set(settings: Settings, argument: str) -> str | None:
    """Apply ``$SET`` for the oracli-only options (AUTOCORRECT, AUTOCOMPLETE).

    With no value it returns a one-line status, like ``SET`` does for SQL*Plus.
    """
    parts = argument.strip().split()
    if not parts:
        raise SettingsError("$SET requires AUTOCORRECT or AUTOCOMPLETE (try $HELP SET)")
    option = parts[0].upper()
    attr = _ORACLI_TOGGLES.get(option)
    if attr is None:
        raise SettingsError(f'SP2-0158: unknown $SET option "{parts[0]}"')
    value = " ".join(parts[1:])
    if not value:
        return f"{attr} {_yn(getattr(settings, attr))}"
    setattr(settings, attr, _on_off(value, option))
    return None


def show_setting(settings: Settings, name: str) -> str:
    key = name.strip().upper()
    if key == "ALL":
        return "\n".join(show_setting(settings, name) for name in SHOW_OPTIONS)
    if key in ("SERVEROUTPUT", "SERVEROUT"):
        return f"serveroutput {_yn(settings.serveroutput)}"
    if key in _TOGGLES:
        return f"{_TOGGLES[key]} {_yn(getattr(settings, _TOGGLES[key]))}"
    if key in ("FEEDBACK", "FEED"):
        return f"feedback {settings.feedback if settings.feedback else 'OFF'}"
    if key in ("PAGESIZE", "PAGES"):
        return f"pagesize {settings.pagesize}"
    if key in ("LINESIZE", "LINES"):
        return f"linesize {settings.linesize}"
    if key in ("DEFINE", "DEF", "SCAN"):
        return f"define {_define_display(settings.define)}"
    if key in ("AUTOCOMMIT", "AUTO"):
        return f"autocommit {settings.autocommit}"
    if key == "NULL":
        return f"null {_quote(settings.null_text)}"
    raise SettingsError(f"SP2-0158: unknown SHOW option {name!r}")


def _yn(value: bool) -> str:
    return "ON" if value else "OFF"


def _define_display(value: str | None) -> str:
    if value is None:
        return "OFF"
    return "ON" if value == "&" else repr(value)


def _quote(value: str) -> str:
    return f'"{value}"'
