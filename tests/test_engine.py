from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from oracli.db import ExecutionError, ExecutionResult, classify_statement
from oracli.encountered_errors import EncounteredErrorStore
from oracli.engine import Engine
from oracli.error_catalog import ErrorCatalog
from oracli.history import SQLiteHistory
from oracli.knowledge import ErrorAdvisor
from oracli.model import MiniSqlModel
from oracli.output import Transcript


class FakeDB:
    def __init__(self, name: str = "HR", *, version: str = "21.0.0.0.0") -> None:
        self.username = name
        self.version = version
        self.dsn = "XE"
        self.calls: list[tuple[str, bool, bool]] = []
        self.results: dict[str, ExecutionResult] = {}
        self.errors: dict[str, ExecutionError] = {}
        self.describe_rows: list[tuple[str, str, str]] = [
            ("EMPLOYEE_ID", "NOT NULL", "NUMBER(6)"),
            ("LAST_NAME", "", "VARCHAR2(25)"),
        ]
        self.commits = 0
        self.rollbacks = 0
        self.closed = False
        self.autocommit = False

    def set_autocommit(self, enabled: bool) -> None:
        self.autocommit = bool(enabled)

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1

    def close(self) -> None:
        self.closed = True

    def describe(self, name: str) -> list[tuple[str, str, str]]:
        if name.upper() in ("MISSING", "NO_SUCH"):
            return []
        return list(self.describe_rows)

    def execute(
        self, statement: str, *, is_plsql: bool = False, server_output: bool = False
    ) -> ExecutionResult:
        self.calls.append((statement, is_plsql, server_output))
        if statement in self.errors:
            raise self.errors[statement]
        if statement in self.results:
            return self.results[statement]
        low = " ".join(statement.lower().split())
        if low.startswith("select") and "from no_rows" in low:
            return ExecutionResult("query", "SELECT", ["X"], [], 0)
        if low.startswith("select") and "from dual" in low and "raise" not in low:
            return ExecutionResult("query", "SELECT", ["N"], [(1,)], 1)
        if low.startswith("select"):
            return ExecutionResult(
                "query", "SELECT", ["ID", "NAME"], [(1, "Ada"), (2, "Grace")], 2
            )
        if low.startswith("begin") or low.startswith("declare"):
            return ExecutionResult(
                "plsql",
                "PLSQL",
                feedback_text="PL/SQL procedure successfully completed.",
                dbms_output=["hello", "world"],
            )
        kind, verb, completion = classify_statement(statement, is_plsql)
        if kind == "dml":
            return ExecutionResult("dml", verb, rowcount=2, feedback_text=None)
        return ExecutionResult(kind, verb, feedback_text=completion)


class Prompter:
    def __init__(self, *answers: str | None) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[str, bool]] = []

    def __call__(self, prompt: str, *, hide: bool = False) -> str | None:
        self.calls.append((prompt, hide))
        if not self.answers:
            return None
        return self.answers.pop(0)


def make_engine(
    tmp_path: Path,
    db: Any = None,
    *,
    prompter: Any = None,
    history: SQLiteHistory | None = None,
    advisor: ErrorAdvisor | None = None,
    **kwargs: Any,
):
    captured: list[tuple[str, str | None]] = []
    transcript = Transcript(
        sink=lambda text, style: captured.append((text, style)),
    )
    engine = Engine(
        db if db is not None else FakeDB(),
        transcript=transcript,
        history=history,
        advisor=advisor,
        prompter=prompter,
        cwd=tmp_path,
        **kwargs,
    )
    return engine, captured


def out(captured: list[tuple[str, str | None]]) -> str:
    return "\n".join(text for text, _ in captured)


def advisor_with_store(tmp_path: Path, *, catalog: bool = True) -> ErrorAdvisor:
    store = EncounteredErrorStore(tmp_path / "encountered.db")
    cat = ErrorCatalog() if catalog else None
    return ErrorAdvisor(cat, store)


# -- basic execution ---------------------------------------------------------


def test_query_renders_table_and_feedback(tmp_path: Path) -> None:
    engine, captured = make_engine(tmp_path)
    engine.run_interactive("select * from dual;")
    text = out(captured)
    assert "N" in text
    assert "1" in text
    assert "1 row selected." in text
    assert "select * from dual;" not in text  # the editor echo is not repeated
    assert engine.last_executed_statement == "select * from dual"


def test_zero_rows_feedback(tmp_path: Path) -> None:
    engine, captured = make_engine(tmp_path)
    engine.run_interactive("select * from no_rows;")
    assert out(captured) == "no rows selected."


def test_dml_feedback_uses_affected_row_count(tmp_path: Path) -> None:
    engine, captured = make_engine(tmp_path)
    engine.run_interactive("insert into t values (1);")
    assert "2 rows created." in out(captured)


def test_plsql_prints_dbms_output_before_completion_feedback(tmp_path: Path) -> None:
    engine, captured = make_engine(tmp_path)
    engine.run_interactive("begin\n  null;\nend;\n/")
    text = out(captured)
    assert text.index("hello") < text.index("PL/SQL procedure successfully completed.")


@pytest.mark.parametrize(
    "text",
    ["select * from dual", "select * from dual;\nselect 1 from dual", "begin\n  null;\nend"],
)
def test_missing_semicolon_is_an_error_and_nothing_runs(tmp_path: Path, text: str) -> None:
    engine, captured = make_engine(tmp_path)
    engine.run_interactive(text)
    assert engine.db.calls == []
    assert "Missing semicolon" in out(captured)


@pytest.mark.parametrize(
    "text",
    [
        "select * from dual;",
        "select * from dual; -- note",
        "select * from dual\n/",
        "begin\n  null;\nend;",
        "begin\n  null;\nend;\n/",
    ],
)
def test_terminated_statements_run(tmp_path: Path, text: str) -> None:
    engine, captured = make_engine(tmp_path)
    engine.run_interactive(text)
    assert engine.db.calls
    assert "Missing semicolon" not in out(captured)


def test_commands_need_no_semicolon(tmp_path: Path) -> None:
    engine, captured = make_engine(tmp_path)
    engine.run_interactive("set pagesize 20")
    engine.run_interactive("desc employees")
    assert "Missing semicolon" not in out(captured)


def test_multiple_editor_statements_all_execute(tmp_path: Path) -> None:
    engine, captured = make_engine(tmp_path)
    engine.run_interactive("select * from dual;\nselect * from employees;")
    text = out(captured)
    assert "1 row selected." in text
    assert "2 rows selected." in text
    assert len(engine.db.calls) == 2


def test_whole_submission_is_stored_as_one_history_entry(tmp_path: Path) -> None:
    history = SQLiteHistory(tmp_path / "history.db")
    engine, _ = make_engine(tmp_path, history=history)
    statement = "select *\nfrom dual;"
    engine.run_interactive(statement)
    assert history.latest() == statement


def test_model_learns_from_successful_statements(tmp_path: Path) -> None:
    model = MiniSqlModel(corpus=[])
    engine, _ = make_engine(tmp_path, model=model)
    engine.run_interactive("select zeta from omega;")
    assert model.prior("ZETA") > 0
    assert model.next_score("FROM", "OMEGA") > 0


def test_model_does_not_learn_from_failed_statements(tmp_path: Path) -> None:
    db = FakeDB()
    db.errors["select broken from nope"] = ExecutionError(
        "ORA-00942: table or view does not exist"
    )
    model = MiniSqlModel(corpus=[])
    engine, _ = make_engine(tmp_path, db, model=model)
    engine.run_interactive("select broken from nope;")
    assert model.prior("BROKEN") == 0.0


def test_timing_prints_elapsed_line(tmp_path: Path) -> None:
    engine, captured = make_engine(tmp_path)
    engine.run_interactive("set timing on\nselect * from dual;")
    assert any(text.startswith("Elapsed: ") for text, _ in captured)


def test_autocommit_off_does_not_commit(tmp_path: Path) -> None:
    engine, _ = make_engine(tmp_path)
    engine.run_interactive("insert into t values (1);")
    assert engine.db.commits == 0


def test_autocommit_on_commits_after_dml(tmp_path: Path) -> None:
    engine, _ = make_engine(tmp_path)
    engine.run_interactive("set autocommit on\ninsert into t values (1);")
    assert engine.db.autocommit is True
    assert engine.db.commits == 1


def test_slash_reruns_last_sql_buffer(tmp_path: Path) -> None:
    engine, _ = make_engine(tmp_path)
    engine.run_interactive("select * from dual;")
    engine.run_interactive("/")
    assert [call[0] for call in engine.db.calls] == [
        "select * from dual",
        "select * from dual",
    ]


def test_slash_without_buffer_reports_sp2_0107(tmp_path: Path) -> None:
    engine, captured = make_engine(tmp_path)
    engine.run_interactive("/")
    assert "SP2-0107: Nothing to run." in out(captured)


def test_f3_state_tracks_last_executed_statement_even_if_it_failed(tmp_path: Path) -> None:
    db = FakeDB()
    db.errors["select broken from nope"] = ExecutionError(
        "ORA-00942: table or view does not exist"
    )
    engine, _ = make_engine(tmp_path, db)
    engine.run_interactive("select broken from nope;")
    assert engine.last_executed_statement == "select broken from nope"


def test_execute_wraps_plsql_call_without_changing_sql_buffer(tmp_path: Path) -> None:
    engine, captured = make_engine(tmp_path)
    engine.run_interactive("select * from dual;")
    engine.run_interactive("exec dbms_output.put_line('hi')")
    statement, is_plsql, _ = engine.db.calls[-1]
    assert statement == "BEGIN dbms_output.put_line('hi'); END;"
    assert is_plsql is True
    assert engine.last_sql_buffer == "select * from dual"
    assert "PL/SQL procedure successfully completed." in out(captured)


# -- errors and guidance -----------------------------------------------------


def test_bundled_error_guidance_is_compact_and_not_spooled(tmp_path: Path) -> None:
    db = FakeDB()
    db.errors["select * from no_table"] = ExecutionError(
        "ORA-00942: table or view does not exist\n"
        "Help: https://docs.oracle.com/error-help/db/ora-00942/"
    )
    advisor = advisor_with_store(tmp_path)
    engine, captured = make_engine(tmp_path, db, advisor=advisor)
    spool_path = tmp_path / "out.lst"
    engine.run_interactive(f"spool {spool_path}\nselect * from no_table;")
    text = out(captured)
    assert "ERROR at line 1:" in text
    assert "ORA-00942: table or view does not exist" in text
    assert "Help: https://docs.oracle.com/error-help" not in text
    assert "ORA-00942 ·" in text
    assert "Why:" in text
    assert "See all steps: HELP ORA-00942" in text
    assert "select * from no_table" in text
    spooled = spool_path.read_text(encoding="utf-8")
    assert "ORA-00942: table or view does not exist" in spooled
    assert "Why:" not in spooled
    assert "See all steps" not in spooled


def test_error_excerpt_marks_offset_column_on_second_line(tmp_path: Path) -> None:
    db = FakeDB()
    statement = "select *\nfrom no_table"
    db.errors[statement] = ExecutionError(
        "ORA-00942: table or view does not exist", offset=15
    )
    engine, captured = make_engine(tmp_path, db)
    engine.run_interactive(statement + ";")
    text = out(captured)
    assert "ERROR at line 2:" in text
    assert "from no_table" in text
    assert "     *" in text  # column 6 in the second line


def test_unknown_error_is_recorded_locally_for_later_enrichment(tmp_path: Path) -> None:
    db = FakeDB()
    raw = "ORA-20001: custom application failure"
    db.errors["begin raise_application_error(-20001, 'boom'); end;"] = ExecutionError(raw)
    advisor = advisor_with_store(tmp_path)
    engine, captured = make_engine(tmp_path, db, advisor=advisor)
    engine.run_interactive("begin raise_application_error(-20001, 'boom'); end;")
    text = out(captured)
    assert "ERROR at line 1:" in text
    assert raw in text
    assert "new Oracle error recorded" in text
    entry = advisor.store.get("ORA-20001")
    assert entry is not None
    assert entry.count == 1
    assert entry.oracle_message.startswith("ORA-20001: custom application failure")
    assert entry.enhanced_at is None

    engine.run_interactive("begin raise_application_error(-20001, 'boom'); end;")
    entry = advisor.store.get("ORA-20001")
    assert entry is not None and entry.count == 2


def test_unknown_error_is_recorded_even_when_guidance_display_is_off(tmp_path: Path) -> None:
    db = FakeDB()
    db.errors["select * from broken"] = ExecutionError("ORA-20002: strange failure")
    advisor = advisor_with_store(tmp_path)
    engine, captured = make_engine(
        tmp_path, db, advisor=advisor, show_guidance=False
    )
    engine.run_interactive("select * from broken;")
    assert "ORA-20002: strange failure" in out(captured)
    assert "new Oracle error recorded" not in out(captured)
    assert advisor.store.get("ORA-20002") is not None


def test_enriched_local_error_guidance_is_used_when_displayed(tmp_path: Path) -> None:
    db = FakeDB()
    db.errors["select * from broken"] = ExecutionError("ORA-20003: strange failure")
    advisor = advisor_with_store(tmp_path)
    advisor.store.record("ORA-20003", "ORA-20003: strange failure")
    advisor.store.enhance(
        "ORA-20003",
        title="Strange failure",
        cause="A locally learned explanation.",
        actions=["Do the local fix.", "Then rerun."],
        keywords="strange local",
        enhanced_by="test-ai",
    )
    engine, captured = make_engine(tmp_path, db, advisor=advisor)
    engine.run_interactive("select * from broken;")
    text = out(captured)
    assert "ORA-20003 · Strange failure" in text
    assert "Do the local fix." in text
    assert "Source: local enrichment (test-ai)" in text

    captured.clear()
    engine.run_interactive("help ORA-20003")
    help_text = out(captured)
    assert "A locally learned explanation." in help_text
    assert "1. Do the local fix." in help_text
    assert "2. Then rerun." in help_text


def test_sp2_error_uses_catalog_guidance(tmp_path: Path) -> None:
    advisor = advisor_with_store(tmp_path)
    engine, captured = make_engine(tmp_path, advisor=advisor)
    engine.run_interactive("bogus command here;")
    text = out(captured)
    assert 'SP2-0734: unknown command beginning "bogus comm..."' in text
    assert "SP2-0734 ·" in text


def test_not_connected_reports_sp2_0640(tmp_path: Path) -> None:
    captured: list[tuple[str, str | None]] = []
    engine = Engine(
        None,
        transcript=Transcript(sink=lambda text, style: captured.append((text, style))),
        cwd=tmp_path,
    )
    engine.run_interactive("select * from dual;")
    assert "SP2-0640: Not connected" in out(captured)


# -- configuration / commands ------------------------------------------------


def test_set_display_and_settings_sync_runtime(tmp_path: Path) -> None:
    engine, captured = make_engine(tmp_path)
    engine.run_interactive("set pagesize 30\nset pagesize\nset linesize 50")
    text = out(captured)
    assert "pagesize 30" in text
    assert engine.transcript.width == 50
    engine.run_interactive("set termout off\nset trimout on")
    assert engine.transcript.show_terminal is False
    assert engine.transcript.trim_output is True


def test_unknown_set_option_reports_sp2_0158(tmp_path: Path) -> None:
    engine, captured = make_engine(tmp_path)
    engine.run_interactive("set nonsense on")
    assert 'SP2-0158: unknown SET option "nonsense"' in out(captured)


def test_show_settings_and_user(tmp_path: Path) -> None:
    engine, captured = make_engine(tmp_path)
    engine.run_interactive("show pagesize\nshow user\n$set autocorrect off\n$set autocorrect")
    text = out(captured)
    assert "pagesize 14" in text
    assert 'USER is "HR"' in text
    assert "autocorrect OFF" in text
    assert engine.settings.autocorrect is False


def test_oracli_options_need_dollar_prefix(tmp_path: Path) -> None:
    engine, captured = make_engine(tmp_path)
    engine.run_interactive("set autocorrect off")
    assert 'SP2-0158: unknown SET option "autocorrect"' in out(captured)
    assert "$SET AUTOCORRECT OFF" in out(captured)
    assert engine.settings.autocorrect is True

    captured.clear()
    engine.run_interactive("$set autocomplete off")
    assert engine.settings.autocomplete is False
    engine.run_interactive("$set autocomplete maybe")
    assert "Syntax error in SET AUTOCOMPLETE" in out(captured)
    assert engine.settings.autocomplete is False


def test_oracli_help_topics_need_dollar_prefix(tmp_path: Path) -> None:
    engine, captured = make_engine(tmp_path)
    engine.run_interactive("help keys")
    assert "KEYS is an oracli command. Type $HELP KEYS instead." in out(captured)

    captured.clear()
    engine.run_interactive("$help keys")
    assert "Enter" in out(captured)
    assert "Shift+Enter" in out(captured)


def test_describe_renders_sqlplus_columns(tmp_path: Path) -> None:
    engine, captured = make_engine(tmp_path)
    engine.run_interactive("desc employees")
    text = out(captured)
    assert "Name" in text and "Null?" in text and "Type" in text
    assert "EMPLOYEE_ID" in text and "NOT NULL" in text and "NUMBER(6)" in text
    assert "LAST_NAME" in text and "VARCHAR2(25)" in text
    assert "----------------------------------------- -------- ----------------------------" in text


def test_describe_missing_object_reports_ora_04043(tmp_path: Path) -> None:
    engine, captured = make_engine(tmp_path)
    engine.run_interactive("desc no_such")
    text = out(captured)
    assert "ERROR:" in text
    assert "ORA-04043: object no_such does not exist" in text


# -- substitution / DEFINE / ACCEPT / PROMPT ---------------------------------


def test_define_quotes_spaces_and_undefine(tmp_path: Path) -> None:
    engine, captured = make_engine(tmp_path)
    engine.run_interactive(
        "define x = hello world\n"
        'define y = "hello world"\n'
        "prompt [&x] [&y]\n"
        "define x\n"
        "undefine x\n"
        "define x"
    )
    text = out(captured)
    assert "[hello] [hello world]" in text
    assert 'DEFINE X            = "hello" (CHAR)' in text
    assert "SP2-0135: symbol x is UNDEFINED" in text
    assert "X" not in engine.defines


def test_define_list_and_errors(tmp_path: Path) -> None:
    engine, captured = make_engine(tmp_path)
    engine.run_interactive(
        "define a = one\ndefine b = \"two words\"\ndefine\ndefine c =\ndefine missing"
    )
    text = out(captured)
    assert 'DEFINE A            = "one" (CHAR)' in text
    assert 'DEFINE B            = "two words" (CHAR)' in text
    assert "SP2-0137: DEFINE requires a value following equal sign" in text
    assert "SP2-0135: symbol missing is UNDEFINED" in text


def test_single_ampersand_prompts_each_time_and_double_ampersand_defines(tmp_path: Path) -> None:
    prompter = Prompter("one", "two", "sticky-value")
    engine, captured = make_engine(tmp_path, prompter=prompter)
    engine.run_interactive(
        "prompt [&first]\nprompt [&first]\nprompt [&&sticky]\nprompt [&sticky]"
    )
    text = out(captured)
    assert "[one]" in text and "[two]" in text
    assert "[sticky-value]" in text
    assert text.count("sticky-value") == 2
    assert [call[0] for call in prompter.calls] == [
        "Enter value for first: ",
        "Enter value for first: ",
        "Enter value for sticky: ",
    ]
    assert engine.defines["STICKY"] == "sticky-value"
    assert "FIRST" not in engine.defines


def test_substitution_trailing_period_is_removed_and_underscore_is_part_of_name(
    tmp_path: Path,
) -> None:
    prompter = Prompter("val")
    engine, captured = make_engine(tmp_path, prompter=prompter)
    engine.run_interactive(
        "define a = alpha\ndefine b = beta\nprompt [&a.&b] [&a-x] [&a&b]\nprompt [&a_]\n"
    )
    text = out(captured)
    assert "[alphabeta] [alpha-x] [alphabeta]" in text
    assert prompter.calls[0][0] == "Enter value for a_: "


def test_cancelled_substitution_aborts_only_that_statement(tmp_path: Path) -> None:
    prompter = Prompter(None)
    engine, captured = make_engine(tmp_path, prompter=prompter)
    engine.run_interactive("prompt [&missing]\nprompt still-here")
    text = out(captured)
    assert "SP2-0546: User requested Interrupt or EOF detected." in text
    assert "still-here" in text
    assert "[&missing]" not in text


def test_substitution_applies_to_sql_and_stays_out_of_strings_untouched(tmp_path: Path) -> None:
    engine, _ = make_engine(tmp_path)
    engine.run_interactive("define tbl = dual\nselect '&tbl' as tag from &tbl;")
    statement = engine.db.calls[-1][0]
    # SQL*Plus substitutes inside string literals too; quoted SQL text is not special.
    assert statement == "select 'dual' as tag from dual"


def test_set_define_custom_prefix_and_off(tmp_path: Path) -> None:
    engine, captured = make_engine(tmp_path)
    engine.run_interactive(
        "define x = old\n"
        "set define #\n"
        "prompt [#x] [&x]\n"
        "set define off\n"
        "prompt [&x] [#x]\n"
    )
    text = out(captured)
    assert "[old] [&x]" in text
    assert "[&x] [#x]" in text


def test_set_escape_allows_literal_substitution_character(tmp_path: Path) -> None:
    engine, captured = make_engine(tmp_path)
    engine.run_interactive("define x = value\nset escape on\nprompt [\\&x] [&x]")
    assert "[&x] [value]" in out(captured)


def test_verify_on_prints_old_and_new_lines(tmp_path: Path) -> None:
    engine, captured = make_engine(tmp_path)
    engine.run_interactive("define x = 1\nset verify on\nselect &x from dual;")
    text = out(captured)
    assert "old   1: select &x from dual" in text
    assert "new   1: select 1 from dual" in text


def test_accept_prompt_hide_and_substitution(tmp_path: Path) -> None:
    prompter = Prompter("secret", "first")
    engine, captured = make_engine(tmp_path, prompter=prompter)
    engine.run_interactive(
        "accept p hide prompt 'Password: '\naccept name prompt 'Name: '\nprompt [&p] [&name]"
    )
    assert "[secret] [first]" in out(captured)
    assert prompter.calls == [("Password: ", True), ("Name: ", False)]


def test_accept_default_used_for_empty_answer(tmp_path: Path) -> None:
    prompter = Prompter("")
    engine, captured = make_engine(tmp_path, prompter=prompter)
    engine.run_interactive("accept n number default 42 prompt 'N: '\nprompt [&n]")
    assert "[42]" in out(captured)
    assert engine.defines["N"] == "42"


def test_accept_number_validation_error_leaves_variable_undefined(tmp_path: Path) -> None:
    prompter = Prompter("not-a-number")
    engine, captured = make_engine(tmp_path, prompter=prompter)
    engine.run_interactive("accept n number prompt 'N: '\nprompt [&n]")
    text = out(captured)
    assert 'SP2-0425: "not-a-number" is not a valid NUMBER' in text
    assert "N" not in engine.defines


def test_accept_date_validation(tmp_path: Path) -> None:
    prompter = Prompter("2026-12-21", "not-a-date")
    engine, captured = make_engine(tmp_path, prompter=prompter)
    engine.run_interactive(
        "accept d date prompt 'D: '\nprompt [&d]\naccept e date prompt 'E: '"
    )
    text = out(captured)
    assert "[2026-12-21]" in text
    assert 'SP2-0425: "not-a-date" is not a valid DATE' in text


def test_accept_cancel_reports_interrupt(tmp_path: Path) -> None:
    engine, captured = make_engine(tmp_path, prompter=Prompter(None))
    engine.run_interactive("accept x prompt 'X: '")
    assert "SP2-0546" in out(captured)
    assert "X" not in engine.defines


def test_prompt_without_arguments_emits_blank_line(tmp_path: Path) -> None:
    engine, captured = make_engine(tmp_path)
    engine.run_interactive("prompt\nprompt later")
    assert captured == [("", None), ("later", None)]


# -- scripts / @ / @@ --------------------------------------------------------


def test_script_file_runs_and_inner_statements_are_not_history(tmp_path: Path) -> None:
    history = SQLiteHistory(tmp_path / "history.db")
    script = tmp_path / "job.sql"
    script.write_text(
        "set feedback on\nselect * from dual;\nselect * from employees;\n",
        encoding="utf-8",
    )
    engine, captured = make_engine(tmp_path, history=history)
    engine.run_interactive("@job.sql")
    text = out(captured)
    assert "1 row selected." in text
    assert "2 rows selected." in text
    assert len(engine.db.calls) == 2
    assert history.get_strings() == ["@job.sql"]


def test_nested_scripts_relative_and_cwd_resolution(tmp_path: Path) -> None:
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "child.sql").write_text("prompt from-child\nselect * from dual;\n", encoding="utf-8")
    (sub / "parent.sql").write_text(
        "@@child.sql\n@top.sql\nprompt parent-end\n", encoding="utf-8"
    )
    (tmp_path / "top.sql").write_text("prompt from-top\n", encoding="utf-8")
    engine, captured = make_engine(tmp_path)
    engine.run_interactive("@sub/parent.sql")
    text = out(captured)
    assert "from-child" in text
    assert "from-top" in text
    assert "parent-end" in text
    assert len(engine.db.calls) == 1
    assert engine.script_stack == ()


def test_exit_in_script_stops_remaining_statements_and_sets_code(tmp_path: Path) -> None:
    script = tmp_path / "job.sql"
    script.write_text(
        "prompt before\nexit failure\nprompt after\nselect * from dual;\n",
        encoding="utf-8",
    )
    engine, captured = make_engine(tmp_path)
    engine.run_interactive("@job.sql")
    text = out(captured)
    assert "before" in text
    assert "after" not in text
    assert engine.db.calls == []
    assert engine.exit_request is not None
    assert engine.exit_request.code == 1


def test_nested_exit_stops_outer_script(tmp_path: Path) -> None:
    (tmp_path / "inner.sql").write_text("prompt inner\nexit 7\n", encoding="utf-8")
    (tmp_path / "outer.sql").write_text(
        "prompt outer-start\n@inner.sql\nprompt outer-end\n", encoding="utf-8"
    )
    engine, captured = make_engine(tmp_path)
    engine.run_interactive("@outer.sql")
    text = out(captured)
    assert "outer-start" in text and "inner" in text
    assert "outer-end" not in text
    assert engine.exit_request is not None and engine.exit_request.code == 7


def test_incomplete_final_statement_in_script_is_not_executed(tmp_path: Path) -> None:
    script = tmp_path / "job.sql"
    script.write_text(
        "select * from dual;\nselect * from employees\n", encoding="utf-8"
    )
    engine, captured = make_engine(tmp_path)
    engine.run_script_file(script)
    assert len(engine.db.calls) == 1
    assert "1 row selected." in out(captured)
    assert "2 rows selected." not in out(captured)


def test_missing_script_reports_sp2_0310_and_continues(tmp_path: Path) -> None:
    engine, captured = make_engine(tmp_path)
    engine.run_interactive("@does_not_exist.sql\nprompt still running")
    text = out(captured)
    assert 'SP2-0310: unable to open file "does_not_exist.sql"' in text
    assert "still running" in text
    assert engine.exit_request is None


def test_script_exit_cleanup_pops_stack_even_after_exit_request(tmp_path: Path) -> None:
    (tmp_path / "job.sql").write_text("exit 3\n", encoding="utf-8")
    engine, _ = make_engine(tmp_path)
    engine.run_script_file(tmp_path / "job.sql")
    assert engine.script_stack == ()
    assert engine.exit_request is not None and engine.exit_request.code == 3


def test_echo_on_prints_script_items(tmp_path: Path) -> None:
    script = tmp_path / "job.sql"
    script.write_text(
        "set echo on\nprompt visible\nselect * from dual;\n", encoding="utf-8"
    )
    engine, captured = make_engine(tmp_path)
    engine.run_script_file(script)
    texts = [text for text, _ in captured]
    assert "prompt visible" in texts
    assert "select * from dual;" in texts


def test_quoted_script_filename_with_spaces(tmp_path: Path) -> None:
    (tmp_path / "my job.sql").write_text("prompt spaced\n", encoding="utf-8")
    engine, captured = make_engine(tmp_path)
    engine.run_interactive('@"my job.sql"')
    assert "spaced" in out(captured)


# -- WHENEVER / EXIT ---------------------------------------------------------


def _failing_db(tmp_path: Path, raw: str = "ORA-00942: table or view does not exist") -> FakeDB:
    db = FakeDB()
    db.errors["select * from missing_table"] = ExecutionError(raw)
    return db


def test_whenever_sqlerror_exit_failure_stops_script(tmp_path: Path) -> None:
    script = tmp_path / "job.sql"
    script.write_text(
        "whenever sqlerror exit failure\n"
        "select * from missing_table;\n"
        "prompt after-error\n",
        encoding="utf-8",
    )
    engine, captured = make_engine(tmp_path, _failing_db(tmp_path))
    engine.run_script_file(script)
    text = out(captured)
    assert "ORA-00942" in text
    assert "after-error" not in text
    assert engine.exit_request is not None
    assert engine.exit_request.code == 1
    assert engine.exit_request.reason == "WHENEVER SQLERROR EXIT"


def test_whenever_sqlerror_continue_keeps_going_by_default(tmp_path: Path) -> None:
    script = tmp_path / "job.sql"
    script.write_text(
        "whenever sqlerror exit failure\n"
        "whenever sqlerror continue\n"
        "select * from missing_table;\n"
        "prompt after-error\n",
        encoding="utf-8",
    )
    engine, captured = make_engine(tmp_path, _failing_db(tmp_path))
    engine.run_script_file(script)
    assert "after-error" in out(captured)
    assert engine.exit_request is None


def test_whenever_sqlerror_exit_sql_sqlcode_uses_ora_number(tmp_path: Path) -> None:
    engine, _ = make_engine(tmp_path, _failing_db(tmp_path))
    engine.run_script_text(
        "whenever sqlerror exit sql.sqlcode\nselect * from missing_table;\n"
    )
    assert engine.exit_request is not None
    assert engine.exit_request.code == 942


def test_whenever_sqlerror_exit_commit_and_rollback(tmp_path: Path) -> None:
    db = _failing_db(tmp_path)
    engine, _ = make_engine(tmp_path, db)
    engine.run_script_text(
        "whenever sqlerror exit success commit\nselect * from missing_table;\n"
    )
    assert db.commits == 1 and db.rollbacks == 0
    assert engine.exit_request is not None and engine.exit_request.code == 0

    db2 = _failing_db(tmp_path)
    engine2, _ = make_engine(tmp_path, db2)
    engine2.run_script_text(
        "whenever sqlerror exit 9 rollback\nselect * from missing_table;\n"
    )
    assert db2.rollbacks == 1 and db2.commits == 0
    assert engine2.exit_request is not None and engine2.exit_request.code == 9


def test_whenever_sqlerror_continue_with_transaction_action(tmp_path: Path) -> None:
    db = _failing_db(tmp_path)
    engine, _ = make_engine(tmp_path, db)
    engine.run_script_text(
        "whenever sqlerror continue rollback\nselect * from missing_table;\n"
    )
    assert db.rollbacks == 1
    assert engine.exit_request is None


def test_whenever_oserror_exit_on_missing_script(tmp_path: Path) -> None:
    engine, _ = make_engine(tmp_path)
    engine.run_script_text(
        "whenever oserror exit failure\n@missing_file.sql\nprompt never\n"
    )
    assert engine.exit_request is not None
    assert engine.exit_request.code == 1
    assert engine.exit_request.reason == "WHENEVER OSERROR EXIT"


def test_exit_options_commit_rollback_and_codes(tmp_path: Path) -> None:
    db = FakeDB()
    engine, _ = make_engine(tmp_path, db)
    engine.run_interactive("exit commit")
    assert db.commits == 1 and db.rollbacks == 0
    assert engine.exit_request is not None and engine.exit_request.code == 0

    db2 = FakeDB()
    engine2, _ = make_engine(tmp_path, db2)
    engine2.run_interactive("quit 7 rollback")
    assert db2.rollbacks == 1 and db2.commits == 0
    assert engine2.exit_request is not None and engine2.exit_request.code == 7

    db3 = FakeDB()
    engine3, _ = make_engine(tmp_path, db3)
    engine3.run_interactive("exit success")
    assert db3.commits == 0 and db3.rollbacks == 0
    assert engine3.exit_request is not None and engine3.exit_request.code == 0


def test_plain_exit_does_not_commit(tmp_path: Path) -> None:
    db = FakeDB()
    engine, _ = make_engine(tmp_path, db)
    engine.run_interactive("exit")
    assert db.commits == 0
    assert engine.exit_request is not None and engine.exit_request.code == 0


# -- SPOOL -------------------------------------------------------------------


def test_spool_captures_output_and_supports_append(tmp_path: Path) -> None:
    engine, captured = make_engine(tmp_path)
    spool_path = tmp_path / "report.lst"
    engine.run_interactive(
        f"spool {spool_path}\nprompt first line\nspool off\n"
        f"spool {spool_path} append\nprompt second line\nspool off"
    )
    assert spool_path.read_text(encoding="utf-8") == "first line\nsecond line\n"
    assert "not spooling currently" not in out(captured)

    # An explicit OFF when not spooling produces the familiar notice.
    engine.run_interactive("spool off")
    assert "not spooling currently" in out(captured)


def test_spool_relative_to_cwd_and_replace(tmp_path: Path) -> None:
    engine, _ = make_engine(tmp_path)
    engine.run_interactive(
        "spool report.lst\nprompt old\nspool off\n"
        "spool report.lst\nprompt new\nspool off"
    )
    assert (tmp_path / "report.lst").read_text(encoding="utf-8") == "new\n"


def test_spool_create_failure_reports_sp2_0332(tmp_path: Path) -> None:
    engine, captured = make_engine(tmp_path)
    # A directory cannot be opened as a file, which gives a portable failure.
    target_dir = tmp_path / "folder"
    target_dir.mkdir()
    engine.run_interactive(f"spool {target_dir}")
    assert "SP2-0332: Cannot create spool file." in out(captured)

    # A path whose parent is a regular file fails as well.
    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    captured.clear()
    engine.run_interactive(f"spool {blocker / 'child.lst'}")
    assert "SP2-0332: Cannot create spool file." in out(captured)


# -- CONNECT / DISCONNECT ----------------------------------------------------


def test_connect_switches_connection_closes_old_and_redacts_history(tmp_path: Path) -> None:
    calls: list[tuple[Any, ...]] = []

    def factory(username, password, dsn, **kwargs):
        calls.append((username, password, dsn, kwargs))
        return FakeDB("SCOTT")

    history = SQLiteHistory(tmp_path / "history.db")
    old = FakeDB("HR")
    engine, captured = make_engine(
        tmp_path, old, history=history, connect_factory=factory
    )
    engine.run_interactive("connect scott/tiger@XE")
    assert calls == [("scott", "tiger", "XE", {"privilege": None, "external": False})]
    assert old.closed is True
    assert engine.db.username == "SCOTT"
    assert "Connected." in out(captured)
    assert history.latest() == "connect scott/********@XE"
    assert "tiger" not in history.latest()


def test_connect_external_as_sysdba_and_password_prompt(tmp_path: Path) -> None:
    calls: list[tuple[Any, ...]] = []

    def factory(username, password, dsn, **kwargs):
        calls.append((username, password, dsn, kwargs))
        return FakeDB(username or "SYS")

    engine, _ = make_engine(tmp_path, connect_factory=factory)
    engine.run_interactive("connect / as sysdba")
    assert calls[-1] == (None, None, None, {"privilege": "SYSDBA", "external": True})

    prompter = Prompter("secretpw")
    engine2, _ = make_engine(
        tmp_path, prompter=prompter, connect_factory=factory
    )
    engine2.run_interactive("connect scott@XE")
    assert calls[-1] == ("scott", "secretpw", "XE", {"privilege": None, "external": False})
    assert prompter.calls == [("Enter password: ", True)]


def test_failed_connect_reports_error_and_keeps_existing_connection(tmp_path: Path) -> None:
    def factory(username, password, dsn, **kwargs):
        raise ExecutionError("ORA-01017: invalid username/password; logon denied")

    old = FakeDB("HR")
    advisor = advisor_with_store(tmp_path)
    engine, captured = make_engine(
        tmp_path, old, advisor=advisor, connect_factory=factory
    )
    engine.run_interactive("connect scott/wrong@XE")
    text = out(captured)
    assert "ERROR:" in text
    assert "ORA-01017: invalid username/password; logon denied" in text
    assert "ORA-01017 ·" in text
    assert engine.db is old
    assert old.closed is False


def test_disconnect_closes_and_later_sql_is_not_connected(tmp_path: Path) -> None:
    db = FakeDB("HR", version="21.0.0.0.0")
    engine, captured = make_engine(tmp_path, db)
    engine.run_interactive("disconnect\nselect * from dual;")
    text = out(captured)
    assert "Disconnected from Oracle Database 21.0.0.0.0" in text
    assert "SP2-0640: Not connected" in text
    assert db.closed is True
    assert engine.db is None


def test_connect_with_no_argument_prompts_for_user_and_password(tmp_path: Path) -> None:
    calls: list[tuple[Any, ...]] = []

    def factory(username, password, dsn, **kwargs):
        calls.append((username, password, dsn, kwargs))
        return FakeDB(username or "SYS")

    prompter = Prompter("scott/tiger@XE")
    engine, _ = make_engine(tmp_path, prompter=prompter, connect_factory=factory)
    engine.run_interactive("connect")
    assert calls[-1] == ("scott", "tiger", "XE", {"privilege": None, "external": False})
    assert prompter.calls == [("Enter user-name: ", False)]


# -- HELP --------------------------------------------------------------------


def test_help_overview_topics_and_error_search(tmp_path: Path) -> None:
    advisor = advisor_with_store(tmp_path)
    engine, captured = make_engine(tmp_path, advisor=advisor)

    engine.run_interactive("help")
    assert "oracli" in out(captured) and "HELP <code>" in out(captured)

    captured.clear()
    engine.run_interactive("help spool")
    assert "SPOOL filename" in out(captured)

    captured.clear()
    engine.run_interactive("$help keys")
    assert "Shift+Enter" in out(captured)

    captured.clear()
    engine.run_interactive("help ORA-00942")
    text = out(captured)
    assert "ORA-00942 ·" in text
    assert "How to fix:" in text
    assert "Docs:" in text

    captured.clear()
    engine.run_interactive("help invalid identifier")
    assert "ORA-00904" in out(captured)

    advisor.store.record("ORA-20005", "ORA-20005: pending one")
    captured.clear()
    engine.run_interactive("$help pending")
    text = out(captured)
    assert "ORA-20005" in text
    assert str(advisor.store.path) in text


def test_help_is_never_written_to_spool(tmp_path: Path) -> None:
    engine, _ = make_engine(tmp_path)
    spool_path = tmp_path / "out.lst"
    engine.run_interactive(f"spool {spool_path}\nhelp set\nprompt kept\nspool off")
    assert spool_path.read_text(encoding="utf-8") == "kept\n"


def test_unsupported_sqlplus_command_message(tmp_path: Path) -> None:
    engine, captured = make_engine(tmp_path)
    engine.run_interactive("column x format a10")
    assert "COLUMN is a SQL*Plus command that oracli does not support yet." in out(captured)
