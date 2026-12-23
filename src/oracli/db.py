"""Database access layer built on python-oracledb (thin mode by default)."""

from __future__ import annotations

import os
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

import oracledb

__all__ = [
    "Database",
    "ExecutionError",
    "ExecutionResult",
    "classify_statement",
    "connect",
    "activate_thick_mode",
    "thick_mode_available",
]


class ExecutionError(Exception):
    """An error raised while executing SQL/PLSQL, with the raw Oracle text."""

    def __init__(self, raw_text: str, *, offset: int | None = None) -> None:
        self.raw_text = raw_text
        self.offset = offset
        super().__init__(raw_text)


@dataclass
class ExecutionResult:
    kind: str  # "query" | "dml" | "plsql" | "ddl" | "txn" | "other"
    verb: str
    columns: list[str] = field(default_factory=list)
    rows: list[tuple[Any, ...]] = field(default_factory=list)
    rowcount: int = 0
    feedback_text: str | None = None
    dbms_output: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    elapsed: float = 0.0


_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_$#]*")
_Q_QUOTE_RE = re.compile(r"(?:n)?q'(.)", re.IGNORECASE)
_Q_CLOSER = {"[": "]", "{": "}", "(": ")", "<": ">"}

_DML_VERBS = {"INSERT", "UPDATE", "DELETE", "MERGE"}
_MAIN_VERBS = {"SELECT", "INSERT", "UPDATE", "DELETE", "MERGE"}

_DDL_CREATE_SKIP = {
    "OR",
    "REPLACE",
    "FORCE",
    "NOFORCE",
    "EDITIONABLE",
    "NONEDITIONABLE",
    "EDITIONING",
    "GLOBAL",
    "TEMPORARY",
    "PRIVATE",
    "SHARDED",
    "DUPLICATED",
    "IMMUTABLE",
    "BLOCKCHAIN",
    "RELATIONAL",
    "JSON",
    "PUBLIC",
    "IF",
    "NOT",
    "EXISTS",
}


def _strip_leading_comments(sql: str) -> str:
    text = sql
    i = 0
    n = len(text)
    while i < n:
        while i < n and text[i].isspace():
            i += 1
        if text.startswith("--", i):
            newline = text.find("\n", i + 2)
            i = n if newline == -1 else newline + 1
            continue
        if text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = n if end == -1 else end + 2
            continue
        break
    return text[i:]


def _leading_words(sql: str, count: int = 6) -> list[str]:
    text = _strip_leading_comments(sql)
    words = _WORD_RE.findall(text)
    return [word.upper() for word in words[:count]]


def _top_level_verb(sql: str) -> str:
    """Return the main statement verb, looking through WITH and parentheses."""
    text = sql
    i = 0
    n = len(text)
    depth = 0
    first: str | None = None
    while i < n:
        ch = text[i]
        if ch.isspace():
            i += 1
            continue
        if text.startswith("--", i):
            newline = text.find("\n", i + 2)
            i = n if newline == -1 else newline + 1
            continue
        if text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = n if end == -1 else end + 2
            continue
        q_match = _Q_QUOTE_RE.match(text, i)
        if q_match:
            opener = q_match.group(1)
            closer = _Q_CLOSER.get(opener, opener)
            end = text.find(closer + "'", q_match.end())
            i = n if end == -1 else end + 2
            continue
        if ch == "'":
            i += 1
            while i < n:
                if text[i] == "'":
                    if i + 1 < n and text[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue
        if ch == '"':
            i += 1
            while i < n:
                if text[i] == '"':
                    if i + 1 < n and text[i + 1] == '"':
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue
        if ch == "(":
            depth += 1
            i += 1
            continue
        if ch == ")":
            depth = max(0, depth - 1)
            i += 1
            continue
        match = _WORD_RE.match(text, i)
        if match:
            word = match.group(0).upper()
            if depth == 0:
                if first is None:
                    first = word
                    if word != "WITH":
                        return word
                elif word in _MAIN_VERBS:
                    return word
            i = match.end()
            continue
        i += 1
    return first or ""


def _ddl_label(words: Sequence[str], verb: str) -> str:
    if verb == "TRUNCATE":
        return "Table"
    index = 1
    while index < len(words) and words[index] in _DDL_CREATE_SKIP:
        index += 1
    if index >= len(words):
        return "Object"
    label_words = [words[index]]
    if index + 1 < len(words):
        second = words[index + 1]
        if words[index] in ("PACKAGE", "TYPE") and second == "BODY":
            label_words.append("BODY")
        elif words[index] == "MATERIALIZED" and second == "VIEW":
            label_words.append("VIEW")
        elif words[index] == "DATABASE" and second == "LINK":
            label_words.append("LINK")
    return " ".join(word.capitalize() for word in label_words)


def classify_statement(sql: str, is_plsql: bool = False) -> tuple[str, str, str | None]:
    """Classify a statement that returned no result set.

    Returns ``(kind, verb, completion_text)`` where ``completion_text`` is the
    SQL*Plus feedback for non-query statements.
    """
    verb = _top_level_verb(sql)
    words = _leading_words(sql, 6)

    if verb in ("CREATE", "ALTER", "DROP"):
        label = _ddl_label(words, verb)
        past = {"CREATE": "created", "ALTER": "altered", "DROP": "dropped"}[verb]
        return "ddl", f"{verb} {label}", f"{label} {past}."

    if verb == "TRUNCATE":
        return "ddl", "TRUNCATE TABLE", "Table truncated."

    if verb in ("BEGIN", "DECLARE") or is_plsql:
        return "plsql", "PLSQL", "PL/SQL procedure successfully completed."

    if verb in _DML_VERBS:
        return "dml", verb, None

    if verb == "COMMIT":
        return "txn", "COMMIT", "Commit complete."
    if verb == "ROLLBACK":
        return "txn", "ROLLBACK", "Rollback complete."
    if verb == "SAVEPOINT":
        return "txn", "SAVEPOINT", "Savepoint created."
    if verb == "SET":
        target = " ".join(words[1:2]) if len(words) > 1 else ""
        if target == "TRANSACTION":
            return "other", "SET TRANSACTION", "Transaction set."
        if target == "ROLE":
            return "other", "SET ROLE", "Role set."
        if target in ("CONSTRAINT", "CONSTRAINTS"):
            return "other", "SET CONSTRAINTS", "Constraint set."
        return "other", "SET", "Statement processed."
    if verb == "ALTER":
        target = words[1] if len(words) > 1 else ""
        if target == "SESSION":
            return "ddl", "ALTER SESSION", "Session altered."
        if target == "SYSTEM":
            return "ddl", "ALTER SYSTEM", "System altered."
    if verb == "GRANT":
        return "other", "GRANT", "Grant succeeded."
    if verb == "REVOKE":
        return "other", "REVOKE", "Revoke succeeded."
    if verb == "COMMENT":
        return "other", "COMMENT", "Comment created."
    if verb == "RENAME":
        return "other", "RENAME", "Table renamed."
    if verb == "EXPLAIN":
        return "other", "EXPLAIN", "Explained."
    if verb == "LOCK":
        return "other", "LOCK", "Table(s) Locked."
    if verb == "FLASHBACK":
        return "other", "FLASHBACK", "Flashback complete."
    if verb == "ANALYZE":
        return "other", "ANALYZE", "Analysis complete."
    if verb == "CALL":
        return "plsql", "CALL", "PL/SQL procedure successfully completed."
    return "other", verb or "SQL", "Statement processed."


_LOB_DISPLAY_LIMIT = 4000


def _normalize_object_part(part: str) -> str:
    text = part.strip()
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        return text[1:-1].replace('""', '"')
    return text.upper()


def split_object_name(name: str) -> tuple[str | None, str]:
    """Split ``schema.object`` into parts, returning ``(owner, object)``."""
    text = name.strip().rstrip(";").strip()
    if "." in text:
        owner, obj = text.rsplit(".", 1)
        return _normalize_object_part(owner), _normalize_object_part(obj)
    return None, _normalize_object_part(text)


_PERF_NS = time.perf_counter_ns


class Database:
    """Thin wrapper around a python-oracledb connection."""

    def __init__(self, connection: Any) -> None:
        self._conn = connection
        try:
            self._conn.autocommit = False
        except Exception:
            pass
        self._output_enabled = False
        self._username: str | None = getattr(connection, "username", None) or None
        self._version: str | None = getattr(connection, "version", None) or None

    # -- connection metadata / lifecycle ---------------------------------
    @property
    def raw(self) -> Any:
        return self._conn

    @property
    def dsn(self) -> str:
        return str(getattr(self._conn, "dsn", "") or "")

    @property
    def db_name(self) -> str:
        return str(getattr(self._conn, "db_name", "") or "")

    @property
    def version(self) -> str:
        return self._version or ""

    @property
    def username(self) -> str:
        if not self._username:
            self._username = self._query_current_user()
        return self._username or ""

    def _query_current_user(self) -> str:
        cursor = self._conn.cursor()
        try:
            cursor.execute("select user from dual")
            row = cursor.fetchone()
            return str(row[0]) if row else ""
        finally:
            try:
                cursor.close()
            except Exception:
                pass

    def query_rows(self, statement: str, binds: Sequence[Any] = ()) -> list[tuple[Any, ...]]:
        """Run an internal dictionary query with positional binds.

        Only oracli's own catalog queries use this, never user-typed SQL.
        """
        cursor = self._conn.cursor()
        try:
            cursor.execute(statement, list(binds))
            if not cursor.description:
                return []
            return [tuple(row) for row in cursor.fetchall()]
        finally:
            _close_quietly(cursor)

    @property
    def in_transaction(self) -> bool:
        try:
            return bool(self._conn.transaction_in_progress)
        except Exception:
            return False

    def set_autocommit(self, enabled: bool) -> None:
        self._conn.autocommit = bool(enabled)

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        try:
            if self.in_transaction:
                self._conn.rollback()
        finally:
            try:
                self._conn.close()
            except Exception:
                pass

    # -- DBMS_OUTPUT ------------------------------------------------------
    def enable_server_output(self) -> None:
        """Enable DBMS_OUTPUT buffering on this connection (idempotent)."""
        if self._output_enabled:
            return
        cursor = self._conn.cursor()
        try:
            cursor.callproc("dbms_output.enable")
            self._output_enabled = True
        except oracledb.Error as exc:
            raise _execution_error_from(exc) from None
        finally:
            _close_quietly(cursor)

    def _drain_server_output(self, cursor: Any) -> list[str]:
        lines: list[str] = []
        chunk_size = 100
        try:
            lines_var = cursor.arrayvar(str, chunk_size)
            num_var = cursor.var(int)
            num_var.setvalue(0, chunk_size)
            while True:
                cursor.callproc("dbms_output.get_lines", (lines_var, num_var))
                num_lines = int(num_var.getvalue())
                fetched = lines_var.getvalue() or []
                for line in fetched[:num_lines]:
                    lines.append(str(line or "").rstrip("\r\n"))
                if num_lines < chunk_size:
                    break
        except oracledb.Error:
            # Output retrieval problems must never mask the statement result.
            return lines
        return lines

    # -- execution --------------------------------------------------------
    def execute(
        self,
        statement: str,
        *,
        is_plsql: bool = False,
        server_output: bool = False,
    ) -> ExecutionResult:
        if server_output:
            self.enable_server_output()

        started = _PERF_NS()
        cursor = self._conn.cursor()
        try:
            cursor.execute(statement)
            if cursor.description:
                columns = [str(column[0]) for column in cursor.description]
                try:
                    cursor.arraysize = max(int(getattr(cursor, "arraysize", 100) or 100), 500)
                except Exception:
                    pass
                rows = [tuple(row) for row in cursor.fetchall()]
                result = ExecutionResult(
                    kind="query",
                    verb="SELECT",
                    columns=columns,
                    rows=rows,
                    rowcount=len(rows),
                )
            else:
                kind, verb, completion = classify_statement(statement, is_plsql)
                try:
                    rowcount = int(cursor.rowcount)
                except Exception:
                    rowcount = 0
                result = ExecutionResult(
                    kind=kind,
                    verb=verb,
                    rowcount=max(rowcount, 0) if kind == "dml" else 0,
                    feedback_text=completion,
                )
                warning = getattr(cursor, "warning", None)
                if warning is not None:
                    warning_text = str(warning).strip()
                    if warning_text:
                        result.warnings.append(warning_text)
                    if kind == "ddl" and verb.startswith("CREATE "):
                        label = verb[len("CREATE ") :]
                        result.feedback_text = (
                            f"Warning: {label} created with compilation errors."
                        )
            result.elapsed = (_PERF_NS() - started) / 1_000_000_000
            if server_output:
                result.dbms_output = self._drain_server_output(cursor)
            return result
        except oracledb.Error as exc:
            raise _execution_error_from(exc) from None
        finally:
            _close_quietly(cursor)

    # -- DESCRIBE ---------------------------------------------------------
    def describe(self, name: str) -> list[tuple[str, str, str]]:
        """Return ``(column_name, null_text, type_text)`` rows for an object."""
        owner, obj = split_object_name(name)
        if not obj:
            return []

        current_user = self.username.upper()
        target_owner = owner
        target_name = obj

        cursor = self._conn.cursor()
        try:
            # Resolve synonyms first (private in current schema, then PUBLIC).
            if owner is None:
                cursor.execute(
                    "select table_owner, table_name from all_synonyms "
                    "where synonym_name = :obj and owner in (user, 'PUBLIC') "
                    "order by case when owner = user then 0 else 1 end",
                    obj=obj,
                )
            else:
                cursor.execute(
                    "select table_owner, table_name from all_synonyms "
                    "where synonym_name = :obj and owner = :owner",
                    obj=obj,
                    owner=owner,
                )
            row = cursor.fetchone()
            if row is not None:
                target_owner, target_name = row[0], row[1]

            # No owner given: find a visible object in the current schema first.
            if target_owner is None:
                cursor.execute(
                    "select owner from all_objects "
                    "where object_name = :obj and object_type in ('TABLE', 'VIEW') "
                    "order by case when owner = :me then 0 else 1 end, owner",
                    obj=obj,
                    me=current_user,
                )
                row = cursor.fetchone()
                if row is None:
                    return []
                target_owner = row[0]

            columns = self._fetch_describe_columns(cursor, target_owner, target_name)
            if not columns and owner is None and target_owner != current_user:
                # Maybe the object name lives in the current schema under a
                # synonym target mismatch; nothing else to resolve.
                return []
            return columns
        except oracledb.Error as exc:
            raise _execution_error_from(exc) from None
        finally:
            _close_quietly(cursor)

    def _fetch_describe_columns(
        self, cursor: Any, owner: str, table_name: str
    ) -> list[tuple[str, str, str]]:
        cursor.execute(
            "select column_name, nullable, data_type, data_precision, data_scale, "
            "char_length, data_length from all_tab_columns "
            "where owner = :owner and table_name = :table_name "
            "order by column_id",
            owner=owner,
            table_name=table_name,
        )
        result: list[tuple[str, str, str]] = []
        for row in cursor.fetchall():
            name, nullable, data_type = row[0], row[1], row[2]
            precision, scale, char_length, data_length = row[3], row[4], row[5], row[6]
            type_text = _format_data_type(
                data_type, precision, scale, char_length, data_length
            )
            null_text = "NOT NULL" if str(nullable).upper() == "N" else ""
            result.append((str(name), null_text, type_text))
        return result


def _format_data_type(
    data_type: str,
    precision: int | None,
    scale: int | None,
    char_length: int | None,
    data_length: int | None,
) -> str:
    dtype = str(data_type).upper()
    if dtype == "NUMBER":
        if precision is not None:
            if scale not in (None, 0):
                return f"NUMBER({precision},{scale})"
            return f"NUMBER({precision})"
        return "NUMBER"
    if dtype == "FLOAT":
        return f"FLOAT({precision})" if precision is not None else "FLOAT"
    if dtype in ("VARCHAR2", "NVARCHAR2", "CHAR", "NCHAR"):
        length = char_length if char_length is not None else data_length
        return f"{dtype}({length})" if length is not None else dtype
    if dtype == "RAW":
        return f"RAW({data_length})" if data_length is not None else "RAW"
    return dtype


def _execution_error_from(exc: BaseException) -> ExecutionError:
    raw = str(exc).strip()
    offset_raw = getattr(exc, "offset", None)
    offset: int | None = None
    if isinstance(offset_raw, int) and offset_raw > 0:
        offset = offset_raw
    return ExecutionError(raw, offset=offset)


def _close_quietly(cursor: Any) -> None:
    try:
        cursor.close()
    except Exception:
        pass


# -- connecting -------------------------------------------------------------
_THICK_LOCK = threading.Lock()
_THICK_STATE: dict[str, Any] = {"active": False, "error": None}

_PRIVILEGE_MODES = {
    "SYSDBA": oracledb.AUTH_MODE_SYSDBA,
    "SYSOPER": oracledb.AUTH_MODE_SYSOPER,
}


def thick_library_dir() -> str | None:
    """Best-effort location of Oracle Client libraries for Thick mode."""
    env = os.environ.get("ORACLI_ORACLE_LIB_DIR") or os.environ.get("ORACLE_HOME")
    if not env:
        return None
    path = Path(env).expanduser()
    if (path / "bin").is_dir():
        return str(path / "bin")
    if path.is_dir():
        return str(path)
    return None


def activate_thick_mode(lib_dir: str | None = None) -> None:
    """Enable python-oracledb Thick mode.

    Thick mode is required for external authentication (``/`` on Windows) and
    for privileged logons such as ``AS SYSDBA``. python-oracledb requires
    ``init_oracle_client()`` to run before any connection is opened, so this
    must be called early (the CLI does this for the corresponding arguments).
    """
    with _THICK_LOCK:
        if _THICK_STATE["active"]:
            return
        directory = lib_dir or thick_library_dir()
        try:
            if directory:
                oracledb.init_oracle_client(lib_dir=directory)
            else:
                oracledb.init_oracle_client()
        except Exception as exc:
            _THICK_STATE["error"] = str(exc)
            raise ExecutionError(str(exc)) from None
        _THICK_STATE["active"] = True
        _THICK_STATE["error"] = None


def thick_mode_available() -> bool:
    """True when Thick mode has been activated in this process."""
    try:
        return not bool(oracledb.is_thin_mode())
    except Exception:
        return bool(_THICK_STATE["active"])


def connect(
    username: str | None = None,
    password: str | None = None,
    dsn: str | None = None,
    *,
    privilege: str | None = None,
    external: bool = False,
    lib_dir: str | None = None,
    auto_thick: bool = True,
) -> Database:
    """Open a python-oracledb connection and wrap it in :class:`Database`.

    Thin mode is used unless Thick mode is already active or the requested
    logon (external authentication or ``AS SYSDBA``/``AS SYSOPER``) needs it.
    Any driver failure is converted to :class:`ExecutionError` so callers can
    show it with the normal error guidance.
    """
    priv = (privilege or "").upper() or None
    if external or priv:
        if auto_thick and not thick_mode_available():
            try:
                activate_thick_mode(lib_dir)
            except ExecutionError:
                if external:
                    raise
                # A privileged username/password logon may still work in thin
                # mode; let the driver decide and report the real error.
    kwargs: dict[str, Any] = {}
    if external:
        kwargs["externalauth"] = True
    if username:
        kwargs["user"] = username
    if password is not None:
        kwargs["password"] = password
    if dsn:
        kwargs["dsn"] = dsn
    if priv:
        if priv not in _PRIVILEGE_MODES:
            raise ExecutionError(f"Unsupported logon privilege: {privilege!r}")
        kwargs["mode"] = _PRIVILEGE_MODES[priv]
    try:
        connection = oracledb.connect(**kwargs)
    except oracledb.Error as exc:
        raise ExecutionError(str(exc)) from None
    return Database(connection)
