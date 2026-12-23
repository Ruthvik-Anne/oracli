"""Background column lookups for completion and auto-correction.

The engine's connection is busy while a statement runs, so lookups use a second
connection owned by one worker thread. The worker never touches the schema
snapshot: it queues results, and the UI thread applies them with
``Engine.apply_lookup_results``. That keeps one writer per snapshot.
"""

from __future__ import annotations

import queue
import threading
from typing import Any, Callable

from oracli.schema import load_table_columns

__all__ = ["ColumnLookup", "ALL_COLUMN_NAMES_SQL", "VISIBLE_COLUMN_SQL"]

VISIBLE_COLUMN_SQL = (
    "select table_name from all_tab_columns where column_name = :1 and rownum <= 1"
)

ALL_COLUMN_NAMES_SQL = "select distinct column_name from all_tab_columns"

OTHER_OBJECTS_SQL = (
    "select owner, table_name from all_tables where owner <> user "
    "union all select owner, view_name from all_views where owner <> user"
)

_STOP = object()


class ColumnLookup:
    """One worker thread that answers column and visibility questions."""

    def __init__(
        self,
        open_connection: Callable[[], Any],
        *,
        on_ready: Callable[[], None] | None = None,
    ) -> None:
        self._open = open_connection
        self._on_ready = on_ready
        self._queue: queue.Queue[Any] = queue.Queue()
        self._lock = threading.Lock()
        self._pending: dict[tuple[int, str, str], Any] = {}
        self._results: list[tuple[Any, str, str, Any]] = []
        self._closed = False
        self._thread = threading.Thread(target=self._run, name="oracli-lookup", daemon=True)
        self._thread.start()

    def request(self, snapshot: Any, kind: str, key: str) -> bool:
        """Queue one lookup; returns False when it is already pending or closed."""
        token = (id(snapshot), kind, key)
        with self._lock:
            if self._closed or token in self._pending:
                return False
            # Hold the snapshot so its id cannot be reused while queued.
            self._pending[token] = snapshot
        self._queue.put((token, snapshot, kind, key))
        return True

    def take_results(self) -> list[tuple[Any, str, str, Any]]:
        with self._lock:
            results, self._results = self._results, []
        return results

    def close(self, timeout: float = 1.0) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        self._queue.put(_STOP)
        if threading.current_thread() is not self._thread:
            self._thread.join(timeout)

    def _run(self) -> None:
        connection: Any = None
        try:
            while True:
                item = self._queue.get()
                if item is _STOP:
                    break
                token, snapshot, kind, key = item
                try:
                    if connection is None:
                        connection = self._open()
                    value: Any = _answer(connection, kind, key)
                except Exception:
                    value = () if kind in ("columns", "all_columns", "all_objects") else False
                    connection = _discard(connection)
                with self._lock:
                    self._pending.pop(token, None)
                    self._results.append((snapshot, kind, key, value))
                if self._on_ready is not None:
                    try:
                        self._on_ready()
                    except Exception:
                        pass
        finally:
            _discard(connection)


def _answer(connection: Any, kind: str, key: str) -> Any:
    if kind == "columns":
        return load_table_columns(connection, key)
    if kind == "all_objects":
        owners: dict[str, list[str]] = {}
        for owner, name in connection.query_rows(OTHER_OBJECTS_SQL):
            owners.setdefault(str(owner).upper(), []).append(str(name).upper())
        return {owner: tuple(sorted(names)) for owner, names in owners.items()}
    if kind == "all_columns":
        rows = connection.query_rows(ALL_COLUMN_NAMES_SQL)
        return frozenset(str(row[0]).upper() for row in rows)
    rows = connection.query_rows(VISIBLE_COLUMN_SQL, [key])
    return bool(rows)


def _discard(connection: Any) -> None:
    if connection is not None:
        try:
            connection.close()
        except Exception:
            pass
    return None
