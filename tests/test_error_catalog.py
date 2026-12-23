from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from oracli.error_catalog import ErrorCatalog, normalize_code


@pytest.fixture(scope="module")
def catalog() -> ErrorCatalog:
    return ErrorCatalog()


def test_normalize_code_variants() -> None:
    assert normalize_code("ORA-00942") == "ORA-00942"
    assert normalize_code("ora-942") == "ORA-00942"
    assert normalize_code("ORA 942") == "ORA-00942"
    assert normalize_code("942") == "ORA-00942"
    assert normalize_code("pls-201") == "PLS-00201"
    assert normalize_code("sp2-640") == "SP2-0640"
    assert normalize_code("not a code") is None
    assert normalize_code("") is None


def test_catalog_exposes_bundled_ora_guidance(catalog: ErrorCatalog) -> None:
    entry = catalog.get("ORA-00942")

    assert entry is not None
    assert entry.code == "ORA-00942"
    assert "table" in entry.title.lower()
    assert "schema" in entry.cause.lower() or "object" in entry.cause.lower()
    assert len(entry.actions) >= 2
    assert entry.docs_url == "https://docs.oracle.com/error-help/db/ora-00942/"
    assert entry.category == "object resolution"


def test_get_accepts_unnormalized_codes(catalog: ErrorCatalog) -> None:
    assert catalog.get("ora-942") == catalog.get("ORA-00942")
    assert catalog.get("ORA-99999") is None


def test_lookup_returns_plsql_and_sqlplus_entries(catalog: ErrorCatalog) -> None:
    assert catalog.get("PLS-00201") is not None
    assert catalog.get("SP2-0640") is not None


def test_full_text_search_finds_table_not_found(catalog: ErrorCatalog) -> None:
    results = catalog.search("table does not exist", limit=5)

    assert results
    assert results[0].code == "ORA-00942"


def test_full_text_search_finds_invalid_identifier(catalog: ErrorCatalog) -> None:
    codes = [entry.code for entry in catalog.search("invalid identifier", limit=5)]

    assert "ORA-00904" in codes


def test_full_text_search_survives_fts_punctuation(catalog: ErrorCatalog) -> None:
    # FTS5 syntax characters must not leak into MATCH expressions.
    results = catalog.search('"\'* () : AND OR NOT -badge', limit=5)
    assert isinstance(results, list)


def test_search_by_code_prefix(catalog: ErrorCatalog) -> None:
    codes = [entry.code for entry in catalog.search("ORA-0094", limit=10)]

    assert "ORA-00942" in codes
    assert "ORA-00947" in codes


def test_catalog_fts_table_is_present(catalog: ErrorCatalog) -> None:
    with sqlite3.connect(catalog.path) as conn:
        sql = conn.execute(
            "select sql from sqlite_master where name = 'error_search'"
        ).fetchone()
    assert sql is not None
    assert "fts5" in sql[0].lower()


def test_catalog_is_opened_read_only(catalog: ErrorCatalog) -> None:
    with sqlite3.connect(catalog.path) as conn:
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("create table should_fail (id integer)")
