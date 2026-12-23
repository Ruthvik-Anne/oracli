from __future__ import annotations

from oracli.prose import label_width, wrap_prose
from oracli.tui import TranscriptControl


def test_wrap_breaks_between_words_and_indents_past_the_label() -> None:
    line = "  Why:  Oracle could not find the table or view name in your schema."
    wrapped = wrap_prose(line, 30)

    assert all(len(part) <= 30 for part in wrapped)
    assert all(part.startswith("        ") for part in wrapped[1:])
    assert " ".join(wrapped).split() == line.split()


def test_long_words_are_cut_rather_than_overflowing() -> None:
    wrapped = wrap_prose("  Docs: https://docs.oracle.com/error-help/db/ora-00942/", 24)

    assert all(len(part) <= 24 for part in wrapped)
    joined = "".join(part.strip() for part in wrapped)
    assert "https://docs.oracle.com/error-help/db/ora-00942/" in joined


def test_label_width_finds_command_columns_and_labels() -> None:
    assert label_width("  Ctrl+L, clear    clear the screen") == len("  Ctrl+L, clear    ")
    assert label_width("  Try:    Did you mean SELECT?") == len("  Try:    ")
    assert label_width("  Type SQL and press Enter.") == 0


def test_transcript_word_wraps_explanations_but_not_tables() -> None:
    control = TranscriptControl()
    control.append("alpha beta gamma", "prose")
    control.append("alpha beta gamma", None)

    lines = [text for _, text in control.visible_lines(8, 10)]

    assert lines == ["alpha", "beta", "gamma", "alpha be", "ta gamma"]
