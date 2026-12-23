"""Persistent statement history stored in SQLite.

The history database is deliberately separate from the bundled error catalog.
History is user-writable and may contain sensitive SQL text; the error catalog is
read-only package data.
"""

from __future__ import annotations

import os
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from prompt_toolkit.history import History

__all__ = ["SQLiteHistory", "default_history_path", "redact_statement"]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS statement_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    statement TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""

_CONNECT_LINE_RE = re.compile(r"^\s*(?:CONNECT|CONN)\b(.*)$", re.IGNORECASE)
_PRIVILEGE_SUFFIX_RE = re.compile(r"\s+as\s+\w+\s*$", re.IGNORECASE)


def default_history_path() -> Path:
    """Location of the per-user statement history (``~/.oracli/history.db``)."""
    override = os.environ.get("ORACLI_HISTORY_DB")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".oracli" / "history.db"


def redact_statement(text: str) -> str:
    """Mask the password in ``CONNECT user/password[@dsn]`` lines.

    The stored history is a convenience cache, not an audit log, so secrets
    typed at the prompt never reach the history database in clear text. The
    connection identifier and an ``AS SYSDBA``-style suffix are preserved.
    """
    if "connect" not in text.lower() and "conn" not in text.lower():
        return text
    lines: list[str] = []
    for line in text.split("\n"):
        match = _CONNECT_LINE_RE.match(line)
        if match:
            rest = match.group(1).strip()
            privilege = ""
            suffix = _PRIVILEGE_SUFFIX_RE.search(rest)
            if suffix:
                privilege = rest[suffix.start() :]
                rest = rest[: suffix.start()]
            if "/" in rest:
                user, _, tail = rest.partition("/")
                if user.strip() and tail:
                    if "@" in tail:
                        _, _, dsn = tail.rpartition("@")
                        masked = f"{user}/********@{dsn}{privilege}"
                    else:
                        masked = f"{user}/********{privilege}"
                    line = line[: match.start(1)] + " " + masked
        lines.append(line)
    return "\n".join(lines)


class SQLiteHistory(History):
    """Whole-statement history, persisted in a local SQLite database.

    prompt_toolkit expects entries to be complete input strings. Multiline
    statements are stored verbatim as a single entry, so recalling one never
    reconstructs it from individual lines.
    """

    def __init__(self, path: str | Path) -> None:
        super().__init__()
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()
        # Eagerly load and mark the History cache as loaded. This keeps the
        # in-memory view and SQLite in sync from the first prompt onward.
        self._loaded_strings = list(self.load_history_strings())
        self._loaded = True

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=5.0)

    def _initialize(self) -> None:
        with closing(self._connect()) as conn:
            conn.executescript(_SCHEMA)
            conn.commit()

    def load_history_strings(self) -> list[str]:
        """Return statements newest first, as required by prompt_toolkit."""
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT statement FROM statement_history "
                "ORDER BY id DESC"
            ).fetchall()
        return [row[0] for row in rows]

    def store_string(self, string: str) -> None:
        if not string or not string.strip():
            return
        string = redact_statement(string)
        created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with closing(self._connect()) as conn:
            conn.execute(
                "INSERT INTO statement_history (statement, created_at) "
                "VALUES (?, ?)",
                (string, created_at),
            )
            conn.commit()

    def append_string(self, string: str) -> None:
        if not string or not string.strip():
            return
        super().append_string(redact_statement(string))

    def latest(self) -> str | None:
        """Return the most recently stored statement, if any."""
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT statement FROM statement_history "
                "ORDER BY id DESC LIMIT 1"
            ).fetchone()
        return row[0] if row else None

    def recent(self, limit: int = 50) -> list[str]:
        """Return up to ``limit`` recent statements, newest first."""
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT statement FROM statement_history "
                "ORDER BY id DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        return [row[0] for row in rows]
