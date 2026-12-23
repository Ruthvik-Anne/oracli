"""Writable store for Oracle errors not covered by the bundled catalog.

The bundled ``error_catalog.db`` is package data and read-only. When the
database returns an error that is not in that catalog, it is recorded here so
it can later be enriched (for example by an AI pass) and reused offline.

The store is intentionally boring SQLite: no background thread, no network.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

from oracli.error_catalog import ErrorEntry, normalize_code
from oracli.error_guidance import ParsedError

__all__ = [
    "EncounteredError",
    "EncounteredErrorStore",
    "default_store_path",
]

_CODE_LINE_RE = re.compile(
    r"(?<![A-Za-z0-9])(ORA|PLS|SP2)-(\d+)(?!\d)", re.IGNORECASE
)
_SCHEMA = """
CREATE TABLE IF NOT EXISTS encountered_errors (
    code TEXT PRIMARY KEY,
    oracle_message TEXT NOT NULL DEFAULT '',
    title TEXT,
    cause TEXT,
    actions TEXT,
    keywords TEXT,
    docs_url TEXT,
    enhanced_at TEXT,
    enhanced_by TEXT,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 1,
    sample_statement TEXT
);
CREATE INDEX IF NOT EXISTS encountered_errors_last_seen
    ON encountered_errors(last_seen_at DESC);
"""


def default_store_path() -> Path:
    override = os.environ.get("ORACLI_ERRORS_DB")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".oracli" / "encountered_errors.db"


@dataclass(frozen=True)
class EncounteredError:
    code: str
    oracle_message: str
    title: str | None = None
    cause: str | None = None
    actions: tuple[str, ...] = ()
    keywords: str = ""
    docs_url: str | None = None
    enhanced_at: str | None = None
    enhanced_by: str | None = None
    first_seen_at: str = ""
    last_seen_at: str = ""
    count: int = 1
    sample_statement: str | None = None

    @property
    def enhanced(self) -> bool:
        return bool(self.enhanced_at and self.title and self.cause)

    @property
    def family(self) -> str:
        return self.code.split("-", 1)[0] if "-" in self.code else "ORA"

    def to_entry(self) -> ErrorEntry:
        return ErrorEntry(
            code=self.code,
            family=self.family,
            title=self.title or "New Oracle error",
            category="encountered locally",
            cause=self.cause or self.oracle_message,
            actions=self.actions,
            docs_url=self.docs_url,
            keywords=self.keywords,
            source=f"local enrichment ({self.enhanced_by or 'unknown'})",
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "oracle_message": self.oracle_message,
            "title": self.title,
            "cause": self.cause,
            "actions": list(self.actions),
            "keywords": self.keywords,
            "docs_url": self.docs_url,
            "enhanced_at": self.enhanced_at,
            "enhanced_by": self.enhanced_by,
            "first_seen_at": self.first_seen_at,
            "last_seen_at": self.last_seen_at,
            "count": self.count,
            "sample_statement": self.sample_statement,
        }


_REPORTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS error_reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL,
    cause_keys TEXT NOT NULL,
    message TEXT NOT NULL,
    statement TEXT,
    guidance TEXT NOT NULL,
    created_at TEXT NOT NULL
)
"""


class EncounteredErrorStore:
    """SQLite-backed record of errors that are not in the bundled catalog."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path).expanduser() if path is not None else default_store_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _initialize(self) -> None:
        with closing(self._connect()) as conn:
            conn.executescript(_SCHEMA)
            conn.commit()

    # -- recording ---------------------------------------------------------
    def record(
        self,
        code: str,
        message: str,
        *,
        statement: str | None = None,
        seen_at: str | None = None,
    ) -> EncounteredError:
        canonical = normalize_code(code)
        if canonical is None:
            raise ValueError(f"not an Oracle error code: {code!r}")
        timestamp = seen_at or _now()
        sample = _truncate_statement(statement)
        with closing(self._connect()) as conn:
            conn.execute(
                """
                INSERT INTO encountered_errors
                    (code, oracle_message, first_seen_at, last_seen_at, count,
                     sample_statement)
                VALUES (?, ?, ?, ?, 1, ?)
                ON CONFLICT(code) DO UPDATE SET
                    oracle_message = excluded.oracle_message,
                    last_seen_at = excluded.last_seen_at,
                    count = encountered_errors.count + 1,
                    sample_statement = COALESCE(
                        encountered_errors.sample_statement,
                        excluded.sample_statement
                    )
                """,
                (canonical, message.strip(), timestamp, timestamp, sample),
            )
            conn.commit()
        entry = self.get(canonical)
        assert entry is not None
        return entry

    # -- reports of wrong explanations --------------------------------------
    def add_report(
        self,
        code: str,
        cause_keys: Sequence[str],
        *,
        message: str = "",
        statement: str | None = None,
        guidance: str = "",
    ) -> None:
        with closing(self._connect()) as conn:
            conn.execute(_REPORTS_SCHEMA)
            conn.execute(
                "INSERT INTO error_reports (code, cause_keys, message, statement, guidance, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (code, ",".join(cause_keys), message, _truncate_statement(statement), guidance, _now()),
            )
            conn.commit()

    def report_counts(self) -> dict[tuple[str, str], int]:
        """How often each ``(code, explanation key)`` was reported as wrong."""
        with closing(self._connect()) as conn:
            conn.execute(_REPORTS_SCHEMA)
            rows = conn.execute("SELECT code, cause_keys FROM error_reports").fetchall()
        counts: dict[tuple[str, str], int] = {}
        for row in rows:
            for key in filter(None, row["cause_keys"].split(",")):
                counts[(row["code"], key)] = counts.get((row["code"], key), 0) + 1
        return counts

    def record_parsed(
        self,
        parsed: ParsedError,
        *,
        statement: str | None = None,
        known_codes: Iterable[str] = (),
    ) -> list[EncounteredError]:
        """Record every distinct code that is not in ``known_codes``."""
        known = {normalize_code(code) for code in known_codes}
        recorded: list[EncounteredError] = []
        for code in parsed.distinct_codes():
            if code in known:
                continue
            message = _message_for_code(parsed.raw_text, code) or parsed.raw_text
            recorded.append(
                self.record(code, message, statement=statement)
            )
        return recorded

    # -- reading -----------------------------------------------------------
    def get(self, code: str) -> EncounteredError | None:
        canonical = normalize_code(code)
        if canonical is None:
            return None
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM encountered_errors WHERE code = ?", (canonical,)
            ).fetchone()
        return _row_to_error(row) if row is not None else None

    def list(self, *, pending_only: bool = False, limit: int = 200) -> list[EncounteredError]:
        sql = "SELECT * FROM encountered_errors"
        if pending_only:
            sql += " WHERE enhanced_at IS NULL"
        sql += " ORDER BY last_seen_at DESC LIMIT ?"
        with closing(self._connect()) as conn:
            rows = conn.execute(sql, (max(1, int(limit)),)).fetchall()
        return [_row_to_error(row) for row in rows]

    def pending(self, *, limit: int = 200) -> list[EncounteredError]:
        return self.list(pending_only=True, limit=limit)

    def count(self, *, pending_only: bool = False) -> int:
        sql = "SELECT count(*) FROM encountered_errors"
        if pending_only:
            sql += " WHERE enhanced_at IS NULL"
        with closing(self._connect()) as conn:
            row = conn.execute(sql).fetchone()
        return int(row[0]) if row else 0

    def search(self, query: str, *, limit: int = 20) -> list[EncounteredError]:
        text = f"%{str(query).strip().lower()}%"
        if text == "%%":
            return []
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT * FROM encountered_errors
                WHERE lower(code || ' ' || oracle_message || ' ' ||
                            coalesce(title, '') || ' ' || coalesce(cause, '') || ' ' ||
                            coalesce(actions, '') || ' ' || coalesce(keywords, ''))
                      LIKE ?
                ORDER BY last_seen_at DESC LIMIT ?
                """,
                (text, max(1, int(limit))),
            ).fetchall()
        return [_row_to_error(row) for row in rows]

    # -- enrichment --------------------------------------------------------
    def enhance(
        self,
        code: str,
        *,
        title: str,
        cause: str,
        actions: Sequence[str],
        keywords: str = "",
        docs_url: str | None = None,
        enhanced_by: str = "ai",
        oracle_message: str | None = None,
    ) -> EncounteredError:
        canonical = normalize_code(code)
        if canonical is None:
            raise ValueError(f"not an Oracle error code: {code!r}")
        timestamp = _now()
        action_text = "\n".join(str(action).strip() for action in actions if str(action).strip())
        existing = self.get(canonical)
        if existing is None:
            self.record(canonical, oracle_message or "", statement=None)
        with closing(self._connect()) as conn:
            conn.execute(
                """
                UPDATE encountered_errors SET
                    title = ?,
                    cause = ?,
                    actions = ?,
                    keywords = ?,
                    docs_url = ?,
                    enhanced_at = ?,
                    enhanced_by = ?,
                    oracle_message = COALESCE(?, oracle_message)
                WHERE code = ?
                """,
                (
                    title.strip(),
                    cause.strip(),
                    action_text,
                    keywords.strip(),
                    docs_url,
                    timestamp,
                    enhanced_by,
                    oracle_message,
                    canonical,
                ),
            )
            conn.commit()
        entry = self.get(canonical)
        assert entry is not None
        return entry

    def import_enhancements(self, data: Any, *, enhanced_by: str = "ai") -> int:
        """Apply a JSON list/dict of enriched entries. Returns the count."""
        entries: list[dict[str, Any]]
        if isinstance(data, dict):
            raw_entries = data.get("errors", data.get("entries", data))
            if isinstance(raw_entries, dict):
                entries = [raw_entries]
            elif isinstance(raw_entries, list):
                entries = raw_entries
            else:
                raise ValueError("expected a JSON object or list of error entries")
        elif isinstance(data, list):
            entries = data
        else:
            raise ValueError("expected a JSON object or list of error entries")

        applied = 0
        for raw in entries:
            if not isinstance(raw, dict):
                continue
            code = raw.get("code")
            title = raw.get("title")
            cause = raw.get("cause")
            if not code or not title or not cause:
                continue
            actions = raw.get("actions") or []
            if isinstance(actions, str):
                actions = [line for line in actions.splitlines() if line.strip()]
            self.enhance(
                str(code),
                title=str(title),
                cause=str(cause),
                actions=[str(action) for action in actions],
                keywords=str(raw.get("keywords") or ""),
                docs_url=raw.get("docs_url"),
                enhanced_by=str(raw.get("enhanced_by") or enhanced_by),
                oracle_message=raw.get("oracle_message"),
            )
            applied += 1
        return applied

    def import_file(self, path: str | Path, *, enhanced_by: str = "ai") -> int:
        with open(path, encoding="utf-8") as handle:
            return self.import_enhancements(json.load(handle), enhanced_by=enhanced_by)

    def export(
        self,
        *,
        pending_only: bool = False,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        return [entry.as_dict() for entry in self.list(pending_only=pending_only, limit=limit)]

    def export_json(self, *, pending_only: bool = False, limit: int = 200) -> str:
        return json.dumps(
            {"errors": self.export(pending_only=pending_only, limit=limit)},
            indent=2,
            ensure_ascii=False,
        )


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _truncate_statement(statement: str | None, limit: int = 1200) -> str | None:
    if not statement:
        return None
    text = statement.strip()
    if not text:
        return None
    return text[:limit]


def _message_for_code(raw_text: str, code: str) -> str | None:
    for line in str(raw_text).replace("\r\n", "\n").split("\n"):
        if re.search(rf"(?<![A-Za-z0-9]){re.escape(code)}(?!\d)", line, re.IGNORECASE):
            return line.strip()
    return None


def _row_to_error(row: sqlite3.Row) -> EncounteredError:
    actions = tuple(
        line.strip() for line in str(row["actions"] or "").splitlines() if line.strip()
    )
    return EncounteredError(
        code=row["code"],
        oracle_message=row["oracle_message"] or "",
        title=row["title"],
        cause=row["cause"],
        actions=actions,
        keywords=row["keywords"] or "",
        docs_url=row["docs_url"],
        enhanced_at=row["enhanced_at"],
        enhanced_by=row["enhanced_by"],
        first_seen_at=row["first_seen_at"],
        last_seen_at=row["last_seen_at"],
        count=int(row["count"] or 1),
        sample_statement=row["sample_statement"],
    )
