from __future__ import annotations

import pytest
from prompt_toolkit.completion import CompleteEvent
from prompt_toolkit.document import Document

from oracli.corrector import AutoCorrector
from oracli.model import MiniSqlModel
from oracli.schema import ColumnInfo, SchemaSnapshot, TableInfo
from oracli.sql_lex import code_words, current_statement_text, state_at
from oracli.completion import SqlCompleter, expected_kind, extract_table_refs


def _schema() -> SchemaSnapshot:
    schema = SchemaSnapshot(owner="HR")
    schema.add_table(
        TableInfo(
            name="EMPLOYEES",
            kind="table",
            owner="HR",
            columns=(
                ColumnInfo("EMPLOYEE_ID", "NUMBER"),
                ColumnInfo("FIRST_NAME", "VARCHAR2"),
                ColumnInfo("LAST_NAME", "VARCHAR2"),
                ColumnInfo("DEPARTMENT_ID", "NUMBER"),
                ColumnInfo("HIRE_DATE", "DATE"),
            ),
        )
    )
    schema.add_table(
        TableInfo(
            name="DEPARTMENTS",
            kind="table",
            owner="HR",
            columns=(
                ColumnInfo("DEPARTMENT_ID", "NUMBER"),
                ColumnInfo("DEPARTMENT_NAME", "VARCHAR2"),
            ),
        )
    )
    schema.synonyms["EMPS"] = "EMPLOYEES"
    return schema


class _SchemaProvider:
    def __init__(self, schema: SchemaSnapshot) -> None:
        self.schema = schema

    def __call__(self) -> SchemaSnapshot:
        return self.schema


def _complete(text: str, *, cursor: int | None = None, requested: bool = False):
    completer = SqlCompleter(_SchemaProvider(_schema()))
    document = Document(text, len(text) if cursor is None else cursor)
    return list(
        completer.get_completions(document, CompleteEvent(completion_requested=requested))
    )


# -- lexer -----------------------------------------------------------------


def test_state_at_understands_strings_comments_and_quotes() -> None:
    assert state_at("select 'abc", 11) == "string"
    assert state_at("select 'abc'", 12) == "code"
    assert state_at("select /* abc", 12) == "comment"
    assert state_at("select -- abc", 11) == "comment"
    assert state_at("select -- abc\nsel", 17) == "code"
    assert state_at('select "abc', 11) == "quoted"
    assert state_at("select q'[abc]", 12) == "string"


def test_current_statement_text_ignores_semicolons_in_strings() -> None:
    assert current_statement_text("select ';' from dual; select 2") == " select 2"
    text = "select ';' from dual; select 2 from dual;"
    assert current_statement_text(text) == ""


def test_code_words_skips_strings_and_comments() -> None:
    words = code_words("select 'xyz' from dual -- select hidden")
    assert words == ["SELECT", "FROM", "DUAL"]


# -- completion ------------------------------------------------------------


def test_keyword_dropdown_suggestion_for_prefix() -> None:
    completions = _complete("sel")
    assert completions
    assert completions[0].text == "SELECT"
    assert completions[0].display_meta_text == "keyword"
    assert completions[0].start_position == -3


def test_no_completions_for_empty_prefix_in_keyword_context() -> None:
    assert _complete("") == []


def test_table_suggestion_after_from() -> None:
    completions = _complete("select * from emp")
    names = [c.text for c in completions]
    assert "EMPLOYEES" in names
    meta = {c.text: c.display_meta_text for c in completions}
    assert "table" in meta["EMPLOYEES"]


def test_table_suggestion_with_empty_prefix_after_from() -> None:
    completions = _complete("select * from ")
    names = [c.text for c in completions]
    assert "EMPLOYEES" in names
    assert "DEPARTMENTS" in names


def test_synonym_is_resolved_for_columns() -> None:
    completions = _complete("select emps.")
    names = [c.text for c in completions]
    assert "EMPLOYEE_ID" in names


def test_alias_dot_suggests_columns_using_later_from_clause() -> None:
    text = "select e. from employees e"
    completions = _complete(text, cursor=len("select e."))
    names = [c.text for c in completions]
    assert names and all(c.display_meta_text.endswith("· EMPLOYEES") for c in completions)
    assert names[0] == "EMPLOYEE_ID" or "EMPLOYEE_ID" in names


def test_column_suggestions_after_where_prefix() -> None:
    completions = _complete("select * from employees where dep")
    names = [c.text for c in completions]
    assert "DEPARTMENT_ID" in names
    assert any(c.display_meta_text.endswith("· EMPLOYEES") for c in completions)


def test_join_alias_qualified_suggestion() -> None:
    text = "select * from employees e join departments d on d."
    completions = _complete(text)
    names = [c.text for c in completions]
    assert set(names) == {"DEPARTMENT_ID", "DEPARTMENT_NAME"}


def test_unqualified_columns_from_join_refs() -> None:
    text = "select * from employees e join departments d on e.department_id = d.dep"
    completions = _complete(text)
    names = [c.text for c in completions]
    assert "DEPARTMENT_ID" in names


def test_function_suggestion() -> None:
    completions = _complete("select cou")
    assert completions[0].text == "COUNT"
    assert completions[0].display_meta_text == "function"


def test_type_suggestion_in_create_table() -> None:
    completions = _complete("create table t (id num")
    names = [c.text for c in completions]
    assert "NUMBER" in names
    number = next(c for c in completions if c.text == "NUMBER")
    assert number.display_meta_text == "type"


def test_no_completions_inside_string_or_comment() -> None:
    assert _complete("select 'sel") == []
    assert _complete("select -- sel") == []
    assert _complete("select /* sel") == []


def test_quoted_identifier_is_not_completed() -> None:
    assert _complete('select "sel') == []


def test_extract_table_refs_with_aliases_and_from_list() -> None:
    refs = extract_table_refs(
        "select * from employees e, departments d where e.id = d.id"
    )
    assert [(r.name, r.alias) for r in refs] == [
        ("employees", "e"),
        ("departments", "d"),
    ]


def test_extract_table_refs_handles_insert_update_join() -> None:
    assert extract_table_refs("insert into employees (id) values (1)")[0].name == "employees"
    assert extract_table_refs("update employees e set e.id = 1")[0].alias == "e"
    joined = extract_table_refs(
        "select * from employees e left outer join departments d on e.d = d.id"
    )
    assert [(r.name, r.alias) for r in joined] == [("employees", "e"), ("departments", "d")]


def test_expected_kind_detects_clauses() -> None:
    assert expected_kind("select * from ") == "table"
    assert expected_kind("select * from employees where ") == "expression"
    assert expected_kind("select * from employees order by ") == "expression"
    assert expected_kind("select ") == "expression"


# -- typo correction / autocapitalization ----------------------------------


def _corrector(**kwargs) -> AutoCorrector:
    return AutoCorrector(_SchemaProvider(_schema()), **kwargs)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("selct", "SELECT"),
        ("fro", "FROM"),
        ("wher", "WHERE"),
        ("updat", "UPDATE"),
        ("creat", "CREATE"),
        ("varchr2", "VARCHAR2"),
    ],
)
def test_typo_correction_of_keywords_and_types(text: str, expected: str) -> None:
    correction = _corrector().correct(text)
    assert correction is not None, text
    assert correction.replacement == expected


def test_transposed_keyword_typo_is_corrected_in_sql_context() -> None:
    # "form" is a transposition of FROM: trigram overlap is zero, so the
    # bigram signal must carry the match.
    correction = _corrector().correct("select 1 form")
    assert correction is not None
    assert correction.replacement == "FROM"
    assert correction.original == "form"


@pytest.mark.parametrize(
    ("typed", "expected"),
    [
        ("select", "SELECT"),
        ("from", "FROM"),
        ("varchar2", "VARCHAR2"),
        ("count", "COUNT"),
    ],
)
def test_autocapitalize_lowercase_keyword_before_space(typed: str, expected: str) -> None:
    correction = _corrector().correct(typed)
    assert correction is not None
    assert correction.kind == "capitalize"
    assert correction.replacement == expected


def test_typo_table_name_corrected_after_from() -> None:
    correction = _corrector().correct("select * from employes")
    assert correction is not None
    assert correction.replacement == "EMPLOYEES"
    assert correction.kind == "table"


def test_unknown_word_is_not_corrected() -> None:
    assert _corrector().correct("select * from zzzqqq") is None


def test_known_column_is_not_corrected() -> None:
    assert _corrector().correct("select employee_id") is None


def test_no_correction_inside_strings_or_comments() -> None:
    corrector = _corrector()
    assert corrector.correct("select 'selct") is None
    assert corrector.correct("select -- selct") is None


def test_no_correction_after_dot_or_ampersand() -> None:
    corrector = _corrector()
    assert corrector.correct("select e.selct") is None
    assert corrector.correct("select &selct") is None


def test_autocap_can_be_disabled() -> None:
    corrector = _corrector(autocap=False)
    assert corrector.correct("select") is None


def test_autocorrect_can_be_disabled_but_autocap_still_works() -> None:
    corrector = _corrector(autocorrect=False)
    assert corrector.correct("selct") is None
    correction = corrector.correct("select")
    assert correction is not None and correction.replacement == "SELECT"


def test_model_learns_from_observed_statements() -> None:
    model = MiniSqlModel(corpus=[])
    model.observe("select alpha from beta")
    model.observe("select alpha from beta")
    assert model.prior("ALPHA") > 0
    assert model.next_score("FROM", "BETA") > 0
    assert model.next_score("WHERE", "BETA") == 0
    assert model.next_candidates("FROM")[0] == "BETA"
