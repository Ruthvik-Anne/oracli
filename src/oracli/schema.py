"""In-memory schema snapshot for completion.

The live Oracle connection is used only to *build* or *fill in* a snapshot, and
only while no statement is running. Completion and auto-correction read the
snapshot objects and never touch ``oracledb`` objects. This module keeps that
boundary explicit.

Table names are read when the session starts. The columns of a table are read
the first time completion or auto-correction needs them, so large schemas stay
quick to open.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace

__all__ = [
    "ColumnInfo",
    "TableInfo",
    "SchemaSnapshot",
    "SchemaCache",
    "normalize_object_name",
    "load_schema_snapshot",
    "load_table_columns",
]


def normalize_object_name(name: str) -> str:
    """Return an unquoted Oracle name in uppercase, as stored in the catalog."""
    text = str(name or "").strip()
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        return text[1:-1].replace('""', '"')
    return text.upper()


@dataclass(frozen=True)
class ColumnInfo:
    name: str
    data_type: str = ""
    nullable: bool = True

    @property
    def display_type(self) -> str:
        return self.data_type


@dataclass(frozen=True)
class TableInfo:
    name: str
    kind: str = "table"  # table | view | synonym | cte
    columns: tuple[ColumnInfo, ...] = ()
    owner: str = ""

    def column(self, name: str) -> ColumnInfo | None:
        target = normalize_object_name(name)
        for column in self.columns:
            if column.name.upper() == target:
                return column
        return None

    @property
    def qualified_name(self) -> str:
        return f"{self.owner}.{self.name}" if self.owner else self.name


@dataclass
class SchemaSnapshot:
    """Names visible to the current user, ready for completion."""

    owner: str = ""
    tables: dict[str, TableInfo] = field(default_factory=dict)
    synonyms: dict[str, str] = field(default_factory=dict)
    loaded: bool = False
    error: str | None = None
    # Tables whose columns have been read (or attempted) for this snapshot.
    column_loaded: set[str] = field(default_factory=set)
    # Objects outside the user's own schema (HR.EMPLOYEES, PUBLIC synonyms),
    # described on first use and keyed by the name as typed.
    remote: dict[str, TableInfo] = field(default_factory=dict)
    # Cached answers to "does any visible table have a column with this name?"
    column_lookup: dict[str, bool] = field(default_factory=dict)
    # Every column name the user can see, fetched once by the background lookup.
    visible_columns: frozenset[str] | None = None
    # Tables and views other users let us see, by owner (background lookup).
    foreign: dict[str, tuple[str, ...]] | None = None

    def add_table(self, table: TableInfo) -> None:
        self.tables[table.name.upper()] = table

    def set_columns(self, name: str, columns: tuple[ColumnInfo, ...]) -> None:
        key = normalize_object_name(name)
        self.column_loaded.add(key)
        table = self.tables.get(key)
        if table is not None:
            self.tables[key] = replace(table, columns=tuple(columns))

    def add_remote(self, name: str, columns: tuple[ColumnInfo, ...]) -> None:
        key = normalize_object_name(name)
        self.remote[key] = TableInfo(name=key, kind="table", columns=tuple(columns))

    def resolve(self, name: str) -> TableInfo | None:
        key = normalize_object_name(name)
        table = self.tables.get(key)
        if table is not None:
            return table
        target = self.synonyms.get(key)
        if target:
            return self.tables.get(normalize_object_name(target))
        return self.remote.get(key)

    def table_names(self) -> list[str]:
        return sorted(self.tables)

    def all_columns(self) -> list[ColumnInfo]:
        seen: set[str] = set()
        result: list[ColumnInfo] = []
        for table in self.tables.values():
            for column in table.columns:
                if column.name not in seen:
                    seen.add(column.name)
                    result.append(column)
        return result

    def search_columns(self, prefix: str, *, limit: int = 200) -> list[ColumnInfo]:
        target = prefix.upper()
        result: list[ColumnInfo] = []
        seen: set[str] = set()
        for table in self.tables.values():
            for column in table.columns:
                if column.name in seen:
                    continue
                if column.name.upper().startswith(target):
                    seen.add(column.name)
                    result.append(column)
                    if len(result) >= limit:
                        return result
        return result

    def is_known_word(self, word: str) -> bool:
        key = normalize_object_name(word)
        if key in self.tables or key in self.synonyms:
            return True
        for table in self.tables.values():
            if table.column(key) is not None:
                return True
        return False


class SchemaCache:
    """Holds the current snapshot and knows when it must be refreshed."""

    def __init__(self) -> None:
        self.snapshot = SchemaSnapshot()
        self._dirty = True

    @property
    def dirty(self) -> bool:
        return self._dirty

    def mark_dirty(self) -> None:
        self._dirty = True

    def update(self, snapshot: SchemaSnapshot) -> None:
        self.snapshot = snapshot
        self._dirty = False

    def fail(self, error: str) -> None:
        # Keep any previous names; completion should degrade, not disappear.
        self.snapshot = SchemaSnapshot(
            owner=self.snapshot.owner,
            tables=self.snapshot.tables,
            synonyms=self.snapshot.synonyms,
            loaded=self.snapshot.loaded,
            error=error,
            column_loaded=self.snapshot.column_loaded,
            remote=self.snapshot.remote,
            column_lookup=self.snapshot.column_lookup,
            visible_columns=self.snapshot.visible_columns,
            foreign=self.snapshot.foreign,
        )
        self._dirty = False

    def get(self) -> SchemaSnapshot:
        return self.snapshot


def load_schema_snapshot(db: "object") -> SchemaSnapshot:
    """Build the table list for completion from the connected user's own objects.

    Only ``USER_*`` dictionary views are read, so this works for ordinary
    accounts without extra privileges. Columns are not read here; see
    :func:`load_table_columns`.
    """
    from oracli.db import Database

    assert isinstance(db, Database)
    snapshot = SchemaSnapshot(owner=(db.username or "").upper())
    try:
        for (table_name,) in db.execute(
            "select table_name from user_tables order by table_name"
        ).rows:
            snapshot.add_table(
                TableInfo(name=str(table_name).upper(), kind="table", owner=snapshot.owner)
            )
    except Exception as exc:
        snapshot.error = str(exc)
    try:
        for (view_name,) in db.execute(
            "select view_name from user_views order by view_name"
        ).rows:
            snapshot.add_table(
                TableInfo(name=str(view_name).upper(), kind="view", owner=snapshot.owner)
            )
    except Exception as exc:
        snapshot.error = snapshot.error or str(exc)
    try:
        for synonym, _owner, table_name in db.execute(
            "select synonym_name, table_owner, table_name from user_synonyms "
            "order by synonym_name"
        ).rows:
            syn = str(synonym).upper()
            snapshot.add_table(TableInfo(name=syn, kind="synonym", owner=snapshot.owner))
            snapshot.synonyms[syn] = str(table_name).upper()
    except Exception as exc:
        snapshot.error = snapshot.error or str(exc)
    snapshot.loaded = True
    return snapshot


def load_table_columns(db: "object", table_name: str) -> tuple[ColumnInfo, ...]:
    """Describe a table, view or synonym the same way ``DESC`` does.

    Uses ``Database.describe``, so owner-qualified names, private synonyms and
    PUBLIC synonyms resolve exactly as they do for ``DESC``.
    """
    rows = db.describe(table_name)  # type: ignore[attr-defined]
    return tuple(
        ColumnInfo(
            name=str(name).upper(),
            data_type=str(type_text or ""),
            nullable=str(null_text or "").upper() != "NOT NULL",
        )
        for name, null_text, type_text in rows
    )
