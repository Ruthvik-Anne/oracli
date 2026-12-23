"""Build the bundled read-only SQLite error catalog.

Usage::

    python tools/build_catalog.py

Reads ``catalog/errors.json`` and writes ``src/oracli/data/error_catalog.db``.
The SQLite file contains one normalized ``errors`` table plus a standalone
FTS5 table used for plain-English searches. The build is deterministic: the
same JSON produces the same rows and the read-only attribute is applied last.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "catalog" / "errors.json"
TARGET = ROOT / "src" / "oracli" / "data" / "error_catalog.db"

CODE_RE = re.compile(r"^(ORA|PLS|SP2)-(\d{4,5})$")
DOCS_URL = "https://docs.oracle.com/error-help/db/{code}/"

_SCHEMA = """
CREATE TABLE errors (
    code TEXT PRIMARY KEY,
    family TEXT NOT NULL,
    title TEXT NOT NULL,
    category TEXT NOT NULL,
    cause TEXT NOT NULL,
    actions TEXT NOT NULL,
    docs_url TEXT,
    keywords TEXT NOT NULL
);

CREATE VIRTUAL TABLE error_search USING fts5(
    code UNINDEXED,
    title,
    category,
    cause,
    actions,
    keywords,
    tokenize = 'porter unicode61'
);
"""


def load_entries(path: Path = SOURCE) -> list[dict[str, object]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, list) or not raw:
        raise SystemExit(f"{path}: expected a non-empty JSON list of error entries")

    seen: set[str] = set()
    entries: list[dict[str, object]] = []
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            raise SystemExit(f"{path}: entry #{index} is not an object")
        code = str(item.get("code", "")).strip().upper()
        match = CODE_RE.match(code)
        if not match:
            raise SystemExit(f"{path}: entry #{index} has invalid code {code!r}")
        if code in seen:
            raise SystemExit(f"{path}: duplicate code {code}")
        seen.add(code)

        actions = item.get("actions")
        if not isinstance(actions, list) or not actions:
            raise SystemExit(f"{path}: {code} needs at least one action")
        for field in ("title", "category", "cause"):
            value = item.get(field)
            if not isinstance(value, str) or not value.strip():
                raise SystemExit(f"{path}: {code} is missing {field}")

        entries.append(
            {
                "code": code,
                "family": match.group(1),
                "title": str(item["title"]).strip(),
                "category": str(item["category"]).strip(),
                "cause": str(item["cause"]).strip(),
                "actions": "\n".join(str(a).strip() for a in actions if str(a).strip()),
                "docs_url": str(item.get("docs_url") or DOCS_URL.format(code=code.lower())),
                "keywords": str(item.get("keywords", "")).strip(),
            }
        )
    return entries


def build(target: Path = TARGET, source: Path = SOURCE) -> int:
    entries = load_entries(source)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        # The previous build is read-only; clear that before replacing it.
        try:
            os.chmod(target, stat.S_IWRITE | stat.S_IREAD)
        except OSError:
            pass
        target.unlink()

    with sqlite3.connect(target) as conn:
        conn.executescript(_SCHEMA)
        conn.executemany(
            "INSERT INTO errors (code, family, title, category, cause, actions, docs_url, keywords) "
            "VALUES (:code, :family, :title, :category, :cause, :actions, :docs_url, :keywords)",
            entries,
        )
        conn.executemany(
            "INSERT INTO error_search (code, title, category, cause, actions, keywords) "
            "VALUES (:code, :title, :category, :cause, :actions, :keywords)",
            entries,
        )
        conn.execute("INSERT INTO error_search(error_search) VALUES ('optimize')")
        conn.commit()
        conn.execute("VACUUM")

    try:
        os.chmod(target, stat.S_IREAD)
    except OSError:
        pass
    return len(entries)


def main() -> int:
    count = build()
    print(f"Built {TARGET.relative_to(ROOT)} with {count} entries (read-only).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
