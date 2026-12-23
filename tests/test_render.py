from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from oracli.render import _fit_widths, format_scalar, render_describe, render_table


def texts(lines) -> list[str]:
    return [text for text, _ in lines]


def test_format_scalar_maps_oracle_values_to_sqlplus_text() -> None:
    assert format_scalar(None) == ""
    assert format_scalar(None, null_text="(null)") == "(null)"
    assert format_scalar(True) == "TRUE"
    assert format_scalar(False) == "FALSE"
    assert format_scalar(datetime(2026, 12, 21, 9, 30)) == "2026-12-21 09:30:00"
    assert format_scalar(date(2026, 12, 21)) == "2026-12-21"
    assert format_scalar(Decimal("1.50")) == "1.50"


def test_empty_result_renders_no_lines() -> None:
    assert render_table(["A"], []) == []


def test_table_has_heading_rule_and_right_aligned_numbers() -> None:
    lines = render_table(["ID", "NAME"], [(1, "Ada"), (22, "Grace")])

    assert texts(lines) == ["ID NAME", "-- -----", " 1 Ada", "22 Grace"]
    assert lines[0][1] == "bold"
    assert lines[1][1] == "dim"
    assert lines[2][1] is None


def test_heading_can_be_suppressed() -> None:
    lines = render_table(["ID"], [(1,)], heading=False)

    assert texts(lines) == [" 1"]


def test_pagesize_zero_disables_heading_and_page_breaks() -> None:
    lines = render_table(["N"], [(i,) for i in range(10)], pagesize=0)

    assert "N" not in texts(lines)
    assert len(lines) == 10


def test_pagesize_repeats_heading_between_pages() -> None:
    # pagesize 5 leaves two data lines per page (heading, rule and blank line).
    lines = render_table(["N"], [(i,) for i in range(5)], pagesize=5)

    assert texts(lines).count("N") == 3
    assert texts(lines).count("") == 2


def test_continuous_mode_never_breaks_pages() -> None:
    lines = render_table(["N"], [(i,) for i in range(20)], pagesize=5, continuous=True)

    assert texts(lines).count("N") == 1
    assert "" not in texts(lines)


def test_max_width_narrows_columns_and_wraps_long_cells() -> None:
    lines = render_table(
        ["COL_A", "COL_B"],
        [("a" * 30, "b" * 30)],
        max_width=24,
        continuous=True,
    )

    assert all(len(text) <= 24 for text, _ in lines)
    joined = "".join(text.replace(" ", "") for text, _ in lines)
    assert joined.count("a") == 30
    assert joined.count("b") == 30


def test_max_width_leaves_narrow_tables_untouched() -> None:
    wide = render_table(["A"], [("xyz",)], max_width=80)
    plain = render_table(["A"], [("xyz",)])

    assert wide == plain


def test_fit_widths_respects_limit_and_single_column() -> None:
    assert _fit_widths([50], 10) == [10]
    fitted = _fit_widths([30, 30, 30], 40)
    assert sum(fitted) + 2 <= 40
    assert all(width >= 1 for width in fitted)


def test_describe_uses_sqlplus_columns_and_expands_wide_names() -> None:
    lines = render_describe(
        [
            ("EMPLOYEE_ID", "NOT NULL", "NUMBER(6)"),
            ("A_VERY_LONG_COLUMN_NAME_THAT_EXCEEDS_THE_DEFAULT_WIDTH_OF_FORTY_ONE", "", "VARCHAR2(4000)"),
        ]
    )

    header, rule = lines[0][0], lines[1][0]
    assert header.startswith(" Name")
    assert "Null?" in header and header.rstrip().endswith("Type")
    assert set(rule.replace(" ", "")) == {"-"}
    assert len(lines) == 4
    assert "NOT NULL" in lines[2][0]
    assert "VARCHAR2(4000)" in lines[3][0]
