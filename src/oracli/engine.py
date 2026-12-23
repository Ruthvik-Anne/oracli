"""SQL*Plus-style command runner shared by the TUI and headless scripts.

The engine owns the session state: the database connection, SET options,
DEFINE variables, WHENEVER rules, the last SQL buffer and the script stack.
It only writes through :class:`oracli.output.Transcript`, so the same code path
feeds the full-screen TUI and plain script output.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
import sqlite3
from typing import Any, Callable, Sequence

from oracli.db import Database, ExecutionError, ExecutionResult, connect
from oracli.completion import extract_table_refs
from oracli.diagnose import diagnose, format_causes, rank
from oracli.error_guidance import ParsedError, parse_error
from oracli.history import SQLiteHistory, redact_statement
from oracli.knowledge import ErrorAdvisor
from oracli.model import MiniSqlModel
from oracli.output import Line, Transcript
from oracli.render import (
    STYLE_ERROR,
    STYLE_FEEDBACK,
    STYLE_GUIDANCE,
    STYLE_GUIDANCE_HEAD,
    STYLE_HEADER,
    STYLE_RULE,
    STYLE_TIMING,
    STYLE_WARNING,
    completion_feedback,
    dml_feedback,
    format_elapsed,
    query_feedback,
    render_describe,
    render_error_excerpt,
    render_error_header,
    render_table,
)
from oracli.lookup import VISIBLE_COLUMN_SQL, ColumnLookup
from oracli.model_store import ModelStore
from oracli.schema import (
    SchemaCache,
    SchemaSnapshot,
    load_schema_snapshot,
    load_table_columns,
    normalize_object_name,
)
from oracli.settings import (
    Settings,
    SettingsError,
    apply_oracli_set,
    apply_set,
    show_setting,
)
from oracli.sql_lex import strip_non_code
from oracli.sql_script import (
    IncompleteStatementError,
    PlusCommand,
    Slash,
    SqlStatement,
    UnknownCommand,
    iter_script,
    split_interactive,
    split_script,
)

__all__ = ["Engine", "ExitRequest", "WheneverRule", "HELP_TOPICS"]

_VAR_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_$#]*$")
_NUMBER_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")
_SQLCODE_RE = re.compile(r"(\d+)$")
_CANONICAL_HELP_KEY = str.maketrans({" ": "_", "-": "_"})


@dataclass(frozen=True)
class ExitRequest:
    """Set when EXIT or WHENEVER requests that the whole session end."""

    code: int = 0
    reason: str = "EXIT"


@dataclass(frozen=True)
class WheneverRule:
    """One WHENEVER SQLERROR / SQLOSERROR policy."""

    action: str = "CONTINUE"  # CONTINUE | EXIT
    exit_code: int | str = 1  # int, or "SQL.SQLCODE"
    transaction: str | None = None  # COMMIT | ROLLBACK | None


@dataclass(frozen=True)
class _AcceptToken:
    value: str
    start: int
    end: int
    quoted: bool = False


def _default_rule() -> WheneverRule:
    return WheneverRule()


# -- HELP topics -------------------------------------------------------------
HELP_TOPICS: dict[str, tuple[str, ...]] = {
    "SET": (
        "  SET <option> <value> changes a SQL*Plus-compatible session option.",
        "  Common options: SERVEROUTPUT ON, FEEDBACK ON|OFF|n, HEADING ON|OFF,",
        "    PAGESIZE n, LINESIZE n, TIMING ON, VERIFY ON, DEFINE ON|OFF|<char>,",
        "    ESCAPE ON, TERMOUT ON|OFF, TRIMOUT ON|OFF, TRIMSPOOL ON|OFF,",
        "    WRAP ON|OFF, SQLBLANKLINES ON|OFF, NULL '<text>',",
        "    AUTOCOMMIT ON|OFF|IMMEDIATE.",
        "  oracli additions use $SET: $SET AUTOCORRECT ON|OFF (typo correction while typing),",
        "    $SET AUTOCOMPLETE ON|OFF (inline suggestion dropdown).",
        "  SET <option> with no value displays the current value; SHOW shows it too.",
    ),
    "SHOW": (
        "  SHOW <option> displays a session option (SHOW ALL lists every option).",
        "  SHOW USER displays the connected database user.",
    ),
    "DEFINE": (
        "  DEFINE name = value   define a substitution variable (&name).",
        "  DEFINE name           show one variable.",
        "  DEFINE                list all user-defined variables.",
        "  Quote values containing spaces: DEFINE city = \"New York\".",
        "  A single &name prompts when undefined; &&name also remembers the answer.",
    ),
    "UNDEFINE": (
        "  UNDEFINE name [name ...] removes substitution variables.",
    ),
    "ACCEPT": (
        "  ACCEPT variable [NUMBER|CHAR|DATE] [FORMAT fmt] [DEFAULT value]",
        "         [PROMPT text | NOPROMPT] [HIDE]",
        "  Reads a value for a substitution variable. DEFAULT is used for an empty",
        "  answer; NUMBER/DATE values are validated; HIDE masks typed input.",
    ),
    "PROMPT": (
        "  PROMPT text writes text (after substitution) to the transcript/spool.",
    ),
    "SPOOL": (
        "  SPOOL filename [CREATE|REPLACE|APPEND]   start writing output to a file.",
        "  SPOOL OFF                               stop spooling.",
        "  SPOOL OUT                               stop spooling and close the file.",
        "  Error guidance is never written to a spool file.",
    ),
    "WHENEVER": (
        "  WHENEVER SQLERROR EXIT [SUCCESS|FAILURE|WARNING|n|SQL.SQLCODE]",
        "                    [COMMIT|ROLLBACK]",
        "  WHENEVER SQLERROR CONTINUE [COMMIT|ROLLBACK|NONE]",
        "  WHENEVER OSERROR  EXIT|CONTINUE ...   (same syntax for file OS errors)",
        "  Default for both is CONTINUE. Plain EXIT does not commit by default in",
        "  oracli; add COMMIT explicitly or use AUTOCOMMIT ON.",
    ),
    "DESC": (
        "  DESC[RIBE] object      list columns, Null? and data types.",
        "  Works for tables, views, private synonyms and readable PUBLIC synonyms.",
    ),
    "EXIT": (
        "  EXIT [SUCCESS|FAILURE|WARNING|n] [COMMIT|ROLLBACK]",
        "  Closes the session. Uncommitted work is rolled back unless COMMIT is",
        "  specified, AUTOCOMMIT is ON, or the work was already committed.",
        "  SUCCESS=0, FAILURE=1, WARNING=2; QUIT is an alias for EXIT.",
    ),
    "CONNECT": (
        "  CONNECT [user/password[@dsn] | /] [AS SYSDBA|SYSOPER]",
        "  CONNECT with no argument prompts for credentials.",
        "  '/' uses external (operating-system) authentication and needs Thick",
        "  mode with Oracle Client libraries (for example ORACLE_HOME).",
    ),
    "CLEAR": (
        "  CLEAR (full-screen terminal) clears the screen and shows the banner again.",
        "  Statement history and learned SQL statistics are kept.",
    ),
    "DISCONNECT": (
        "  DISCONNECT closes the current database connection and rolls back any",
        "  uncommitted transaction. You can reconnect later with CONNECT.",
    ),
    "EXECUTE": (
        "  EXEC[UTE] plsql_call   runs one PL/SQL call as an anonymous block,",
        "  for example: EXEC dbms_output.put_line('hello').",
    ),
    "START": (
        "  @file    run a script, resolving the path from the current directory.",
        "  @@file   run a script, resolving the path from the calling script's folder.",
        "  START file is an alias for @file. Nested scripts work; their individual",
        "  statements are not put into statement history.",
    ),
    "@": (
        "  @file    run a script from the current directory.",
        "  @@file   run a script relative to the calling script's folder.",
        "  START file is an alias for @file.",
    ),
    "@@": (
        "  @@file   run a script relative to the calling script's folder.",
        "  At the prompt it resolves like @file (from the current directory).",
    ),
    "HELP": (
        "  HELP                  this overview.",
        "  HELP <command>        help for a command (try $HELP KEYS for editor keys).",
        "  HELP <code>           full guidance for an error code (HELP ORA-00942).",
        "  HELP <keyword>        search error titles, causes and keywords.",
        "  $HELP PENDING         errors recorded locally and awaiting enrichment.",
    ),
    "PENDING": (
        "  $HELP PENDING lists newly encountered Oracle errors saved in the local",
        "  SQLite store for later enrichment. Export and import enhancements with",
        "  EncounteredErrorStore.export_json() / import_file() (no CLI command in v1).",
    ),
    "KEYS": (
        "Run",
        "  Enter            run the statement, or accept the highlighted suggestion",
        "  Shift+Enter      new line inside the statement",
        "  F5 / Ctrl+J      run, if your terminal captures Enter",
        "  Ctrl+C           cancel a running query; when idle, clear the input",
        "Suggestions",
        "  Ctrl+Space       show what you can type here",
        "  Tab / Shift+Tab  move through the list",
        "  Esc              close the list",
        "  Backspace        right after a typo correction, undo it",
        "History",
        "  Up / Down        move within the statement, then through earlier statements",
        "  F3               recall the last executed statement",
        "Screen",
        "  PgUp / PgDn      scroll back (the wheel works too)",
        "  Ctrl+Home / End  jump to the top or back to the prompt",
        "  Ctrl+L, clear    clear the screen; history is kept",
        "  Ctrl+D           quit when the input is empty",
    ),
}
HELP_TOPICS["KEYS"] = HELP_TOPICS["KEYS"]
HELP_TOPICS["KEYBOARD"] = HELP_TOPICS["KEYS"]
HELP_TOPICS["DESCRIBE"] = HELP_TOPICS["DESC"]
HELP_TOPICS["EXEC"] = HELP_TOPICS["EXECUTE"]
HELP_TOPICS["QUIT"] = HELP_TOPICS["EXIT"]
HELP_TOPICS["CONN"] = HELP_TOPICS["CONNECT"]
HELP_TOPICS["DISC"] = HELP_TOPICS["DISCONNECT"]
HELP_TOPICS["SPO"] = HELP_TOPICS["SPOOL"]
HELP_TOPICS["DEF"] = HELP_TOPICS["DEFINE"]
HELP_TOPICS["UNDEF"] = HELP_TOPICS["UNDEFINE"]
HELP_TOPICS["ACC"] = HELP_TOPICS["ACCEPT"]
HELP_TOPICS["PRO"] = HELP_TOPICS["PROMPT"]
HELP_TOPICS["WHENE"] = HELP_TOPICS["WHENEVER"]
HELP_TOPICS["HEL"] = HELP_TOPICS["HELP"]
HELP_TOPICS["STA"] = HELP_TOPICS["START"]

_OVERVIEW: tuple[str, ...] = (
    "oracli help",
    "  Type SQL or PL/SQL and press Enter. End with ; or / as in SQL*Plus.",
    "",
    "Database",
    "  CONNECT, DISCONNECT    log on or off",
    "  DESC table             list a table's columns",
    "  SET, SHOW              change or view session options",
    "  EXECUTE                run one PL/SQL call",
    "  EXIT                   leave oracli",
    "",
    "Scripts and variables",
    "  @file, @@file, START   run a script",
    "  SPOOL                  save output to a file",
    "  DEFINE, UNDEFINE       set or remove &variables",
    "  ACCEPT, PROMPT         ask for input, print text",
    "  WHENEVER               what to do when something fails",
    "",
    "oracli only",
    "  $HELP KEYS             editor keys",
    "  $SET                   AUTOCORRECT and AUTOCOMPLETE ON|OFF",
    "  $report                the last error explanation was wrong",
    "  $HELP PENDING          errors without an explanation yet",
    "",
    "More help",
    "  HELP <command>         how a command works",
    "  HELP <code>            every step for an error, e.g. HELP ORA-00942",
    "  HELP <keyword>         search the error catalog",
)

_ORACLI_HELP_TOPICS = frozenset({"KEYS", "KEYBOARD", "PENDING", "ERRORS", "ENCOUNTERED"})

_UNSUPPORTED_COMMANDS = {
    "COLUMN",
    "BREAK",
    "COMPUTE",
    "TTITLE",
    "BTITLE",
    "VARIABLE",
    "PRINT",
    "RUN",
    "LIST",
    "HOST",
    "PAUSE",
    "STORE",
    "SAVE",
    "GET",
    "EDIT",
}

_SCHEMA_TOUCHING_VERBS = {"GRANT", "REVOKE", "COMMENT", "RENAME", "ANALYZE", "FLASHBACK"}


class Engine:
    """Run SQL, PL/SQL and SQL*Plus-style commands for one session."""

    def __init__(
        self,
        db: Database | None = None,
        *,
        settings: Settings | None = None,
        transcript: Transcript | None = None,
        history: SQLiteHistory | None = None,
        advisor: ErrorAdvisor | None = None,
        model: MiniSqlModel | None = None,
        model_store: ModelStore | None = None,
        model_seed: Callable[[], Sequence[str]] | None = None,
        prompter: Callable[..., str | None] | None = None,
        connect_factory: Callable[..., Database] | None = None,
        load_schema: bool = False,
        schema_loader: Callable[[Any], SchemaSnapshot] = load_schema_snapshot,
        on_schema_changed: Callable[[], None] | None = None,
        show_guidance: bool = True,
        cwd: str | Path | None = None,
    ) -> None:
        self.db = db
        self.settings = settings or Settings()
        self.transcript = transcript or Transcript()
        self.history = history
        self.advisor = advisor
        self.model = model or MiniSqlModel()
        self.model_store = model_store
        self._model_save_warned = False

        def seed(target: MiniSqlModel) -> None:
            # Only the user's own history is learned here; the built-in seed
            # statements are already part of every model.
            for statement in (model_seed() if model_seed is not None else ()):
                target.learn(statement)

        if model_store is not None:
            model_store.attach(self.model, seed)
        else:
            seed(self.model)
        self.prompter = prompter
        self._connect_factory = connect_factory or connect
        self._lookup: ColumnLookup | None = None
        self._lookup_enabled = False
        self._lookup_ready: Callable[[], None] | None = None
        self._lookup_opener: Callable[[], Any] | None = None
        self.load_schema = bool(load_schema)
        self._schema_loader = schema_loader
        self._on_schema_changed = on_schema_changed
        self.show_guidance = bool(show_guidance)
        self.cwd = Path(cwd) if cwd is not None else Path.cwd()

        self.defines: dict[str, str] = {}
        self.schema_cache = SchemaCache()
        self._whenever: dict[str, WheneverRule] = {
            "SQLERROR": _default_rule(),
            "OSERROR": _default_rule(),
        }
        self._sql_buffer: str | None = None
        self._sql_buffer_plsql = False
        self._last_executed: str | None = None
        self._last_error: dict[str, Any] | None = None
        self._context_statement: str | None = None
        self._script_stack: list[Path] = []
        self._exit_request: ExitRequest | None = None
        self._apply_settings_to_runtime()

    # -- public state --------------------------------------------------------
    @property
    def exit_request(self) -> ExitRequest | None:
        return self._exit_request

    @property
    def exited(self) -> bool:
        return self._exit_request is not None

    @property
    def last_executed_statement(self) -> str | None:
        """The last SQL or PL/SQL text sent to Oracle (for F3 recall)."""
        return self._last_executed

    @property
    def last_sql_buffer(self) -> str | None:
        return self._sql_buffer

    @property
    def script_stack(self) -> tuple[Path, ...]:
        return tuple(self._script_stack)

    def get_schema(self) -> SchemaSnapshot:
        return self.schema_cache.get()

    def save_learning(self) -> None:
        """Write what the model learned (counts and ranker weights) to the store."""
        if self.model_store is None:
            self.model.drain_journal()
            return
        try:
            self.model_store.save(self.model.drain_journal())
            self.model_store.save_ranker(self.model.ranker.export_deltas())
        except (OSError, sqlite3.Error) as exc:
            # Learning is best effort: the session continues, and the user is told once.
            if not self._model_save_warned:
                self._model_save_warned = True
                self._emit(
                    f"oracli: could not save learned SQL statistics: {exc}",
                    STYLE_WARNING,
                )

    def ensure_table_columns(self, name: str) -> None:
        """Read one table's columns into the snapshot the first time they are needed.

        The connection is shared with statement execution, so callers must only
        use this while no statement is running (the full-screen app checks this).
        A failed read is remembered for the snapshot so it is not retried on
        every keystroke; a refresh clears it.
        """
        if not self.load_schema or self.db is None:
            return
        snapshot = self.schema_cache.snapshot
        if not snapshot.loaded:
            return
        key = normalize_object_name(name)
        if not key:
            return
        if self._lookup is not None:
            self.apply_lookup_results()
            self._request_catalog(snapshot)
            target = snapshot.synonyms.get(key, key)
            if target in snapshot.tables:
                if target not in snapshot.column_loaded:
                    self._lookup.request(snapshot, "columns", key)
            elif key not in snapshot.remote:
                self._lookup.request(snapshot, "columns", key)
            return
        target = snapshot.synonyms.get(key, key)
        if target in snapshot.tables:
            if target in snapshot.column_loaded:
                return
            columns = self._describe_columns(target)
            snapshot.set_columns(target, columns)
            if key != target and key in snapshot.tables:
                snapshot.set_columns(key, columns)
            return
        if key not in snapshot.remote:
            snapshot.add_remote(key, self._describe_columns(key))

    def column_is_visible(self, word: str) -> bool:
        """True when some table or view this user can see has a column with this name.

        One cached dictionary query per word. Callers must only use it while no
        statement is running.
        """
        if not self.load_schema or self.db is None:
            return False
        snapshot = self.schema_cache.snapshot
        key = normalize_object_name(word)
        if not key or not snapshot.loaded:
            return False
        if self._lookup is not None:
            self.apply_lookup_results()
            if snapshot.visible_columns is None:
                # Only until the one-off fetch lands: do not correct on a guess.
                self._request_catalog(snapshot)
                return True
            return key in snapshot.visible_columns
        if key in snapshot.column_lookup:
            return snapshot.column_lookup[key]
        if key not in snapshot.column_lookup:
            try:
                rows = self.db.query_rows(VISIBLE_COLUMN_SQL, [key])
                snapshot.column_lookup[key] = bool(rows)
            except Exception:
                snapshot.column_lookup[key] = False
        return snapshot.column_lookup[key]

    def _describe_columns(self, name: str) -> tuple:
        try:
            return load_table_columns(self.db, name)
        except Exception:
            return ()

    # -- background column lookup -----------------------------------------
    def enable_column_lookup(
        self,
        *,
        on_ready: Callable[[], None] | None = None,
        open_connection: Callable[[], Any] | None = None,
    ) -> None:
        """Answer column and visibility questions on a worker thread.

        ``open_connection`` opens a second connection for the worker, because the
        engine's connection is busy while statements run. ``on_ready`` runs on the
        worker thread whenever a result is queued; the UI then calls
        ``apply_lookup_results`` on its own thread.
        """
        self._lookup_enabled = True
        self._lookup_ready = on_ready
        if open_connection is not None:
            self._lookup_opener = open_connection
        if self.db is not None:
            self._start_column_lookup()

    def _start_column_lookup(self) -> None:
        self._stop_column_lookup()
        if not self._lookup_enabled or self._lookup_opener is None:
            return
        self._lookup = ColumnLookup(self._lookup_opener, on_ready=self._lookup_ready)
        snapshot = self.schema_cache.snapshot
        # Fetch catalog names now so the first typo can be judged.
        self._request_catalog(snapshot)

    def _request_catalog(self, snapshot: SchemaSnapshot) -> None:
        """One-off background fetches: every column name, and other users' objects."""
        if self._lookup is None or not snapshot.loaded:
            return
        if snapshot.visible_columns is None:
            self._lookup.request(snapshot, "all_columns", "*")
        if snapshot.foreign is None:
            self._lookup.request(snapshot, "all_objects", "*")

    def _stop_column_lookup(self) -> None:
        lookup, self._lookup = self._lookup, None
        if lookup is not None:
            lookup.close()

    def apply_lookup_results(self) -> bool:
        """Store finished background lookups in the snapshot. Call from the UI thread."""
        if self._lookup is None:
            return False
        changed = False
        current = self.schema_cache.snapshot
        for snapshot, kind, key, value in self._lookup.take_results():
            if snapshot is not current:
                continue
            changed = True
            if kind == "columns":
                self._store_columns(snapshot, key, value)
            elif kind == "all_columns":
                snapshot.visible_columns = frozenset(value)
            elif kind == "all_objects":
                snapshot.foreign = dict(value or {})
            else:
                snapshot.column_lookup[key] = bool(value)
        return changed

    @staticmethod
    def _store_columns(snapshot: SchemaSnapshot, key: str, columns: Any) -> None:
        if key in snapshot.tables or snapshot.synonyms.get(key) in snapshot.tables:
            target = snapshot.synonyms.get(key, key)
            snapshot.set_columns(target, columns)
            if key != target and key in snapshot.tables:
                snapshot.set_columns(key, columns)
        else:
            snapshot.add_remote(key, columns)

    def close(self) -> None:
        """Close any spool file and database connection (rolls back if needed)."""
        self._stop_column_lookup()
        self.transcript.close_spool()
        db, self.db = self.db, None
        if db is not None:
            try:
                db.close()
            except Exception:
                pass

    # -- settings / schema ---------------------------------------------------
    def _apply_settings_to_runtime(self) -> None:
        transcript = self.transcript
        transcript.width = int(self.settings.linesize or 0)
        transcript.show_terminal = bool(self.settings.termout)
        transcript.trim_output = bool(self.settings.trimout)
        if self.db is not None:
            try:
                self.db.set_autocommit(self.settings.automatic_commit)
            except Exception:
                pass

    def refresh_schema(self, *, force: bool = False) -> None:
        """Reload the completion snapshot when schema loading is enabled."""
        if not self.load_schema:
            return
        if self.db is None:
            self.schema_cache.update(SchemaSnapshot(owner="", loaded=False))
            self._notify_schema_changed()
            return
        if not force and not self.schema_cache.dirty:
            return
        try:
            snapshot = self._schema_loader(self.db)
        except Exception as exc:
            self.schema_cache.fail(str(exc))
        else:
            self.schema_cache.update(snapshot)
        self._notify_schema_changed()

    def _notify_schema_changed(self) -> None:
        callback = self._on_schema_changed
        if callback is not None:
            try:
                callback()
            except Exception:
                pass

    # -- output helpers ------------------------------------------------------
    def _emit(self, text: str = "", style: str | None = None, **kwargs: Any) -> None:
        self.transcript.emit(text, style, **kwargs)

    def _emit_lines(self, lines: Sequence[Line], **kwargs: Any) -> None:
        if lines:
            self.transcript.emit_lines(lines, **kwargs)

    # -- entry points --------------------------------------------------------
    def run_interactive(self, text: str, *, record_history: bool = True) -> ExitRequest | None:
        """Execute one whole editor submission (SQL, PL/SQL or commands).

        ``record_history`` is False for the full-screen TUI, where the editor
        buffer stores the accepted submission in history itself.
        """
        if self._exit_request is not None:
            return self._exit_request
        if not text or not text.strip():
            return None
        if record_history and self.history is not None:
            self.history.append_string(redact_statement(text))
        if _missing_terminator(text):
            self._report_plain_error(_MISSING_TERMINATOR, trigger=False)
            return self._exit_request
        for item in split_interactive(text):
            if self._exit_request is not None:
                break
            self._run_item(item, from_script=False)
        return self._exit_request

    def run_script_file(
        self, path: str | Path, *, relative_to: str | Path | None = None
    ) -> ExitRequest | None:
        """Run a script file; nested ``@``/``@@`` calls use the script stack."""
        display = str(path)
        file_path = Path(path).expanduser()
        if not file_path.is_absolute():
            base = Path(relative_to) if relative_to is not None else self.cwd
            file_path = base / file_path
        try:
            file_path = file_path.resolve()
            text = file_path.read_text(encoding="utf-8-sig")
        except (OSError, ValueError):
            self._report_os_error(f'SP2-0310: unable to open file "{display}"')
            return self._exit_request

        self._script_stack.append(file_path)
        try:
            self._run_script_text(text)
        finally:
            self._script_stack.pop()
        return self._exit_request

    def run_script_text(self, text: str, *, name: str = "<script>") -> ExitRequest | None:
        """Run script text that is not backed by a file on disk."""
        self._run_script_text(text)
        return self._exit_request

    def _run_script_text(self, text: str) -> None:
        iterator = iter_script(text)
        while self._exit_request is None:
            try:
                item = next(iterator)
            except StopIteration:
                break
            except IncompleteStatementError:
                # SQL*Plus does not execute an unterminated final statement
                # when reading a script file.
                break
            self._run_item(item, from_script=True)

    def _run_item(self, item: Any, *, from_script: bool) -> None:
        if self._exit_request is not None:
            return
        if from_script and self.settings.echo:
            self._echo_item(item)
        if isinstance(item, SqlStatement):
            self._execute_sql_item(item)
        elif isinstance(item, PlusCommand):
            self._execute_plus_command(item, from_script=from_script)
        elif isinstance(item, Slash):
            self._rerun_sql_buffer()
        elif isinstance(item, UnknownCommand):
            self._context_statement = item.raw
            try:
                self._report_plain_error(item.message)
            finally:
                self._context_statement = None

    def _echo_item(self, item: Any) -> None:
        if isinstance(item, SqlStatement):
            suffix = "/" if item.is_plsql else ";"
            self._emit(item.text + suffix, "dim")
        elif isinstance(item, PlusCommand):
            self._emit(item.raw, "dim")
        elif isinstance(item, Slash):
            self._emit("/", "dim")
        elif isinstance(item, UnknownCommand):
            self._emit(item.raw, "dim")

    # -- substitution --------------------------------------------------------
    def _ask(self, prompt: str, *, hide: bool = False) -> str | None:
        prompter = self.prompter
        if prompter is None:
            return None
        try:
            return prompter(prompt, hide=hide)
        except TypeError:
            # A simple one-argument test/caller callback is still supported.
            return prompter(prompt)

    def _substitute(self, text: str) -> tuple[str, bool] | None:
        prefix = self.settings.define
        if not prefix or not text:
            return text, False
        escape = bool(self.settings.escape)
        out: list[str] = []
        changed = False
        i = 0
        n = len(text)
        while i < n:
            ch = text[i]
            if escape and ch == "\\" and i + 1 < n and text[i + 1] == prefix:
                out.append(prefix)
                changed = True
                i += 2
                continue
            if ch != prefix:
                out.append(ch)
                i += 1
                continue
            j = i + 1
            sticky = False
            if j < n and text[j] == prefix:
                sticky = True
                j += 1
            start = j
            while j < n and (text[j].isalnum() or text[j] in "_$#"):
                j += 1
            if j == start:
                out.append(ch)
                i += 1
                continue
            name = text[start:j]
            if j < n and text[j] == ".":
                # A trailing period terminates the variable name and is removed.
                j += 1
            key = name.upper()
            if key in self.defines:
                value = self.defines[key]
            else:
                answer = self._ask(f"Enter value for {name}: ")
                if answer is None:
                    self._report_plain_error(
                        "SP2-0546: User requested Interrupt or EOF detected."
                    )
                    return None
                value = answer
                if sticky:
                    self.defines[key] = value
            out.append(value)
            changed = True
            i = j
        return "".join(out), changed

    def _emit_verify(self, original: str, expanded: str) -> None:
        if original == expanded:
            return
        old_lines = original.split("\n")
        new_lines = expanded.split("\n")
        lines: list[Line] = []
        for index in range(max(len(old_lines), len(new_lines))):
            old = old_lines[index] if index < len(old_lines) else ""
            new = new_lines[index] if index < len(new_lines) else ""
            if old == new:
                continue
            lines.append((f"old {index + 1:>3}: {old}", "dim"))
            lines.append((f"new {index + 1:>3}: {new}", "dim"))
        self._emit_lines(lines)

    # -- SQL execution -------------------------------------------------------
    def _execute_sql_item(
        self, statement: SqlStatement, *, update_buffer: bool = True
    ) -> None:
        if self.db is None:
            self._report_not_connected()
            return
        original = statement.text
        substituted = self._substitute(original)
        if substituted is None:
            return
        expanded, changed = substituted
        if update_buffer:
            self._sql_buffer = original
            self._sql_buffer_plsql = bool(statement.is_plsql)
        if changed and self.settings.verify:
            self._emit_verify(original, expanded)
        self._last_executed = expanded

        try:
            result = self.db.execute(
                expanded,
                is_plsql=bool(statement.is_plsql),
                server_output=bool(self.settings.serveroutput),
            )
        except ExecutionError as exc:
            self._report_execution_error(exc, statement=expanded)
            return
        except Exception as exc:  # defensive: keep the session alive
            self._report_execution_error(ExecutionError(str(exc)), statement=expanded)
            return

        self.model.learn(expanded, self.get_schema())
        self.save_learning()

        if self.db is not None and self.settings.automatic_commit and result.kind != "txn":
            try:
                self.db.commit()
            except Exception as exc:
                raw = exc.raw_text if isinstance(exc, ExecutionError) else str(exc)
                self._report_with_raw(raw)
                return

        self._render_result(result)
        if self.settings.timing:
            self._emit(format_elapsed(result.elapsed), STYLE_TIMING)

        if self.load_schema and self._result_may_change_schema(result, expanded):
            self.schema_cache.mark_dirty()
            self.refresh_schema()

    @staticmethod
    def _result_may_change_schema(result: ExecutionResult, statement: str) -> bool:
        if result.kind in ("ddl", "plsql"):
            return True
        if result.verb in _SCHEMA_TOUCHING_VERBS:
            return True
        return False

    def _rerun_sql_buffer(self) -> None:
        if not self._sql_buffer:
            self._report_plain_error("SP2-0107: Nothing to run.")
            return
        self._execute_sql_item(
            SqlStatement(
                self._sql_buffer, line=1, is_plsql=self._sql_buffer_plsql
            ),
            update_buffer=True,
        )

    def _render_dbms_output(self, lines: Sequence[str]) -> None:
        for line in lines:
            self._emit(line)

    def _render_result(self, result: ExecutionResult) -> None:
        settings = self.settings
        if result.kind == "query":
            lines = render_table(
                result.columns,
                result.rows,
                heading=settings.heading,
                pagesize=settings.pagesize,
                null_text=settings.null_text,
                max_width=self.transcript.viewport_width(),
                continuous=self.transcript.continuous_tables,
            )
            if lines:
                self._emit_lines(lines)
            self._render_dbms_output(result.dbms_output)
            feedback = query_feedback(len(result.rows), settings)
            if feedback:
                if lines:
                    self._emit("")
                self._emit(feedback, STYLE_FEEDBACK)
        else:
            self._render_dbms_output(result.dbms_output)
            feedback = None
            if result.kind == "dml":
                feedback = dml_feedback(result.verb, result.rowcount, settings)
                # SQL*Plus prints a blank line before "N rows merged." style
                # feedback for MERGE; keep feedback adjacent otherwise.
            else:
                feedback = completion_feedback(result.feedback_text, settings)
            if feedback:
                self._emit(feedback, STYLE_FEEDBACK)
            for warning in result.warnings:
                if warning and (not feedback or warning not in feedback):
                    self._emit(warning, STYLE_WARNING)

    # -- errors / WHENEVER ---------------------------------------------------
    def _report_not_connected(self) -> None:
        self._report_plain_error("SP2-0640: Not connected")

    def _emit_error_block(
        self,
        parsed: ParsedError,
        *,
        statement: str | None = None,
        include_header: bool | None = None,
        raw_override: str | None = None,
    ) -> None:
        raw = parsed.raw_text if raw_override is None else raw_override
        if include_header is None:
            include_header = any(
                code.startswith(("ORA-", "PLS-")) for code in parsed.codes
            )
        lines: list[Line] = []
        if statement and parsed.line_number is not None:
            excerpt = render_error_excerpt(
                statement, parsed.line_number, parsed.column_number
            )
            if excerpt:
                lines.append(("", None))
                lines.extend((line, None) for line in excerpt)
        if include_header:
            lines.append(
                (
                    render_error_header(parsed.line_number, parsed.column_number),
                    STYLE_ERROR,
                )
            )
        for text in (raw or "").split("\n"):
            lines.append((text, STYLE_ERROR))
        self._emit_lines(lines)

    def _emit_guidance(self, parsed: ParsedError, *, statement: str | None = None) -> None:
        if self.advisor is None:
            return
        guidance = self.advisor.guidance(
            parsed, statement=statement, full=False, record=True
        )
        guidance = self._add_context(parsed, statement, guidance)
        if guidance and self.show_guidance:
            self._emit("", spool=False)
            self.transcript.emit_lines(
                [(line, _guidance_style(line)) for line in guidance], spool=False
            )

    def _add_context(
        self, parsed: ParsedError, statement: str | None, guidance: list[str]
    ) -> list[str]:
        """Put statement-specific causes before the general explanation and remember
        the error for ``$report``."""
        codes = [c for c in parsed.distinct_codes() if c != "ORA-06550"] or list(
            parsed.distinct_codes()
        )
        if not codes:
            return guidance
        code = codes[0]
        statement = statement or self._context_statement
        store = self.advisor.store if self.advisor is not None else None
        try:
            reports = store.report_counts() if store is not None else {}
        except sqlite3.Error:
            reports = {}
        try:
            self._load_statement_columns(statement or "")
            causes = rank(
                code,
                diagnose(code, parsed.raw_text, statement or "", self.get_schema()),
                reports,
            )[:2]
        except Exception:
            causes = []  # A diagnosis bug must never hide the Oracle error.
        lines = format_causes(causes)
        keys = [cause.key for cause in causes]
        if guidance:
            keys.append("catalog")
            if reports.get((code, "catalog")):
                lines.append("  (You reported the general explanation below before; it may not fit.)")
        full = lines + ([""] if lines and guidance else []) + guidance
        self._last_error = {
            "code": code,
            "keys": keys,
            "message": parsed.raw_text,
            "statement": redact_statement(statement) if statement else None,
            "guidance": "\n".join(full),
            "reported": False,
        }
        return full

    def _load_statement_columns(self, statement: str) -> None:
        """Describe the statement's tables now, so column advice has their names.

        Runs where the statement ran, on the engine connection, after it failed.
        """
        if not self.load_schema or self.db is None:
            return
        snapshot = self.schema_cache.snapshot
        for ref in extract_table_refs(statement):
            table = snapshot.resolve(ref.name)
            key = normalize_object_name(ref.name)
            if table is not None and (table.columns or table.name in snapshot.column_loaded):
                continue
            columns = self._describe_columns(table.name if table else key)
            if table is not None:
                snapshot.set_columns(table.name, columns)
            elif columns:
                snapshot.add_remote(key, columns)

    def _handle_report(self) -> None:
        last = self._last_error
        store = self.advisor.store if self.advisor is not None else None
        if last is None:
            self._emit("No error to report yet.")
        elif store is None:
            self._emit("No local error store is configured, so nothing was recorded.", STYLE_WARNING)
        elif last["reported"]:
            self._emit(f"{last['code']} was already reported.")
        else:
            try:
                store.add_report(
                    last["code"],
                    last["keys"],
                    message=last["message"],
                    statement=last["statement"],
                    guidance=last["guidance"],
                )
            except sqlite3.Error as exc:
                self._emit(f"oracli: could not save the report: {exc}", STYLE_WARNING)
                return
            last["reported"] = True
            self._emit(
                f"Reported the explanation for {last['code']} as wrong. "
                "It will be ranked lower next time."
            )

    def _report_execution_error(self, exc: ExecutionError, *, statement: str) -> None:
        parsed = parse_error(exc.raw_text, statement=statement, offset=exc.offset)
        if parsed.line_number is None and statement:
            # python-oracledb does not expose a cursor offset for execution
            # errors. SQL*Plus still heads such errors with the statement's
            # first line, so keep that familiar presentation.
            parsed = replace(parsed, line_number=1)
        self._emit_error_block(parsed, statement=statement, include_header=True)
        self._emit_guidance(parsed, statement=statement)
        self._handle_whenever("SQLERROR", sqlcode=_sqlcode_number(parsed))

    def _report_with_raw(
        self,
        raw: str,
        *,
        statement: str | None = None,
        offset: int | None = None,
        trigger_kind: str | None = "SQLERROR",
        trigger: bool = True,
    ) -> None:
        parsed = parse_error(raw, statement=statement, offset=offset)
        self._emit_error_block(parsed, statement=statement)
        self._emit_guidance(parsed, statement=statement)
        if trigger and trigger_kind:
            self._handle_whenever(trigger_kind, sqlcode=_sqlcode_number(parsed))

    def _report_plain_error(self, raw: str, *, trigger: bool = True) -> None:
        self._report_with_raw(raw, trigger_kind="SQLERROR", trigger=trigger)

    def _report_command_error(self, message: str, *, trigger: bool = True) -> None:
        # SQL*Plus command syntax problems (SP2 codes) are shown without the
        # "ERROR:" heading, exactly like SP2 messages from SQL*Plus itself.
        self._report_with_raw(message, trigger_kind="SQLERROR", trigger=trigger)

    def _report_os_error(self, message: str) -> None:
        self._report_with_raw(message, trigger_kind="OSERROR", trigger=True)

    def _handle_whenever(self, kind: str, *, sqlcode: int | None = None) -> bool:
        rule = self._whenever.get(kind, _default_rule())
        if rule.transaction == "COMMIT":
            self._commit_for_whenever()
        elif rule.transaction == "ROLLBACK":
            self._rollback_for_whenever()
        if rule.action != "EXIT":
            return False
        if rule.exit_code == "SQL.SQLCODE":
            code = abs(int(sqlcode)) if sqlcode else 1
        else:
            code = int(rule.exit_code)
        self._exit_request = ExitRequest(
            code=code, reason=f"WHENEVER {kind} EXIT"
        )
        return True

    def _commit_for_whenever(self) -> None:
        if self.db is None:
            return
        try:
            self.db.commit()
        except Exception:
            pass

    def _rollback_for_whenever(self) -> None:
        if self.db is None:
            return
        try:
            self.db.rollback()
        except Exception:
            pass

    # -- SQL*Plus commands ---------------------------------------------------
    def _execute_plus_command(self, command: PlusCommand, *, from_script: bool) -> None:
        name = command.name
        if name in _UNSUPPORTED_COMMANDS:
            self._emit(
                f"{name} is a SQL*Plus command that oracli does not support yet.",
                STYLE_WARNING,
            )
            return

        substituted = self._substitute(command.argument)
        if substituted is None:
            return
        argument, _changed = substituted
        argument = argument.strip()

        handlers: dict[str, Callable[[str, bool], None]] = {
            "SET": lambda arg, _script: self._handle_set(arg),
            "SHOW": lambda arg, _script: self._handle_show(arg),
            "DEFINE": lambda arg, _script: self._handle_define(arg),
            "UNDEFINE": lambda arg, _script: self._handle_undefine(arg),
            "ACCEPT": lambda arg, _script: self._handle_accept(arg),
            "PROMPT": lambda arg, _script: self._handle_prompt(arg),
            "SPOOL": lambda arg, _script: self._handle_spool(arg),
            "WHENEVER": lambda arg, _script: self._handle_whenever_command(arg),
            "DESCRIBE": lambda arg, _script: self._handle_describe(arg),
            "EXIT": lambda arg, _script: self._handle_exit(arg),
            "CONNECT": lambda arg, _script: self._handle_connect(arg),
            "DISCONNECT": lambda arg, _script: self._handle_disconnect(),
            "EXECUTE": lambda arg, _script: self._handle_execute(arg),
            "HELP": lambda arg, _script: self._handle_help(arg),
            "$SET": lambda arg, _script: self._handle_oracli_set(arg),
            "CLEAR": lambda arg, _script: None,
            "$REPORT": lambda arg, _script: self._handle_report(),
            "$HELP": lambda arg, _script: self._handle_help(arg, oracli=True),
            "START": lambda arg, _script: self._handle_at(arg, double=False),
            "@": lambda arg, _script: self._handle_at(arg, double=False),
            "@@": lambda arg, _script: self._handle_at(arg, double=True),
        }
        handler = handlers.get(name)
        if handler is None:
            self._report_plain_error(f'SP2-0734: unknown command beginning "{name}"')
            return
        handler(argument, from_script)

    # -- SET / SHOW ----------------------------------------------------------
    def _handle_set(self, argument: str) -> None:
        try:
            status = apply_set(self.settings, argument)
        except SettingsError as exc:
            self._report_command_error(str(exc))
            return
        self._apply_settings_to_runtime()
        if status:
            self._emit(status)

    def _handle_oracli_set(self, argument: str) -> None:
        try:
            status = apply_oracli_set(self.settings, argument)
        except SettingsError as exc:
            self._report_command_error(str(exc))
            return
        if status:
            self._emit(status)

    def _handle_show(self, argument: str) -> None:
        if not argument:
            self._report_command_error("SP2-0158: SHOW requires an option (try SHOW ALL)")
            return
        upper = argument.upper()
        if upper == "USER":
            if self.db is None:
                self._emit('USER is ""')
            else:
                self._emit(f'USER is "{self.db.username}"')
            return
        try:
            status = show_setting(self.settings, argument)
        except SettingsError as exc:
            self._report_command_error(str(exc))
            return
        self._emit(status)

    # -- DEFINE / UNDEFINE ---------------------------------------------------
    def _handle_define(self, argument: str) -> None:
        text = argument.strip()
        if not text:
            for name in sorted(self.defines):
                self._emit(f'DEFINE {name:<12} = "{self.defines[name]}" (CHAR)')
            return
        name_part, equals, value_part = text.partition("=")
        name = name_part.strip().split()[0] if name_part.strip() else ""
        if not name or not _VAR_NAME_RE.match(name):
            shown = name.lower() if name else ""
            self._report_command_error(
                f"SP2-0135: symbol {shown} is UNDEFINED", trigger=False
            )
            return
        key = name.upper()
        if not equals:
            if key in self.defines:
                self._emit(f'DEFINE {key:<12} = "{self.defines[key]}" (CHAR)')
            else:
                self._report_command_error(
                    f"SP2-0135: symbol {name.lower()} is UNDEFINED", trigger=False
                )
            return
        raw_value = value_part.strip()
        if not raw_value:
            self._report_command_error(
                "SP2-0137: DEFINE requires a value following equal sign",
                trigger=False,
            )
            return
        if (
            len(raw_value) >= 2
            and raw_value[0] == raw_value[-1]
            and raw_value[0] in ("'", '"')
        ):
            value = raw_value[1:-1]
        else:
            value = raw_value.split()[0]
        self.defines[key] = value

    def _handle_undefine(self, argument: str) -> None:
        names = argument.split()
        if not names:
            self._report_command_error(
                "SP2-0135: symbol  is UNDEFINED", trigger=False
            )
            return
        for raw_name in names:
            key = raw_name.upper()
            if key in self.defines:
                del self.defines[key]
            else:
                self._report_command_error(
                    f"SP2-0135: symbol {raw_name.lower()} is UNDEFINED",
                    trigger=False,
                )

    # -- ACCEPT / PROMPT -----------------------------------------------------
    def _handle_accept(self, argument: str) -> None:
        tokens = _tokenize_accept(argument)
        if not tokens:
            self._report_command_error(
                "SP2-0004: ACCEPT requires a variable name"
            )
            return
        variable = tokens[0].value
        if not _VAR_NAME_RE.match(variable):
            self._report_command_error(
                f"SP2-0004: Unable to process ACCEPT variable {variable!r}"
            )
            return

        data_type = "CHAR"
        default: str | None = None
        prompt_text: str | None = None
        noprompt = False
        hide = False
        index = 1
        while index < len(tokens):
            token = tokens[index]
            key = token.value.upper()
            if key == "PROMPT":
                raw_prompt = argument[token.end :].strip()
                prompt_text = _strip_matching_quotes(raw_prompt)
                index = len(tokens)
            elif key == "NOPROMPT":
                noprompt = True
                index += 1
            elif key == "HIDE":
                hide = True
                index += 1
            elif key in ("DEFAULT", "DEF"):
                if index + 1 >= len(tokens):
                    self._report_command_error(
                        "SP2-0004: ACCEPT DEFAULT requires a value"
                    )
                    return
                default = tokens[index + 1].value
                index += 2
            elif key == "FORMAT":
                if index + 1 >= len(tokens):
                    self._report_command_error(
                        "SP2-0004: ACCEPT FORMAT requires a value"
                    )
                    return
                index += 2
            elif key in ("NUMBER", "NUM"):
                data_type = "NUMBER"
                index += 1
            elif key == "CHAR":
                data_type = "CHAR"
                index += 1
            elif key == "DATE":
                data_type = "DATE"
                index += 1
            elif key in ("BINARY_FLOAT", "BINARY_DOUBLE"):
                data_type = key
                index += 1
            else:
                self._report_command_error(
                    f"SP2-0004: Unable to process ACCEPT option {token.value!r}"
                )
                return

        label = "" if (noprompt or prompt_text is None) else prompt_text
        answer = self._ask(label, hide=hide)
        if answer is None:
            self._report_plain_error(
                "SP2-0546: User requested Interrupt or EOF detected."
            )
            return
        value = answer.strip()
        if not value and default is not None:
            value = default
        error = _validate_accept_value(data_type, value)
        if error is not None:
            self._report_command_error(error)
            return
        self.defines[variable.upper()] = value

    def _handle_prompt(self, argument: str) -> None:
        self._emit(argument)

    # -- SPOOL ---------------------------------------------------------------
    def _handle_spool(self, argument: str) -> None:
        text = argument.strip()
        if not text:
            if self.transcript.spool is not None:
                self._emit(f"spooling to {self.transcript.spool_name}")
            else:
                self._emit("not spooling currently")
            return
        upper = text.upper()
        if upper == "OFF":
            if self.transcript.spool is None:
                self._emit("not spooling currently")
                return
            self.transcript.close_spool()
            return
        if upper == "OUT":
            if self.transcript.spool is None:
                self._emit("not spooling currently")
                return
            name = self.transcript.spool_name or ""
            self.transcript.close_spool()
            self._emit(f"Spooled output written to {name}", "dim")
            return

        filename = text
        mode = "w"
        match = re.match(
            r"(?is)^(.*?)\s+(CREATE|REPLACE|APPEND)\s*$", text
        )
        if match and match.group(1).strip():
            filename = match.group(1).strip()
            mode = "a" if match.group(2).upper() == "APPEND" else "w"
        filename = _strip_matching_quotes(filename)
        if not filename:
            self._report_os_error("SP2-0556: Invalid file name.")
            return
        path = Path(filename).expanduser()
        if not path.is_absolute():
            path = self.cwd / path
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            handle = open(path, mode, encoding="utf-8", newline="\n")
        except OSError:
            self._report_os_error("SP2-0332: Cannot create spool file.")
            return
        self.transcript.open_spool(handle, str(path))

    # -- WHENEVER ------------------------------------------------------------
    def _handle_whenever_command(self, argument: str) -> None:
        parts = argument.split()
        if not parts:
            self._report_command_error(
                "SP2-0042: WHENEVER requires SQLERROR or OSERROR"
            )
            return
        kind = parts[0].upper()
        if kind not in ("SQLERROR", "OSERROR"):
            self._report_command_error(
                f"SP2-0042: unknown WHENEVER option {parts[0]!r}"
            )
            return
        if len(parts) < 2:
            self._report_command_error(
                f"SP2-0042: WHENEVER {kind} requires EXIT or CONTINUE"
            )
            return
        action = parts[1].upper()
        if action == "CONTINUE":
            transaction: str | None = None
            for token in parts[2:]:
                upper = token.upper()
                if upper in ("COMMIT", "ROLLBACK"):
                    transaction = upper
                elif upper == "NONE":
                    transaction = None
                else:
                    self._report_command_error(
                        f"SP2-0042: unknown WHENEVER {kind} option {token!r}"
                    )
                    return
            self._whenever[kind] = WheneverRule("CONTINUE", 0, transaction)
            return
        if action == "EXIT":
            exit_code: int | str = 1
            transaction = None
            for token in parts[2:]:
                upper = token.upper()
                if upper == "SUCCESS":
                    exit_code = 0
                elif upper == "FAILURE":
                    exit_code = 1
                elif upper == "WARNING":
                    exit_code = 2
                elif upper == "COMMIT":
                    transaction = "COMMIT"
                elif upper == "ROLLBACK":
                    transaction = "ROLLBACK"
                elif upper == "SQL.SQLCODE":
                    exit_code = "SQL.SQLCODE"
                elif re.fullmatch(r"-?\d+", token):
                    exit_code = int(token)
                else:
                    self._report_command_error(
                        f"SP2-0042: unknown WHENEVER {kind} option {token!r}"
                    )
                    return
            self._whenever[kind] = WheneverRule("EXIT", exit_code, transaction)
            return
        self._report_command_error(
            f"SP2-0042: unknown WHENEVER action {parts[1]!r}"
        )

    # -- DESC ----------------------------------------------------------------
    def _handle_describe(self, argument: str) -> None:
        name = _strip_matching_quotes(argument.strip())
        if not name:
            self._report_command_error("SP2-0171: Object name is missing")
            return
        if self.db is None:
            self._report_not_connected()
            return
        try:
            rows = self.db.describe(name)
        except ExecutionError as exc:
            self._report_with_raw(exc.raw_text)
            return
        except Exception as exc:
            self._report_with_raw(str(exc))
            return
        if not rows:
            self._report_with_raw(f"ORA-04043: object {name} does not exist")
            return
        self._emit_lines(render_describe(rows))

    # -- EXIT ----------------------------------------------------------------
    def _handle_exit(self, argument: str) -> None:
        parts = argument.split()
        code = 0
        transaction: str | None = None
        for token in parts:
            upper = token.upper()
            if upper == "SUCCESS":
                code = 0
            elif upper == "FAILURE":
                code = 1
            elif upper == "WARNING":
                code = 2
            elif upper == "COMMIT":
                transaction = "COMMIT"
            elif upper == "ROLLBACK":
                transaction = "ROLLBACK"
            elif re.fullmatch(r"-?\d+", token):
                code = int(token)
            else:
                self._report_command_error(
                    f"SP2-0042: unknown EXIT option {token!r}"
                )
                return
        if transaction == "COMMIT":
            if self.db is not None:
                try:
                    self.db.commit()
                except Exception as exc:
                    self._report_with_raw(str(exc))
                    return
        elif transaction == "ROLLBACK":
            if self.db is not None:
                try:
                    self.db.rollback()
                except Exception:
                    pass
        self._exit_request = ExitRequest(code=code, reason="EXIT")

    # -- CONNECT / DISCONNECT ------------------------------------------------
    def _handle_connect(self, argument: str) -> None:
        text = argument.strip()
        privilege: str | None = None
        privilege_match = re.match(
            r"(?is)^(.*?)\s+as\s+(sysdba|sysoper)\s*$", text
        )
        if privilege_match:
            text = privilege_match.group(1).strip()
            privilege = privilege_match.group(2).upper()

        credential = text
        if not credential:
            answer = self._ask("Enter user-name: ")
            if answer is None:
                self._report_plain_error(
                    "SP2-0546: User requested Interrupt or EOF detected."
                )
                return
            credential = answer.strip()
            if not credential:
                self._report_plain_error(
                    "SP2-0546: User requested Interrupt or EOF detected."
                )
                return

        external = False
        username: str | None = None
        password: str | None = None
        dsn: str | None = None

        if credential == "/" or credential.startswith("/"):
            external = True
            tail = credential[1:].strip()
            if tail.startswith("@"):
                tail = tail[1:].strip()
            dsn = _unquote(tail) if tail else None
        else:
            if "/" in credential:
                user_part, _, tail = credential.partition("/")
                username = _unquote(user_part.strip()) or None
                if "@" in tail:
                    password_part, _, dsn_part = tail.rpartition("@")
                    password = _unquote(password_part)
                    dsn = _unquote(dsn_part.strip()) or None
                else:
                    password = _unquote(tail)
            elif "@" in credential:
                user_part, _, dsn_part = credential.partition("@")
                username = _unquote(user_part.strip()) or None
                dsn = _unquote(dsn_part.strip()) or None
            else:
                username = _unquote(credential) or None

            if not username:
                self._report_plain_error("ORA-01017: invalid username/password; logon denied")
                return
            if password is None:
                answer = self._ask("Enter password: ", hide=True)
                if answer is None:
                    self._report_plain_error(
                        "SP2-0546: User requested Interrupt or EOF detected."
                    )
                    return
                password = answer

        try:
            new_db = self._connect_factory(
                username,
                password,
                dsn,
                privilege=privilege,
                external=external,
            )
        except ExecutionError as exc:
            self._report_with_raw(exc.raw_text)
            return
        except Exception as exc:
            self._report_with_raw(str(exc))
            return

        old_db, self.db = self.db, new_db
        self._sql_buffer = None
        self._sql_buffer_plsql = False
        if old_db is not None:
            try:
                old_db.close()
            except Exception:
                pass
        try:
            new_db.set_autocommit(self.settings.automatic_commit)
        except Exception:
            pass
        self._emit("Connected.")
        self.schema_cache = SchemaCache()
        self.refresh_schema(force=True)
        self._notify_schema_changed()
        self._lookup_opener = lambda: self._connect_factory(
            username, password, dsn, privilege=privilege, external=external
        )
        if self._lookup_enabled:
            self._start_column_lookup()

    def _handle_disconnect(self) -> None:
        if self.db is None:
            self._report_not_connected()
            return
        db, self.db = self.db, None
        self._stop_column_lookup()
        version = ""
        try:
            version = db.version
        except Exception:
            version = ""
        try:
            db.close()
        except Exception:
            pass
        if version:
            self._emit(f"Disconnected from Oracle Database {version}")
        else:
            self._emit("Disconnected.")
        self.schema_cache = SchemaCache()
        self.refresh_schema(force=True)
        self._notify_schema_changed()

    # -- EXECUTE -------------------------------------------------------------
    def _handle_execute(self, argument: str) -> None:
        if self.db is None:
            self._report_not_connected()
            return
        call = argument.strip()
        if not call:
            self._report_command_error("SP2-0004: EXECUTE requires a PL/SQL call")
            return
        if call.endswith(";"):
            call = call[:-1].rstrip()
        wrapped = f"BEGIN {call}; END;"
        self._execute_sql_item(
            SqlStatement(wrapped, line=1, is_plsql=True), update_buffer=False
        )

    # -- @ / @@ / START ------------------------------------------------------
    def _handle_at(self, argument: str, *, double: bool) -> None:
        raw = argument.strip()
        if not raw:
            self._report_os_error("SP2-0310: unable to open file \"\"")
            return
        filename = _strip_matching_quotes(raw)
        base: Path | None = None
        if double and self._script_stack:
            base = self._script_stack[-1].parent
        self.run_script_file(filename, relative_to=base)

    # -- HELP ----------------------------------------------------------------
    def _handle_oracli_help(self, topic: str) -> None:
        upper = topic.upper()
        if upper in ("KEYS", "KEYBOARD"):
            self._emit_help_lines(HELP_TOPICS["KEYS"])
        elif upper in ("PENDING", "ERRORS", "ENCOUNTERED"):
            lines = (
                self.advisor.pending_help()
                if self.advisor is not None
                else ["  No local error store is configured."]
            )
            self._emit_help_lines(lines)
        else:
            self._emit_help_lines(
                ["  oracli help topics: $HELP KEYS (editor keys), $HELP PENDING (errors awaiting enrichment)."]
            )

    def _handle_help(self, argument: str, *, oracli: bool = False) -> None:
        topic = argument.strip()
        upper = topic.upper()
        if oracli:
            self._handle_oracli_help(topic)
            return
        if upper in _ORACLI_HELP_TOPICS:
            self._emit_help_lines([f"  {upper} is an oracli command. Type $HELP {upper} instead."])
            return
        if not topic:
            self._emit_help_lines(_OVERVIEW)
            return
        key = upper.translate(_CANONICAL_HELP_KEY)
        if key in HELP_TOPICS:
            self._emit_help_lines(HELP_TOPICS[key])
            return
        if key in ("INDEX", "TOPICS"):
            names = sorted(
                {
                    "SET",
                    "SHOW",
                    "DEFINE",
                    "UNDEFINE",
                    "ACCEPT",
                    "PROMPT",
                    "SPOOL",
                    "WHENEVER",
                    "DESC",
                    "EXIT",
                    "CONNECT",
                    "DISCONNECT",
                    "EXECUTE",
                    "START",
                    "HELP",
                }
            )
            self._emit_help_lines(
                ["  Help topics: " + ", ".join(names)]
                + ["  Also: HELP <code> for an error, HELP <keyword> to search errors."]
                + ["  oracli commands start with $: $HELP KEYS, $HELP PENDING."]
            )
            return
        if self.advisor is not None:
            self._emit_help_lines(self.advisor.help_lines(topic))
        else:
            self._emit_help_lines([f'  No help topic or error catalog match for "{topic}".'])

    def _emit_help_lines(self, lines: Sequence[str]) -> None:
        # Help is terminal guidance, never spool or pipe output.
        self.transcript.emit_lines(
            [(line, _help_style(line)) for line in lines], spool=False
        )


# -- helpers -----------------------------------------------------------------
_GUIDANCE_HEADING = re.compile(r"^  (?:ORA|PLS|TNS|SP2)-\d+ ")


def _guidance_style(line: str) -> str:
    return STYLE_GUIDANCE_HEAD if _GUIDANCE_HEADING.match(line) else STYLE_GUIDANCE


_MISSING_TERMINATOR = (
    "Missing semicolon: the statement was not run.\n"
    "End SQL with ; (or / on its own line). Press Up to get it back."
)


def _missing_terminator(text: str) -> bool:
    """True when typed SQL or PL/SQL does not end with ``;`` or ``/``."""
    try:
        split_script(text)
    except IncompleteStatementError as exc:
        # A PL/SQL block is complete at its final "END;" even without "/".
        return not strip_non_code(exc.text).rstrip().endswith(";")
    return False


def _help_style(line: str) -> str:
    """Help section titles are written without indentation."""
    if line and not line.startswith(" "):
        return STYLE_GUIDANCE_HEAD
    return _guidance_style(line)


def _strip_matching_quotes(text: str) -> str:
    stripped = text.strip()
    if (
        len(stripped) >= 2
        and stripped[0] == stripped[-1]
        and stripped[0] in ("'", '"')
    ):
        return stripped[1:-1]
    return stripped


def _unquote(text: str) -> str:
    return _strip_matching_quotes(text)


def _sqlcode_number(parsed: ParsedError) -> int | None:
    for code in parsed.distinct_codes():
        if code.startswith("ORA-"):
            match = _SQLCODE_RE.search(code)
            if match:
                return int(match.group(1))
    for code in parsed.distinct_codes():
        match = _SQLCODE_RE.search(code)
        if match:
            return int(match.group(1))
    return None


def _tokenize_accept(text: str) -> list[_AcceptToken]:
    tokens: list[_AcceptToken] = []
    i = 0
    n = len(text)
    while i < n:
        while i < n and text[i].isspace():
            i += 1
        if i >= n:
            break
        start = i
        if text[i] in ("'", '"'):
            quote = text[i]
            i += 1
            buf: list[str] = []
            while i < n:
                if text[i] == quote:
                    if i + 1 < n and text[i + 1] == quote:
                        buf.append(quote)
                        i += 2
                        continue
                    i += 1
                    break
                buf.append(text[i])
                i += 1
            tokens.append(_AcceptToken("".join(buf), start, i, True))
        else:
            while i < n and not text[i].isspace():
                i += 1
            tokens.append(_AcceptToken(text[start:i], start, i, False))
    return tokens


def _validate_accept_value(data_type: str, value: str) -> str | None:
    stripped = value.strip()
    if data_type == "NUMBER":
        if not _NUMBER_RE.match(stripped):
            return f'SP2-0425: "{value}" is not a valid NUMBER'
        try:
            number = Decimal(stripped)
        except InvalidOperation:
            return f'SP2-0425: "{value}" is not a valid NUMBER'
        if not number.is_finite():
            return f'SP2-0425: "{value}" is not a valid NUMBER'
        return None
    if data_type in ("BINARY_FLOAT", "BINARY_DOUBLE"):
        try:
            float(stripped)
        except ValueError:
            return f'SP2-0425: "{value}" is not a valid {data_type}'
        return None
    if data_type == "DATE":
        if _parse_accept_date(stripped) is None:
            return f'SP2-0425: "{value}" is not a valid DATE'
        return None
    return None


def _parse_accept_date(value: str) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        pass
    for fmt in (
        "%d-%b-%y",
        "%d-%b-%Y",
        "%d-%B-%y",
        "%d-%B-%Y",
        "%Y/%m/%d",
        "%m/%d/%Y",
        "%d/%m/%Y",
        "%d-%m-%Y",
        "%d-%m-%y",
    ):
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            continue
    return None
