"""Persistent storage for the learned SQL model.

The counts live in a local SQLite file (``~/.oracli/model.db`` by default,
override with ``ORACLI_MODEL_DB``). Each executed statement adds a few journaled
increments, written as upserts, and start-up loads the stored counts. Ranker
weights are stored as differences from the shipped prior. The built-in seed
statements are never stored; only what the user did.

The file is a cache of learning, not user data worth migrating: when the layout
version changes it is rebuilt (the user's history lives in a separate database).
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from oracli.model import JournalEntry, MiniSqlModel

__all__ = ["ModelStore", "default_model_path", "SCHEMA_VERSION"]

SCHEMA_VERSION = 2
MAX_EVENTS = 5000
_SCHEMA = """
CREATE TABLE IF NOT EXISTS model_counts (
    kind TEXT NOT NULL,
    k1 TEXT NOT NULL DEFAULT '',
    k2 TEXT NOT NULL DEFAULT '',
    k3 TEXT NOT NULL DEFAULT '',
    n INTEGER NOT NULL,
    PRIMARY KEY (kind, k1, k2, k3)
);
CREATE TABLE IF NOT EXISTS event_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ranker_delta (
    head TEXT NOT NULL,
    name TEXT NOT NULL,
    delta REAL NOT NULL,
    accumulated REAL NOT NULL,
    PRIMARY KEY (head, name)
);
"""
_SEEDED: JournalEntry = ("m", "seeded", "", "", 1)
_UPSERT = (
    "INSERT INTO model_counts (kind, k1, k2, k3, n) VALUES (?, ?, ?, ?, ?) "
    "ON CONFLICT (kind, k1, k2, k3) DO UPDATE SET n = n + excluded.n"
)


def default_model_path() -> Path:
    """Location of the persistent SQL model (``~/.oracli/model.db``)."""
    override = os.environ.get("ORACLI_MODEL_DB")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".oracli" / "model.db"


class ModelStore:
    """Load and save the model's counts; the file is opened only for each operation."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version < SCHEMA_VERSION:
                conn.executescript(
                    "DROP TABLE IF EXISTS model_counts; "
                    "DROP TABLE IF EXISTS ranker_weight; "
                    "DROP TABLE IF EXISTS ranker_delta;"
                )
            conn.executescript(_SCHEMA)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            conn.commit()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=5.0)

    def attach(self, model: MiniSqlModel, seed: Callable[[MiniSqlModel], None]) -> None:
        """Load stored learning into ``model``; run ``seed`` once for a fresh store."""
        self.load_into(model)
        if self._is_seeded():
            return
        seed(model)
        self.save(model.drain_journal())
        self.save([_SEEDED])

    def load_into(self, model: MiniSqlModel) -> None:
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT kind, k1, k2, k3, n FROM model_counts").fetchall()
            deltas = conn.execute(
                "SELECT head, name, delta, accumulated FROM ranker_delta"
            ).fetchall()
        for kind, key1, key2, key3, count in rows:
            model.apply_count(kind, key1, key2, key3, int(count))
        model.ranker.import_deltas(deltas)

    def save(self, entries: Iterable[JournalEntry]) -> None:
        rows = list(entries)
        if not rows:
            return
        with closing(self._connect()) as conn:
            conn.executemany(_UPSERT, rows)
            conn.commit()

    def save_ranker(self, deltas: Sequence[tuple[str, str, float, float]]) -> None:
        if not deltas:
            return
        with closing(self._connect()) as conn:
            conn.executemany(
                "INSERT INTO ranker_delta (head, name, delta, accumulated) VALUES (?, ?, ?, ?) "
                "ON CONFLICT (head, name) DO UPDATE SET "
                "delta = excluded.delta, accumulated = excluded.accumulated",
                [(head, name, float(delta), float(acc)) for head, name, delta, acc in deltas],
            )
            conn.commit()

    def log_event(self, kind: str, payload: dict[str, Any]) -> None:
        """Append one user-feedback event; the oldest are dropped past ``MAX_EVENTS``."""
        try:
            with closing(self._connect()) as conn:
                cursor = conn.execute(
                    "INSERT INTO event_log (created_at, kind, payload) "
                    "VALUES (datetime('now'), ?, ?)",
                    (kind, json.dumps(payload)),
                )
                conn.execute(
                    "DELETE FROM event_log WHERE id <= ?", (cursor.lastrowid - MAX_EVENTS,)
                )
                conn.commit()
        except sqlite3.Error:
            pass  # Logging is best effort and must never interrupt typing.

    def events(self) -> list[tuple[str, dict[str, Any]]]:
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT kind, payload FROM event_log ORDER BY id").fetchall()
        return [(kind, json.loads(payload)) for kind, payload in rows]

    def _is_seeded(self) -> bool:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT 1 FROM model_counts WHERE kind = 'm' AND k1 = 'seeded'"
            ).fetchone()
        return row is not None
