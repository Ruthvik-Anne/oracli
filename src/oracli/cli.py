"""Command-line entry point for oracli.

``oracli`` starts the full-screen terminal. ``oracli --script FILE`` runs a
SQL*Plus-style script headlessly and returns the script's exit code (or 1 if
the script cannot be opened). Connection arguments accept SQL*Plus logon
strings (``user/password@dsn``, ``/ as sysdba``, ``/nolog``) or explicit
``--user``/``--password``/``--dsn`` flags.
"""

from __future__ import annotations

import argparse
import getpass
import re
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Sequence

from oracli import __version__
from oracli.db import ExecutionError, activate_thick_mode, connect
from oracli.encountered_errors import EncounteredErrorStore, default_store_path
from oracli.engine import Engine
from oracli.error_catalog import ErrorCatalog
from oracli.history import SQLiteHistory, default_history_path
from oracli.knowledge import ErrorAdvisor
from oracli.model_store import ModelStore, default_model_path
from oracli.output import Transcript
from oracli.settings import Settings

__all__ = ["Logon", "build_parser", "main", "parse_logon"]

_PRIVILEGE_RE = re.compile(r"(?is)^(.*?)\s+as\s+(sysdba|sysoper)\s*$")


@dataclass(frozen=True)
class Logon:
    """Connection parameters for the initial session."""

    user: str | None = None
    password: str | None = None
    dsn: str | None = None
    privilege: str | None = None
    external: bool = False


# Used by a plain ``oracli`` (no logon, no flags): OS authentication as SYSDBA.
DEFAULT_LOGON = Logon(external=True, privilege="SYSDBA")


def _unquote(text: str) -> str:
    stripped = text.strip()
    if (
        len(stripped) >= 2
        and stripped[0] == stripped[-1]
        and stripped[0] in ("'", '"')
    ):
        return stripped[1:-1]
    return stripped


def parse_logon(text: str) -> Logon | None:
    """Parse a SQL*Plus-style logon string.

    Returns ``None`` for ``/nolog``. Raises ``ValueError`` for malformed
    strings. Passwords are kept verbatim (apart from matching quotes).
    """
    raw = text.strip()
    if not raw:
        raise ValueError("empty logon string")
    if raw.lower() in ("/nolog", "nolog"):
        return None

    privilege: str | None = None
    match = _PRIVILEGE_RE.match(raw)
    if match:
        raw = match.group(1).strip()
        privilege = match.group(2).upper()
        if not raw:
            raise ValueError("missing credentials before AS " + privilege)

    if raw == "/" or raw.startswith("/@"):
        tail = raw[1:].strip()
        if tail.startswith("@"):
            tail = tail[1:].strip()
        dsn = _unquote(tail) if tail else None
        return Logon(dsn=dsn, privilege=privilege, external=True)

    if "/" in raw:
        user_part, _, tail = raw.partition("/")
        user = _unquote(user_part)
        if not user:
            raise ValueError("missing user name in logon string")
        if "@" in tail:
            password_part, _, dsn_part = tail.rpartition("@")
            password = _unquote(password_part)
            dsn = _unquote(dsn_part) or None
        else:
            password = _unquote(tail)
            dsn = None
        return Logon(user=user, password=password, dsn=dsn, privilege=privilege)

    if "@" in raw:
        user_part, _, dsn_part = raw.partition("@")
        user = _unquote(user_part)
        if not user:
            raise ValueError("missing user name in logon string")
        return Logon(user=user, dsn=_unquote(dsn_part) or None, privilege=privilege)

    return Logon(user=_unquote(raw), privilege=privilege)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="oracli",
        description=(
            "SQL*Plus-style Oracle terminal with an inline SQL editor, "
            "completion and SQLite-backed error guidance."
        ),
    )
    parser.add_argument(
        "logon",
        nargs="?",
        metavar="LOGON",
        help=(
            "SQL*Plus-style logon: user/password@dsn, user@dsn, / as sysdba "
            "or /nolog. Omit to connect with OS authentication as SYSDBA "
            "(use /nolog to start disconnected)."
        ),
    )
    parser.add_argument(
        "--connect",
        dest="connect_option",
        metavar="LOGON",
        help="Same as the positional LOGON argument.",
    )
    parser.add_argument("-u", "--user", help="Database user name.")
    parser.add_argument(
        "-p",
        "--password",
        help="Database password (prompted for when omitted with --user).",
    )
    parser.add_argument("-d", "--dsn", help="Oracle connect string (TNS alias or EZConnect).")
    parser.add_argument(
        "-s",
        "--script",
        metavar="FILE",
        help="Run a SQL*Plus-style script non-interactively and exit.",
    )
    parser.add_argument(
        "--thick",
        action="store_true",
        help="Enable python-oracledb Thick mode before connecting.",
    )
    parser.add_argument(
        "--lib-dir",
        metavar="DIR",
        help="Oracle Client library directory for Thick mode (implies --thick).",
    )
    parser.add_argument(
        "--no-autocomplete",
        action="store_true",
        help="Start with inline completion disabled ($SET AUTOCOMPLETE ON re-enables it).",
    )
    parser.add_argument(
        "--no-autocorrect",
        action="store_true",
        help="Start with autocorrect/autocapitalize disabled ($SET AUTOCORRECT ON re-enables it).",
    )
    parser.add_argument(
        "--no-guidance",
        action="store_true",
        help="Hide plain-English error guidance (unknown errors are still recorded).",
    )
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"oracli {__version__}",
    )
    return parser


# -- helpers -----------------------------------------------------------------


def _build_settings(args: argparse.Namespace) -> Settings:
    settings = Settings()
    if args.no_autocorrect:
        settings.autocorrect = False
    if args.no_autocomplete:
        settings.autocomplete = False
    return settings


def _build_advisor() -> ErrorAdvisor:
    return ErrorAdvisor(ErrorCatalog(), EncounteredErrorStore(default_store_path()))


def _prompt_password(prompt: str) -> str | None:
    """Ask for a missing startup password; ``None`` on EOF/interrupt."""
    try:
        if sys.stdin.isatty():
            return getpass.getpass(prompt)
    except (EOFError, KeyboardInterrupt):
        return None
    try:
        sys.stderr.write(prompt)
        sys.stderr.flush()
        line = sys.stdin.readline()
    except (EOFError, KeyboardInterrupt):
        return None
    if line == "":
        return None
    return line.rstrip("\r\n")


def _stdin_prompter(prompt: str, *, hide: bool = False) -> str | None:
    """Prompter for headless scripts (``ACCEPT``, ``CONNECT``, ``&``)."""
    try:
        if hide and sys.stdin.isatty():
            return getpass.getpass(prompt)
        sys.stdout.write(prompt)
        sys.stdout.flush()
        line = sys.stdin.readline()
    except (EOFError, KeyboardInterrupt):
        return None
    if line == "":
        return None
    return line.rstrip("\r\n")


def _connect_logon(logon: Logon) -> object:
    password = logon.password
    if not logon.external and logon.user and password is None:
        password = _prompt_password(f"Enter password for {logon.user}: ")
        if password is None:
            raise ExecutionError("SP2-0546: User requested Interrupt or EOF detected.")
    return connect(
        logon.user,
        password,
        logon.dsn,
        privilege=logon.privilege,
        external=logon.external,
    )


def _resolve_logon(
    parser: argparse.ArgumentParser, args: argparse.Namespace
) -> Logon | None:
    if args.connect_option is not None and args.logon is not None:
        parser.error("give the logon string either positionally or with --connect, not both")
    logon_text = args.connect_option if args.connect_option is not None else args.logon
    flag_mode = any(value is not None for value in (args.user, args.password, args.dsn))
    if logon_text is not None and flag_mode:
        parser.error("use either a logon string or --user/--password/--dsn, not both")
    if flag_mode:
        if args.user is None:
            parser.error(
                "--user is required with --password/--dsn "
                "(use a logon string such as '/ as sysdba' for external authentication)"
            )
        return Logon(user=args.user, password=args.password, dsn=args.dsn)
    if logon_text is not None:
        try:
            return parse_logon(logon_text)
        except ValueError as exc:
            parser.error(str(exc))
    return None


def _run_script(args: argparse.Namespace, logon: Logon | None) -> int:
    script_display = str(args.script)
    script_path = Path(script_display).expanduser()
    if not script_path.is_file():
        print(f'SP2-0310: unable to open file "{script_display}"', file=sys.stderr)
        return 1

    settings = _build_settings(args)
    transcript = Transcript(plain=sys.stdout)
    db = None
    if logon is not None:
        try:
            db = _connect_logon(logon)
        except ExecutionError as exc:
            print(exc.raw_text or str(exc), file=sys.stderr)
            return 1

    engine = Engine(
        db,  # type: ignore[arg-type]
        settings=settings,
        transcript=transcript,
        history=None,
        advisor=_build_advisor(),
        prompter=_stdin_prompter,
        load_schema=False,
        show_guidance=not args.no_guidance,
    )
    try:
        request = engine.run_script_file(script_path)
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        return 130
    finally:
        engine.close()
    return int(request.code) if request is not None else 0


def _is_interactive_terminal() -> bool:
    try:
        return bool(sys.stdin.isatty() and sys.stdout.isatty())
    except (AttributeError, ValueError):
        return False


def _run_tui(args: argparse.Namespace, logon: Logon | None) -> int:
    if not _is_interactive_terminal():
        print(
            "oracli: interactive mode needs a terminal; "
            "use --script FILE for non-interactive runs.",
            file=sys.stderr,
        )
        return 2

    settings = _build_settings(args)
    startup_error: str | None = None
    if logon is not None and logon.user and not logon.external and logon.password is None:
        # Ask once, before the screen opens. The background lookup reuses this
        # password and must never prompt on its own thread.
        password = _prompt_password(f"Enter password for {logon.user}: ")
        if password is None:
            startup_error = "SP2-0546: User requested Interrupt or EOF detected."
            logon = None
        else:
            logon = replace(logon, password=password)
    db = None
    if logon is not None:
        try:
            db = _connect_logon(logon)
        except ExecutionError as exc:
            # Keep the TUI usable: the user can fix the connection with CONNECT.
            startup_error = exc.raw_text or str(exc)

    history = SQLiteHistory(default_history_path())
    transcript = Transcript()
    engine = Engine(
        db,  # type: ignore[arg-type]
        settings=settings,
        transcript=transcript,
        history=history,
        advisor=_build_advisor(),
        load_schema=True,
        show_guidance=not args.no_guidance,
        model_store=ModelStore(default_model_path()),
        model_seed=history.get_strings,
    )
    if db is not None:
        try:
            engine.refresh_schema(force=True)
        except Exception:
            pass

    # Imported lazily so --script runs never pay for the full-screen imports.
    from oracli.tui import OraCliTui

    tui = OraCliTui(engine, history=history, startup_error=startup_error)
    open_lookup = (lambda: _connect_logon(logon)) if logon is not None else None
    engine.enable_column_lookup(
        on_ready=tui.notify_lookup_ready, open_connection=open_lookup
    )
    return tui.run()


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    logon = _resolve_logon(parser, args)
    no_logon_given = (
        args.logon is None
        and args.connect_option is None
        and all(value is None for value in (args.user, args.password, args.dsn))
    )
    if logon is None and no_logon_given and args.script is None:
        logon = DEFAULT_LOGON

    if args.thick or args.lib_dir:
        try:
            activate_thick_mode(args.lib_dir)
        except ExecutionError as exc:
            print(
                f"oracli: cannot enable Thick mode: {exc.raw_text or exc}",
                file=sys.stderr,
            )
            return 1

    if args.script is not None:
        return _run_script(args, logon)
    return _run_tui(args, logon)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
