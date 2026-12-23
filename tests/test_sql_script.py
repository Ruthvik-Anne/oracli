from __future__ import annotations

import pytest

from oracli.sql_script import (
    IncompleteStatementError,
    PlusCommand,
    Slash,
    SqlStatement,
    split_interactive,
    split_script,
)


def test_single_line_sql_statement_drops_terminator() -> None:
    items = split_script("select 1 from dual;\n")

    assert items == [SqlStatement("select 1 from dual", line=1, is_plsql=False)]


def test_multiline_sql_statement_is_preserved_verbatim() -> None:
    script = "select employee_id,\n       last_name\n  from employees;\n"

    items = split_script(script)

    assert len(items) == 1
    assert isinstance(items[0], SqlStatement)
    assert items[0].text == "select employee_id,\n       last_name\n  from employees"
    assert items[0].line == 1


def test_semicolon_inside_string_or_comment_does_not_terminate() -> None:
    script = (
        "select ';' as semi, q'[a;b]' as quoted\n"
        "  from dual; -- trailing comment ;\n"
    )

    items = split_script(script)

    assert len(items) == 1
    assert isinstance(items[0], SqlStatement)
    assert items[0].text == (
        "select ';' as semi, q'[a;b]' as quoted\n  from dual"
    )


def test_plsql_block_uses_slash_terminator_and_keeps_internal_semicolons() -> None:
    script = (
        "declare\n"
        "  n number := 0;\n"
        "begin\n"
        "  n := n + 1;\n"
        "end;\n"
        "/\n"
    )

    items = split_script(script)

    assert items == [SqlStatement(script.rsplit("/", 1)[0].strip(), line=1, is_plsql=True)]


def test_create_procedure_is_plsql_but_create_table_is_sql() -> None:
    script = (
        "create or replace procedure p as\n"
        "begin\n"
        "  null;\n"
        "end;\n"
        "/\n"
        "create table t (id number);\n"
    )

    items = split_script(script)

    assert [item.is_plsql for item in items if isinstance(item, SqlStatement)] == [
        True,
        False,
    ]


def test_incomplete_script_statement_is_an_error() -> None:
    with pytest.raises(IncompleteStatementError) as info:
        split_script("select 1\nfrom dual\n")

    assert info.value.line == 1
    assert "select 1" in info.value.text


def test_incomplete_plsql_script_block_is_an_error() -> None:
    with pytest.raises(IncompleteStatementError) as info:
        split_script("begin\n  null;\nend;\n")

    assert info.value.line == 1


def test_interactive_mode_executes_unterminated_sql() -> None:
    items = split_interactive("select 1 from dual")

    assert items == [SqlStatement("select 1 from dual", line=1, is_plsql=False)]


def test_interactive_mode_executes_unterminated_plsql() -> None:
    items = split_interactive("begin\n  dbms_output.put_line('hi');\nend;")

    assert len(items) == 1
    assert isinstance(items[0], SqlStatement)
    assert items[0].is_plsql is True


def test_sqlplus_commands_are_parsed_when_no_sql_buffer_is_open() -> None:
    script = (
        "set serveroutput on\n"
        "define dept = 50\n"
        "prompt Loading &dept;\n"
        "@load_emps.sql 50\n"
        "@@more.sql\n"
        "desc employees\n"
    )

    items = split_script(script)

    assert items == [
        PlusCommand(name="SET", argument="serveroutput on", raw="set serveroutput on", line=1),
        PlusCommand(name="DEFINE", argument="dept = 50", raw="define dept = 50", line=2),
        PlusCommand(name="PROMPT", argument="Loading &dept;", raw="prompt Loading &dept;", line=3),
        PlusCommand(name="@", argument="load_emps.sql 50", raw="@load_emps.sql 50", line=4),
        PlusCommand(name="@@", argument="more.sql", raw="@@more.sql", line=5),
        PlusCommand(name="DESCRIBE", argument="employees", raw="desc employees", line=6),
    ]


def test_set_transaction_is_sql_not_sqlplus_set() -> None:
    items = split_script("set transaction read only;\n")

    assert items == [
        SqlStatement("set transaction read only", line=1, is_plsql=False)
    ]


def test_blank_and_comment_lines_are_ignored_between_statements() -> None:
    script = (
        "\n"
        "-- a line comment\n"
        "rem a SQL*Plus remark\n"
        "/* block\n"
        "   comment */\n"
        "select 1 from dual;\n"
        "\n"
    )

    items = split_script(script)

    assert items == [SqlStatement("select 1 from dual", line=6, is_plsql=False)]


def test_leading_block_comment_on_statement_line_is_preserved() -> None:
    script = "/* lead */ select 1 from dual;\n"

    items = split_script(script)

    assert items == [
        SqlStatement("/* lead */ select 1 from dual", line=1, is_plsql=False)
    ]


def test_slash_after_completed_sql_is_a_buffer_rerun_item() -> None:
    script = "select 1 from dual;\n/\n"

    items = split_script(script)

    assert items == [
        SqlStatement("select 1 from dual", line=1, is_plsql=False),
        Slash(line=2),
    ]


def test_slash_executes_a_pending_sql_buffer_without_semicolon() -> None:
    items = split_script("select 1\nfrom dual\n/\n")

    assert items == [
        SqlStatement("select 1\nfrom dual", line=1, is_plsql=False),
    ]


def test_two_statements_keep_their_source_line_numbers() -> None:
    items = split_script("select 1 from dual;\n\nselect 2\nfrom dual;\n")

    assert items == [
        SqlStatement("select 1 from dual", line=1, is_plsql=False),
        SqlStatement("select 2\nfrom dual", line=3, is_plsql=False),
    ]


def test_crlf_line_endings_are_normalized() -> None:
    items = split_script("select 1\r\nfrom dual;\r\n")

    assert items == [SqlStatement("select 1\nfrom dual", line=1, is_plsql=False)]


def test_interactive_slash_alone_reruns_buffer() -> None:
    assert split_interactive("/") == [Slash(line=1)]
