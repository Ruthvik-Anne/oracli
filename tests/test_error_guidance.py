from __future__ import annotations

from oracli.error_catalog import ErrorEntry, format_guidance
from oracli.error_guidance import parse_error


def test_parse_oracle_error_removes_driver_help_line() -> None:
    raw = (
        "ORA-00942: table or view does not exist\n"
        "Help: https://docs.oracle.com/error-help/db/ora-00942/"
    )

    parsed = parse_error(raw, statement="select * from employes;", offset=18)

    assert parsed.codes == ("ORA-00942",)
    assert parsed.primary_code == "ORA-00942"
    assert parsed.line_number == 1
    assert "Help:" not in parsed.raw_text
    assert parsed.raw_text == "ORA-00942: table or view does not exist"


def test_parse_error_computes_multiline_line_number_from_offset() -> None:
    statement = "select employee_id,\n       last_name\n  from employes;"
    # offset is one-based; point at "employes" on line 3
    offset = statement.index("employes") + 1
    parsed = parse_error(
        "ORA-00942: table or view does not exist", statement=statement, offset=offset
    )

    assert parsed.line_number == 3


def test_parse_error_handles_plsql_error_chain() -> None:
    raw = (
        "ORA-06550: line 4, column 3:\n"
        "PLS-00201: identifier 'MISSING_PROC' must be declared\n"
        "ORA-06550: line 4, column 3:\n"
        "PL/SQL: Statement ignored"
    )

    parsed = parse_error(raw)

    assert parsed.codes == ("ORA-06550", "PLS-00201", "ORA-06550")
    assert parsed.primary_code == "ORA-06550"
    assert parsed.distinct_codes() == ("ORA-06550", "PLS-00201")
    assert parsed.line_number == 4
    assert parsed.raw_text == raw.strip()


def test_parse_error_without_code_preserves_message() -> None:
    parsed = parse_error("some driver failure without an Oracle code")

    assert parsed.codes == ()
    assert parsed.primary_code is None
    assert parsed.raw_text == "some driver failure without an Oracle code"


def test_format_guidance_is_compact_and_points_to_full_help() -> None:
    entry = ErrorEntry(
        code="ORA-00942",
        family="ORA",
        title="Table or view does not exist",
        category="object resolution",
        cause="Oracle could not resolve the object name in your current schema.",
        actions=(
            "Check the spelling and the current schema.",
            "Look in ALL_TABLES for the object under another owner.",
        ),
        docs_url="https://docs.oracle.com/error-help/db/ora-00942/",
        keywords="table missing",
    )

    lines = format_guidance(entry)

    assert lines[0] == "  ORA-00942 · Table or view does not exist"
    assert any(line.startswith("  Why:") for line in lines)
    assert any("Check the spelling" in line for line in lines)
    assert any("Docs:" in line and entry.docs_url in line for line in lines)
    assert any("HELP ORA-00942" in line for line in lines)


def test_format_full_help_lists_all_actions() -> None:
    entry = ErrorEntry(
        code="ORA-00942",
        family="ORA",
        title="Table or view does not exist",
        category="object resolution",
        cause="Oracle could not resolve the object name in your current schema.",
        actions=("First action.", "Second action.", "Third action."),
        docs_url=None,
        keywords="",
    )

    text = "\n".join(format_guidance(entry, full=True))

    assert "First action." in text
    assert "Second action." in text
    assert "Third action." in text
    assert "Docs:" not in text
