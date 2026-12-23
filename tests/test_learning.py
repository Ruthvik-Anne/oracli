from __future__ import annotations

from pathlib import Path
from typing import Any

from oracli.feedback import Feedback, replay
from oracli.model import MiniSqlModel
from oracli.model_store import ModelStore
from oracli.ngram import NgramKN
from oracli.ranker import Head, Ranker
from oracli.train_ranker import evaluate
from oracli.typos import damerau_levenshtein, edit_profile, keyboard_cost, typo_variants
from tests.test_engine import FakeDB, make_engine
from tests.test_tui import prompt_visible, run_tui, until

ROWS = [{"k_keyword": 1.0, "unigram": 0.2}, {"k_column": 1.0, "unigram": 0.9}]


def test_typo_model_knows_neighbouring_keys_swaps_and_stopping_early() -> None:
    assert keyboard_cost("r", "e") == 0.5 and keyboard_cost("p", "a") == 1.0
    assert damerau_levenshtein("FORM", "FROM") == 1
    assert edit_profile("form", "FROM").transposition
    assert edit_profile("sel", "SELECT").truncation
    assert edit_profile("zzzz", "SELECT") is None
    kinds = {kind for _, kind in typo_variants("WHERE")}
    assert kinds == {"delete", "swap", "slip", "double", "stop"}


def test_kneser_ney_counts_round_trip_through_journal() -> None:
    journal: list = []
    learned = NgramKN(("u", "b", "t"), journal.append)
    learned.observe(["SELECT", "A", "FROM"], journal=True)
    restored = NgramKN(("u", "b", "t"))
    for entry in journal:
        assert restored.apply(*entry)
    assert restored.probability("SELECT", "A", "FROM") == learned.probability("SELECT", "A", "FROM")
    assert restored.probability("SELECT", "A", "FROM") > 0


def test_head_learns_toward_and_away_from_a_choice() -> None:
    head = Head()
    before = head.probabilities(ROWS)[1]
    head.learn(ROWS, 1)
    liked = head.probabilities(ROWS)[1]
    head.reject(ROWS, 1, lr=0.5)
    assert before < liked
    assert head.probabilities(ROWS)[1] < liked


def test_model_store_keeps_counts_weights_and_events(tmp_path: Path) -> None:
    store = ModelStore(tmp_path / "model.db")
    model = MiniSqlModel()
    model.learn("select zebra_col from zoo")
    model.observe_accept("where", "zebra_col")
    model.ranker.head("complete").learn(ROWS, 1)
    store.save(model.drain_journal())
    store.save_ranker(model.ranker.export_deltas())
    store.log_event("accepted", {"rows": ROWS, "chosen": 1})

    again = MiniSqlModel()
    ModelStore(tmp_path / "model.db").load_into(again)

    assert again.unigram_count("zebra_col") == 1
    assert again.accept_count("where", "zebra_col") == 1
    assert again.ranker.head("complete").weights == model.ranker.head("complete").weights
    fresh = Ranker()
    assert replay(fresh, store.events()) == 1
    assert fresh.head("complete").weights != Ranker().head("complete").weights


def test_feedback_logs_with_the_password_masked(tmp_path: Path) -> None:
    store = ModelStore(tmp_path / "model.db")
    engine, _ = make_engine(tmp_path, FakeDB(), model_store=store)

    Feedback(engine).record(
        "accepted", ROWS, 1, word="x", statement="connect hr/secret@XE"
    )

    (kind, payload), = store.events()
    assert kind == "accepted" and "secret" not in payload["statement"]


def test_shipped_prior_still_corrects_held_out_typos() -> None:
    result = evaluate(Ranker(), max_typos=250)
    assert result["fixed"] >= 0.75
    assert result["wrong"] <= 0.03


def test_tui_backspace_undoes_a_correction_and_remembers_it(tmp_path: Path) -> None:
    seen: dict[str, Any] = {}
    store = ModelStore(tmp_path / "model.db")

    async def scenario(tui, engine, history, pipe) -> None:
        buffer = tui.editor_buffer
        pipe.send_text("selct ")
        await until(lambda: buffer.text == "SELECT ", "corrected")
        pipe.send_text("\x7f")
        await until(lambda: buffer.text == "selct", "Backspace restores the word")
        pipe.send_text(" ")
        await until(lambda: buffer.text == "selct ", "not corrected again")
        pipe.send_text("\x7f")
        await until(lambda: buffer.text == "selct", "a second Backspace deletes normally")
        seen["events"] = [kind for kind, _ in store.events()]
        pipe.send_text("\x03\x04")

    assert run_tui(tmp_path, scenario, model_store=store) == 0
    assert "undone" in seen["events"]


def test_tui_accepting_and_dismissing_suggestions_is_learned(tmp_path: Path) -> None:
    seen: dict[str, Any] = {}
    store = ModelStore(tmp_path / "model.db")

    async def scenario(tui, engine, history, pipe) -> None:
        buffer = tui.editor_buffer
        pipe.send_text("co")
        await until(lambda: buffer.complete_state and buffer.complete_state.completions, "list")
        seen["word"] = buffer.complete_state.completions[0].text
        pipe.send_text("\r")
        await until(lambda: buffer.text == seen["word"], "accepted")
        seen["count"] = engine.model.accept_count("start", seen["word"])
        pipe.send_text("\x03")
        await until(lambda: buffer.text == "", "cleared")
        pipe.send_text("co")
        await until(lambda: buffer.complete_state and buffer.complete_state.completions, "list 2")
        pipe.send_text("\x1b")
        await until(lambda: buffer.complete_state is None, "dismissed")
        seen["events"] = [kind for kind, _ in store.events()]
        pipe.send_text("\x03\x04")

    assert run_tui(tmp_path, scenario, model_store=store) == 0
    assert seen["count"] == 1
    assert "accepted" in seen["events"] and "dismissed" in seen["events"]


def test_tui_clear_command_empties_screen_keeps_history(tmp_path: Path) -> None:
    seen: dict[str, Any] = {}

    async def scenario(tui, engine, history, pipe) -> None:
        pipe.send_text("prompt marker-line\r")
        await until(lambda: not tui._busy and "marker-line" in tui._transcript.logical_text, "ran")
        pipe.send_text("clear\r")
        await until(
            lambda: "marker-line" not in tui._transcript.logical_text and tui.editor_buffer.text == "",
            "cleared",
        )
        seen["text"] = tui._transcript.logical_text
        seen["history"] = history.get_strings()
        assert prompt_visible(tui)
        pipe.send_text("\x04")

    assert run_tui(tmp_path, scenario) == 0
    assert seen["text"].startswith("oracli ")
    assert any("marker-line" in item for item in seen["history"])
    assert not any(item.strip().lower().startswith("clear") for item in seen["history"])
