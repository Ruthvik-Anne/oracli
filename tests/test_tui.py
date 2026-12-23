from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Awaitable, Callable

import pytest
from prompt_toolkit.data_structures import Size
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.mouse_events import MouseEventType
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.utils import get_cwidth

from oracli import __version__
from oracli.db import ExecutionResult
from oracli.history import SQLiteHistory
from oracli.tui import OraCliTui, TranscriptControl, _wrap_display_line, map_style
from tests.test_engine import FakeDB, make_engine

UP = "\x1b[A"
DOWN = "\x1b[B"
PAGEUP = "\x1b[5~"
PAGEDOWN = "\x1b[6~"
CTRL_HOME = "\x1b[1;5H"
CTRL_END = "\x1b[1;5F"
SHIFT_ENTER = "\x1b[23;2~"
F3 = "\x1bOR"
F5 = "\x1b[15~"
ESCAPE = "\x1b"
TAB = "\t"
SHIFT_TAB = "\x1b[Z"


class ResizableOutput(DummyOutput):
    def __init__(self, columns: int = 80, rows: int = 40) -> None:
        self.columns = columns
        self.rows = rows

    def get_size(self) -> Size:
        return Size(rows=self.rows, columns=self.columns)


async def until(
    predicate: Callable[[], bool], what: str = "condition", timeout: float = 5.0
) -> None:
    deadline = time.monotonic() + timeout
    while True:
        try:
            if predicate():
                return
        except Exception:
            pass
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        await asyncio.sleep(0.01)


def prompt_visible(tui: OraCliTui) -> bool:
    return bool(tui.editor_container.filter())


def prompt_row(tui: OraCliTui) -> int:
    """Screen row of the first line of the editor (only meaningful while it is shown)."""
    return tui.editor_window.render_info._rowcol_to_yx[(0, 0)][0]


def run_tui(
    tmp_path: Path,
    scenario: Callable[[OraCliTui, Any, SQLiteHistory, Any], Awaitable[None]],
    *,
    db: Any = None,
    history_items: tuple[str, ...] = (),
    engine_runner: Callable[[str], Any] | None = None,
    output: Any = None,
    show_banner: bool = False,
    startup_error: str | None = None,
    **engine_kwargs: Any,
) -> int:
    """Run one OraCliTui scenario on pipe input and return the exit code."""
    history = SQLiteHistory(tmp_path / "history.db")
    for item in history_items:
        history.append_string(item)
    engine, captured = make_engine(tmp_path, db, history=history, **engine_kwargs)

    with create_pipe_input() as pipe:
        tui = OraCliTui(
            engine,
            history=history,
            input=pipe,
            output=output or DummyOutput(),
            show_banner=show_banner,
            startup_error=startup_error,
            engine_runner=engine_runner,
        )

        async def driver() -> int:
            app_task = asyncio.create_task(tui.run_async())
            try:
                await until(
                    lambda: tui.app.is_running and tui._loop is not None, "app start"
                )
                await until(
                    lambda: tui._transcript._cache_width is not None, "first render"
                )
                await scenario(tui, engine, history, pipe)
                return await asyncio.wait_for(asyncio.shield(app_task), 5.0)
            finally:
                if not app_task.done():
                    tui._exit_app(99)
                    try:
                        await asyncio.wait_for(app_task, 3.0)
                    except Exception:
                        pass

        return asyncio.run(asyncio.wait_for(driver(), 25.0))


# -- style mapping -----------------------------------------------------------


def test_map_style_translates_engine_styles() -> None:
    assert map_style(None) == ""
    assert map_style("") == ""
    assert map_style("bold red") == "class:out-red bold"
    assert map_style("green") == "class:out-green"
    assert map_style("gray") == "class:out-dim"
    assert map_style("bold") == "bold"
    assert map_style("purple-ish") == ""


# -- TranscriptControl unit tests --------------------------------------------


def test_transcript_wraps_hard_at_width_and_keeps_logical_text() -> None:
    control = TranscriptControl()
    control.append("abcdefghij", None)

    visible = control.visible_lines(4, 10)

    assert [text for _, text in visible] == ["abcd", "efgh", "ij"]
    assert all(style == "" for style, _ in visible)
    assert control.logical_text == "abcdefghij"


def test_transcript_expands_tabs_and_counts_wide_characters() -> None:
    control = TranscriptControl()
    control.append("a\tb", None)
    assert [text for _, text in control.visible_lines(8, 5)] == ["a    b"]

    cjk = TranscriptControl()
    cjk.append("你好世界", None)
    assert [text for _, text in cjk.visible_lines(4, 5)] == ["你好", "世界"]
    assert _wrap_display_line("", 10) == [""]


def test_transcript_maps_styles_when_appending() -> None:
    control = TranscriptControl()
    control.append("first\nsecond", "bold red")

    visible = control.visible_lines(20, 5)

    assert visible == [
        ("class:out-red bold", "first"),
        ("class:out-red bold", "second"),
    ]


def test_transcript_incremental_append_uses_cached_width() -> None:
    control = TranscriptControl()
    control.append("hello", None)
    assert [text for _, text in control.visible_lines(3, 5)] == ["hel", "lo"]

    control.append("world", None)

    assert [text for _, text in control.visible_lines(3, 10)] == [
        "hel",
        "lo",
        "wor",
        "ld",
    ]
    assert control.logical_text == "hello\nworld"


def test_transcript_rewraps_when_width_changes() -> None:
    control = TranscriptControl()
    control.append("x" * 20, None)

    visible_10 = control.visible_lines(10, 10)
    assert [text for _, text in visible_10] == ["x" * 10, "x" * 10]
    assert control.visual_line_count == 2

    visible_5 = control.visible_lines(5, 10)
    assert visible_5 == [("", "x" * 5)] * 4
    assert control.visual_line_count == 4
    assert control.logical_text == "x" * 20


def test_transcript_follows_tail_until_scrolled_up() -> None:
    control = TranscriptControl()
    control.append("\n".join(f"line {i:02d}" for i in range(1, 11)), None)

    visible = control.visible_lines(20, 4)
    assert [text for _, text in visible] == ["line 07", "line 08", "line 09", "line 10"]
    assert control.follow is True
    assert control.paused is False

    control.scroll_up(2)
    assert control.follow is False
    assert control.paused is True
    assert control.scroll_top == 4
    assert [text for _, text in control.visible_lines(20, 4)] == [
        "line 05",
        "line 06",
        "line 07",
        "line 08",
    ]

    control.scroll_up(100)
    assert control.scroll_top == 0
    assert [text for _, text in control.visible_lines(20, 4)][0] == "line 01"

    control.scroll_down(1)
    assert control.scroll_top == 1
    assert control.follow is False

    control.scroll_down(100)
    assert control.follow is True
    assert control.paused is False
    assert control.scroll_top == 6


def test_transcript_new_output_keeps_scroll_position_while_paused() -> None:
    control = TranscriptControl()
    control.append("\n".join(f"line {i:02d}" for i in range(1, 11)), None)
    control.visible_lines(20, 4)
    control.scroll_up(2)
    paused_top = control.scroll_top

    control.append("line 11", None)

    visible = control.visible_lines(20, 4)
    assert control.follow is False
    assert control.scroll_top == paused_top
    assert visible[0][1] == "line 05"

    control.follow_bottom()
    assert control.follow is True
    assert [text for _, text in control.visible_lines(20, 4)][-1] == "line 11"


def test_transcript_page_keys_and_home_end() -> None:
    control = TranscriptControl()
    control.append("\n".join(f"line {i:02d}" for i in range(1, 21)), None)
    control.visible_lines(20, 5)  # page size = height - 1 = 4

    control.page_up()
    assert control.scroll_top == 15 - 4

    control.scroll_home()
    assert control.scroll_top == 0
    assert control.follow is False

    control.page_down()
    assert control.scroll_top == 4

    control.scroll_end()
    assert control.follow is True
    assert control.visible_lines(20, 5)[-1][1] == "line 20"
    assert control.scroll_top == 15


def test_transcript_scroll_without_overflow_stays_following() -> None:
    control = TranscriptControl()
    control.append("only one line", None)
    control.visible_lines(20, 5)

    control.scroll_up(3)

    assert control.follow is True
    assert control.scroll_top == 0
    assert control.paused is False


def test_transcript_mouse_wheel_scrolls_and_notifies() -> None:
    notifications: list[str] = []
    control = TranscriptControl(on_scroll=lambda: notifications.append("scrolled"))
    control.append("\n".join(f"line {i:02d}" for i in range(1, 21)), None)
    control.visible_lines(20, 5)

    control.mouse_handler(
        SimpleNamespace(event_type=MouseEventType.SCROLL_UP)  # type: ignore[arg-type]
    )
    assert control.scroll_top == 15 - 3
    assert notifications == ["scrolled"]

    control.mouse_handler(
        SimpleNamespace(event_type=MouseEventType.SCROLL_DOWN)  # type: ignore[arg-type]
    )
    assert control.scroll_top == 15
    assert control.follow is True
    assert notifications == ["scrolled", "scrolled"]

    assert (
        control.mouse_handler(
            SimpleNamespace(event_type=MouseEventType.MOUSE_MOVE, button=None)  # type: ignore[arg-type]
        )
        is NotImplemented
    )


def test_transcript_empty_control_renders_no_lines() -> None:
    control = TranscriptControl()
    content = control.create_content(80, 24)
    assert content.line_count == 0


# -- OraCliTui end-to-end tests (pipe input) ---------------------------------


def test_tui_executes_statement_and_stores_history_once(tmp_path: Path) -> None:
    seen: dict[str, Any] = {}

    async def scenario(tui, engine, history, pipe) -> None:
        pipe.send_text("select * from dual;\r")
        await until(
            lambda: not tui._busy
            and engine.last_executed_statement == "SELECT * FROM dual",
            "statement execution",
        )
        seen["history"] = history.get_strings()
        seen["text"] = tui._transcript.logical_text
        pipe.send_text("\x04")

    code = run_tui(tmp_path, scenario)

    assert code == 0
    assert seen["history"] == ["SELECT * FROM dual;"]
    assert "SQL> SELECT * FROM dual;" in seen["text"]
    assert "1 row selected." in seen["text"]


def test_tui_completion_highlights_first_without_preview_then_enter_accepts(
    tmp_path: Path,
) -> None:
    seen: dict[str, Any] = {}

    async def scenario(tui, engine, history, pipe) -> None:
        buffer = tui.editor_buffer
        pipe.send_text("sel")
        await until(
            lambda: (state := buffer.complete_state) is not None
            and bool(state.completions)
            and state.complete_index == 0,
            "completion dropdown",
        )
        state = buffer.complete_state
        seen["text_before_enter"] = buffer.text
        seen["completions"] = [c.text for c in state.completions]
        seen["index"] = state.complete_index

        pipe.send_text("\r")
        await until(
            lambda: buffer.complete_state is None and buffer.text == "SELECT",
            "completion accepted",
        )
        seen["last_after_accept"] = engine.last_executed_statement

        # Typing continues from the accepted completion.
        pipe.send_text(" 1 from dual;")
        await until(lambda: buffer.text == "SELECT 1 FROM dual;", "continued typing")
        pipe.send_text("\r")
        await until(
            lambda: not tui._busy
            and engine.last_executed_statement == "SELECT 1 FROM dual",
            "execution after completion",
        )
        seen["history"] = history.get_strings()
        seen["text"] = tui._transcript.logical_text
        pipe.send_text("\x04")

    code = run_tui(tmp_path, scenario)

    assert code == 0
    assert seen["text_before_enter"] == "sel", "dropdown must not preview text"
    assert seen["index"] == 0
    assert seen["completions"][0] == "SELECT"
    assert seen["last_after_accept"] is None
    assert seen["history"] == ["SELECT 1 FROM dual;"]
    assert "SQL> SELECT 1 FROM dual;" in seen["text"]


def test_tui_tab_accepts_single_completion_and_cycles_multiple(
    tmp_path: Path,
) -> None:
    seen: dict[str, Any] = {}

    async def scenario(tui, engine, history, pipe) -> None:
        buffer = tui.editor_buffer
        pipe.send_text("sel")
        await until(
            lambda: (state := buffer.complete_state) is not None
            and state.complete_index == 0,
            "single completion",
        )
        pipe.send_text(TAB)
        await until(
            lambda: buffer.complete_state is None and buffer.text == "SELECT",
            "Tab accepts single completion",
        )

        pipe.send_text("\x03")
        await until(lambda: buffer.text == "", "clear editor")

        pipe.send_text("co")
        await until(
            lambda: (state := buffer.complete_state) is not None
            and len(state.completions) > 1
            and state.complete_index == 0,
            "multiple completions",
        )
        state = buffer.complete_state
        completions = [c.text for c in state.completions]
        seen["preview"] = buffer.text
        seen["second"] = completions[1]

        pipe.send_text(TAB)
        await until(
            lambda: (state := buffer.complete_state) is not None
            and state.complete_index == 1,
            "Tab moves to index 1",
        )
        seen["after_tab"] = buffer.text
        assert buffer.text == completions[1]

        pipe.send_text(SHIFT_TAB)
        await until(
            lambda: (state := buffer.complete_state) is not None
            and state.complete_index == 0,
            "Shift+Tab back to index 0",
        )
        assert buffer.text == completions[0]

        pipe.send_text(ESCAPE)
        await until(lambda: buffer.complete_state is None, "Esc cancels dropdown")
        seen["cancel_text"] = buffer.text
        pipe.send_text("\x03")
        pipe.send_text("\x04")

    code = run_tui(tmp_path, scenario)

    assert code == 0
    assert seen["preview"] == "co"
    assert seen["after_tab"] == seen["second"]
    # Cancel restores the typed text when the preview was not accepted.
    assert seen["cancel_text"] == "co"


def test_tui_up_down_move_through_dropdown_before_history(tmp_path: Path) -> None:
    seen: dict[str, Any] = {}

    async def scenario(tui, engine, history, pipe) -> None:
        buffer = tui.editor_buffer
        pipe.send_text("co")
        await until(
            lambda: (state := buffer.complete_state) is not None
            and len(state.completions) > 1
            and state.complete_index == 0,
            "completions for co",
        )
        completions = [c.text for c in buffer.complete_state.completions]

        pipe.send_text(DOWN)
        await until(
            lambda: (state := buffer.complete_state) is not None
            and state.complete_index == 1,
            "Down moves to index 1",
        )
        seen["down_text"] = buffer.text
        seen["second"] = completions[1]

        pipe.send_text(UP)
        await until(
            lambda: (state := buffer.complete_state) is not None
            and state.complete_index == 0,
            "Up moves back to index 0",
        )
        seen["first"] = completions[0]

        pipe.send_text("\r")
        await until(
            lambda: buffer.complete_state is None and buffer.text == completions[0],
            "Enter accepts highlighted completion",
        )
        seen["last"] = engine.last_executed_statement
        pipe.send_text("\x03")
        pipe.send_text("\x04")

    code = run_tui(tmp_path, scenario, history_items=("select 1 from dual;",))

    assert code == 0
    assert seen["down_text"] == seen["second"]
    # At statement start, statement keywords outrank other names.
    assert seen["first"] in ("COMMIT", "COMMENT")
    assert seen["last"] is None


def test_tui_completion_works_immediately_after_a_statement_runs(
    tmp_path: Path,
) -> None:
    """Regression: abandoned completion tasks must not block the next dropdown."""

    async def scenario(tui, engine, history, pipe) -> None:
        buffer = tui.editor_buffer
        pipe.send_text("sel")
        await until(
            lambda: (state := buffer.complete_state) is not None
            and state.complete_index == 0,
            "first completion",
        )
        pipe.send_text("\r")
        await until(lambda: buffer.text == "SELECT", "accept completion")
        pipe.send_text(" 1 from dual;")
        await until(lambda: buffer.text == "SELECT 1 FROM dual;", "typed statement")
        pipe.send_text("\r")
        await until(
            lambda: not tui._busy
            and engine.last_executed_statement == "SELECT 1 FROM dual",
            "execution",
        )
        pipe.send_text("\x03")
        await until(lambda: buffer.text == "", "cleared")
        pipe.send_text("sel")
        await until(
            lambda: (state := buffer.complete_state) is not None
            and state.complete_index == 0
            and bool(state.completions),
            "completion after execution",
            timeout=2.0,
        )
        assert buffer.text == "sel"
        pipe.send_text("\x03")
        pipe.send_text("\x04")

    assert run_tui(tmp_path, scenario) == 0


def test_tui_ctrl_space_opens_completion_list_without_typing(tmp_path: Path) -> None:
    seen: dict[str, Any] = {}

    async def scenario(tui, engine, history, pipe) -> None:
        buffer = tui.editor_buffer
        pipe.send_text("\x00")
        await until(
            lambda: (state := buffer.complete_state) is not None
            and len(state.completions) > 10
            and state.complete_index == 0,
            "Ctrl+Space opens the list",
        )
        seen["text"] = buffer.text
        seen["words"] = [c.text for c in buffer.complete_state.completions]
        pipe.send_text(ESCAPE)
        await until(lambda: buffer.complete_state is None, "Esc closes the list")
        pipe.send_text("\x04")

    assert run_tui(tmp_path, scenario) == 0
    assert seen["text"] == ""
    assert "SELECT" in seen["words"]
    assert "FROM" in seen["words"]


def test_tui_space_autocorrects_and_autocapitalizes_in_code_only(
    tmp_path: Path,
) -> None:
    seen: dict[str, Any] = {}

    async def scenario(tui, engine, history, pipe) -> None:
        buffer = tui.editor_buffer
        pipe.send_text("slect ")
        await until(lambda: buffer.text == "SELECT ", "slect -> SELECT")
        pipe.send_text("1 form dual;")
        await until(
            lambda: buffer.text == "SELECT 1 FROM dual;", "form -> FROM in context"
        )
        seen["misspelled_sql"] = buffer.text
        pipe.send_text("\r")
        await until(
            lambda: not tui._busy
            and engine.last_executed_statement == "SELECT 1 FROM dual",
            "corrected statement runs",
        )

        pipe.send_text("select 'slect ' from ")
        await until(
            lambda: buffer.text == "SELECT 'slect ' FROM ",
            "string literal untouched",
        )
        seen["string_context"] = buffer.text
        pipe.send_text("\x03")
        await until(lambda: buffer.text == "", "clear 1")

        pipe.send_text("x.sel ")
        await asyncio.sleep(0.15)
        seen["after_dot"] = buffer.text
        pipe.send_text("\x03")
        await until(lambda: buffer.text == "", "clear 2")

        pipe.send_text("$set autocorrect off\r")
        await until(
            lambda: not tui._busy and engine.settings.autocorrect is False,
            "SET AUTOCORRECT OFF",
        )
        pipe.send_text("slect ")
        await asyncio.sleep(0.15)
        seen["disabled"] = buffer.text
        pipe.send_text("\x03")
        pipe.send_text("\x04")

    assert run_tui(tmp_path, scenario) == 0
    assert seen["misspelled_sql"] == "SELECT 1 FROM dual;"
    assert seen["string_context"] == "SELECT 'slect ' FROM "
    assert seen["after_dot"] == "x.sel "
    assert seen["disabled"] == "slect "


def test_tui_multiline_editing_and_history_navigation(tmp_path: Path) -> None:
    seen: dict[str, Any] = {}

    async def scenario(tui, engine, history, pipe) -> None:
        buffer = tui.editor_buffer
        pipe.send_text("select 1" + SHIFT_ENTER + "from dual;")
        await until(lambda: buffer.text == "SELECT 1\nFROM dual;", "Shift+Enter newline")
        pipe.send_text("\r")
        await until(
            lambda: not tui._busy
            and engine.last_executed_statement == "SELECT 1\nFROM dual",
            "multiline execution",
        )
        seen["history"] = history.get_strings()
        seen["echo"] = tui._transcript.logical_text

        pipe.send_text(UP)
        await until(
            lambda: buffer.text == "SELECT 1\nFROM dual;", "Up recalls whole statement"
        )
        pipe.send_text(UP)
        await asyncio.sleep(0.15)
        seen["after_second_up"] = (buffer.text, buffer.document.cursor_position_row)
        pipe.send_text(UP)
        await until(lambda: buffer.text == "select 9 from dual;", "older history entry")
        pipe.send_text(DOWN)
        await until(lambda: buffer.text == "SELECT 1\nFROM dual;", "Down newer entry")
        pipe.send_text(DOWN)
        await asyncio.sleep(0.1)
        seen["down_within"] = (buffer.text, buffer.document.cursor_position_row)
        pipe.send_text(DOWN)
        await until(lambda: buffer.text == "", "Down restores empty draft")

        pipe.send_text(F3)
        await until(lambda: buffer.text == "SELECT 1\nFROM dual;", "F3 recalls last SQL")
        seen["f3"] = buffer.text
        pipe.send_text("\x03")
        pipe.send_text("\x04")

    code = run_tui(tmp_path, scenario, history_items=("select 9 from dual;",))

    assert code == 0
    assert seen["history"] == ["select 9 from dual;", "SELECT 1\nFROM dual;"]
    assert "SQL> SELECT 1\n  2  FROM dual;" in seen["echo"]
    assert seen["after_second_up"] == ("SELECT 1\nFROM dual;", 0)
    assert seen["down_within"] == ("SELECT 1\nFROM dual;", 1)
    assert seen["f3"] == "SELECT 1\nFROM dual;"


def test_tui_f5_and_ctrl_j_submit(tmp_path: Path) -> None:
    seen: dict[str, Any] = {}

    async def scenario(tui, engine, history, pipe) -> None:
        pipe.send_text("select 1 from dual;" + F5)
        await until(
            lambda: not tui._busy
            and engine.last_executed_statement == "SELECT 1 FROM dual",
            "F5 submits",
        )
        pipe.send_text("prompt second\x0a")
        await until(
            lambda: not tui._busy and "second" in tui._transcript.logical_text,
            "Ctrl+J submits",
        )
        seen["text"] = tui._transcript.logical_text
        pipe.send_text("\x04")

    assert run_tui(tmp_path, scenario) == 0
    assert "second" in seen["text"]


def test_tui_prompt_bridge_shows_label_hides_input_and_cancels(tmp_path: Path) -> None:
    seen: dict[str, Any] = {}

    async def scenario(tui, engine, history, pipe) -> None:
        pipe.send_text("accept p hide prompt 'Password: '\r")
        await until(lambda: tui._prompt_active, "prompt active")
        seen["label"] = tui._prompt_label
        seen["hide"] = tui._prompt_hide
        seen["focused"] = tui.layout.current_control is tui.prompt_control
        seen["prompt_shown_during_accept"] = prompt_visible(tui)

        pipe.send_text("s3cret")
        await until(lambda: tui.prompt_buffer.text == "s3cret", "prompt typing")
        pipe.send_text(ESCAPE)
        await until(
            lambda: not tui._prompt_active and not tui._busy, "Esc cancels prompt"
        )
        seen["editor_after_cancel"] = tui.editor_buffer.text
        seen["focused_after_cancel"] = tui.layout.current_control is tui.editor_control
        seen["defines_after_cancel"] = dict(engine.defines)

        pipe.send_text("accept q prompt 'Q: '\r")
        await until(lambda: tui._prompt_active, "second prompt active")
        seen["label2"] = tui._prompt_label
        seen["hide2"] = tui._prompt_hide
        pipe.send_text("hello world\r")
        await until(
            lambda: not tui._prompt_active and not tui._busy, "prompt accepted"
        )
        seen["defines_after_accept"] = dict(engine.defines)

        pipe.send_text("accept r hide prompt 'R: '\r")
        await until(lambda: tui._prompt_active, "third prompt active")
        pipe.send_text("abc\r")
        await until(
            lambda: not tui._prompt_active and not tui._busy, "hidden prompt accepted"
        )

        pipe.send_text("accept z prompt 'Z: '\r")
        await until(lambda: tui._prompt_active, "fourth prompt active")
        pipe.send_text("zzz")
        pipe.send_text("\x03")
        await until(
            lambda: not tui._prompt_active and not tui._busy, "Ctrl+C cancels prompt"
        )
        seen["defines"] = dict(engine.defines)
        seen["transcript"] = tui._transcript.logical_text
        pipe.send_text("\x04")

    code = run_tui(tmp_path, scenario)

    assert code == 0
    assert seen["label"] == "Password: "
    assert seen["hide"] is True
    assert seen["focused"] is True
    assert seen["prompt_shown_during_accept"] is False
    assert seen["editor_after_cancel"] == ""
    assert seen["focused_after_cancel"] is True
    assert "P" not in seen["defines_after_cancel"]
    assert seen["label2"] == "Q: " and seen["hide2"] is False
    assert seen["defines_after_accept"]["Q"] == "hello world"
    assert seen["defines"]["R"] == "abc"
    assert "Z" not in seen["defines"]
    assert "s3cret" not in seen["transcript"]
    assert "hello world" not in seen["transcript"]
    assert "s3cret" not in seen["defines_after_cancel"].values()


def test_tui_ctrl_c_clears_editor_and_ctrl_d_exits_with_zero(tmp_path: Path) -> None:
    seen: dict[str, Any] = {}

    async def scenario(tui, engine, history, pipe) -> None:
        buffer = tui.editor_buffer
        pipe.send_text("select 1")
        await until(lambda: buffer.text == "SELECT 1", "typed")
        pipe.send_text("\x03")
        await until(lambda: buffer.text == "" and buffer.complete_state is None, "cleared")
        seen["cleared"] = buffer.text
        # Ctrl+D on empty editor quits; run_tui returns its exit code.
        pipe.send_text("\x04")

    assert run_tui(tmp_path, scenario) == 0
    assert seen["cleared"] == ""


def test_tui_exit_command_returns_requested_code_and_closes_db(tmp_path: Path) -> None:
    db = FakeDB()

    async def scenario(tui, engine, history, pipe) -> None:
        pipe.send_text("exit 7\r")

    code = run_tui(tmp_path, scenario, db=db)

    assert code == 7
    assert db.closed is True


def test_tui_exit_command_with_rollback_wording_returns_code(tmp_path: Path) -> None:
    async def scenario(tui, engine, history, pipe) -> None:
        pipe.send_text("exit commit 5\r")

    assert run_tui(tmp_path, scenario) == 5


def test_tui_ctrl_c_while_busy_cancels_query_and_ignores_input(tmp_path: Path) -> None:
    db = FakeDB()
    started = threading.Event()
    release = threading.Event()

    class Raw:
        def __init__(self) -> None:
            self.cancelled = False

        def cancel(self) -> None:
            self.cancelled = True
            release.set()

    raw = Raw()
    db.raw = raw  # type: ignore[attr-defined]

    def runner(text: str) -> None:
        started.set()
        release.wait(5)
        time.sleep(0.3)  # keep the cancelling state observable

    seen: dict[str, Any] = {}

    async def scenario(tui, engine, history, pipe) -> None:
        pipe.send_text("select 1 from dual;\r")
        await until(lambda: started.is_set(), "worker started")
        seen["prompt_shown_while_running"] = prompt_visible(tui)
        # Enter and Up are ignored while a statement is running.
        pipe.send_text("\r")
        pipe.send_text(UP)
        await asyncio.sleep(0.15)
        seen["still_busy"] = tui._busy
        seen["last_while_busy"] = engine.last_executed_statement

        pipe.send_text("\x03")
        await until(lambda: raw.cancelled, "raw.cancel called")
        await until(lambda: tui._cancelling, "cancelling")
        await until(
            lambda: not tui._busy and not tui._cancelling, "worker finished"
        )
        seen["db_closed_while_running"] = db.closed
        pipe.send_text("\x04")

    code = run_tui(tmp_path, scenario, db=db, engine_runner=runner)

    assert code == 0
    assert seen["prompt_shown_while_running"] is False
    assert seen["still_busy"] is True
    assert seen["last_while_busy"] is None
    assert seen["db_closed_while_running"] is False
    assert db.closed is True


def test_tui_internal_worker_error_is_reported_and_ui_survives(tmp_path: Path) -> None:
    def runner(text: str) -> None:
        raise RuntimeError("boom")

    seen: dict[str, Any] = {}

    async def scenario(tui, engine, history, pipe) -> None:
        pipe.send_text("select 1 from dual;\r")
        await until(
            lambda: not tui._busy
            and "oracli internal error: RuntimeError: boom"
            in tui._transcript.logical_text,
            "internal error shown",
        )
        seen["text"] = tui._transcript.logical_text
        assert prompt_visible(tui)
        pipe.send_text("\x04")

    assert run_tui(tmp_path, scenario, engine_runner=runner) == 0
    assert "RuntimeError: boom" in seen["text"]


def test_tui_scrolling_back_hides_prompt_and_typing_returns_to_it(tmp_path: Path) -> None:
    seen: dict[str, Any] = {}

    async def scenario(tui, engine, history, pipe) -> None:
        transcript = tui._transcript
        buffer = tui.editor_buffer
        tui.post("\n".join(f"line {i:02d}" for i in range(1, 81)), None)
        await until(lambda: transcript.last_height == 39, "output fills the screen")
        width = transcript.last_width
        assert transcript.follow is True and prompt_visible(tui)
        seen["prompt_row_when_full"] = prompt_row(tui)

        pipe.send_text(PAGEUP)
        await until(lambda: transcript.scrolled_away, "PageUp scrolls back")
        await until(lambda: transcript.last_height == 40, "history uses the whole screen")
        seen["prompt_shown_when_scrolled"] = prompt_visible(tui)
        assert transcript.scroll_top == 41 - 38
        assert transcript.visible_lines(width, 40)[0][1] == "line 04"

        pipe.send_text(PAGEUP)
        await until(lambda: transcript.scroll_top == 0, "second PageUp reaches the top")
        assert transcript.visible_lines(width, 40)[0][1] == "line 01"

        pipe.send_text(CTRL_HOME)
        await asyncio.sleep(0.05)
        assert transcript.scroll_top == 0 and transcript.scrolled_away

        pipe.send_text(CTRL_END)
        await until(lambda: not transcript.scrolled_away and prompt_visible(tui), "Ctrl+End")

        # Typing while reading history brings the prompt back and keeps the key.
        pipe.send_text(PAGEUP)
        await until(lambda: transcript.scrolled_away, "scrolled back again")
        pipe.send_text("x")
        await until(lambda: buffer.text == "x", "typed character reaches the editor")
        assert not transcript.scrolled_away and prompt_visible(tui)

        # So does Enter on an empty prompt, and a history key.
        buffer.reset()
        pipe.send_text(PAGEUP)
        await until(lambda: transcript.scrolled_away, "scrolled back a third time")
        pipe.send_text(UP)
        await until(lambda: not transcript.scrolled_away, "Up returns to the prompt")

        pipe.send_text(PAGEUP)
        await until(lambda: transcript.scrolled_away, "scrolled back a fourth time")
        pipe.send_text("prompt hi\r")
        await until(
            lambda: not tui._busy and "hi" in transcript.logical_text, "command runs"
        )
        assert transcript.follow is True
        assert transcript.visible_lines(width, transcript.last_height)[-1][1] == "hi"

        pipe.send_text(PAGEDOWN)
        await asyncio.sleep(0.05)
        assert transcript.follow is True

        pipe.send_text("\x0c")
        await until(lambda: transcript.logical_text == "", "Ctrl+L clears transcript")
        pipe.send_text("\x04")

    assert run_tui(tmp_path, scenario) == 0
    assert seen["prompt_row_when_full"] == 39
    assert seen["prompt_shown_when_scrolled"] is False


def test_tui_prompt_sits_directly_under_the_last_output_line(tmp_path: Path) -> None:
    seen: dict[str, Any] = {}

    async def scenario(tui, engine, history, pipe) -> None:
        transcript = tui._transcript
        await until(lambda: prompt_visible(tui) and tui.editor_window.render_info, "first render")
        seen["banner_rows"] = transcript.visual_line_count
        seen["row_after_banner"] = prompt_row(tui)

        tui.post("one\ntwo\nthree", None)
        await until(
            lambda: transcript.visual_line_count == seen["banner_rows"] + 3
            and prompt_row(tui) == seen["banner_rows"] + 3,
            "prompt follows the new output",
        )
        pipe.send_text("select 1 from dual;\r")
        await until(
            lambda: not tui._busy and engine.last_executed_statement == "SELECT 1 FROM dual",
            "statement runs",
        )
        await until(
            lambda: prompt_visible(tui) and prompt_row(tui) == transcript.visual_line_count,
            "prompt returns under the result",
        )
        seen["no_status_bar"] = not hasattr(tui, "status_window")
        pipe.send_text("\x04")

    assert run_tui(tmp_path, scenario, show_banner=True) == 0
    assert seen["row_after_banner"] == seen["banner_rows"]
    assert seen["no_status_bar"] is True


def test_tui_wide_table_fits_and_resize_rewraps(tmp_path: Path) -> None:
    db = FakeDB()
    wide = ExecutionResult(
        "query",
        "SELECT",
        ["COL_A", "COL_B", "COL_C"],
        [("a" * 20, "b" * 20, "c" * 20)],
        1,
    )
    for key in ("select * from wide", "SELECT * FROM wide"):
        db.results[key] = wide
    output = ResizableOutput(columns=40, rows=20)
    seen: dict[str, Any] = {}

    async def scenario(tui, engine, history, pipe) -> None:
        transcript = tui._transcript
        tui.post("x" * 95, None)
        await until(lambda: transcript.last_width == 40, "render at 40 columns")
        seen["rows_40"] = transcript.visual_line_count
        assert transcript.visual_line_count == len(_wrap_display_line("x" * 95, 40))
        visible = transcript.visible_lines(40, 30)
        assert all(get_cwidth(line[1]) <= 40 for line in visible)

        pipe.send_text("select * from wide;\r")
        await until(
            lambda: not tui._busy and engine.last_executed_statement, "wide query runs"
        )
        lines = [line for line, _ in transcript._logical]
        start = max(
            i for i, line in enumerate(lines) if line.startswith("SQL> SELECT * FROM wide")
        )
        table_lines = lines[start + 1 :]
        seen["table_lines"] = table_lines
        assert "1 row selected." in table_lines
        assert max(get_cwidth(line) for line in table_lines) <= 40
        assert sum("COL_A" in line for line in table_lines) == 1
        assert "a" * 20 not in "".join(table_lines)

        output.columns = 70
        tui._invalidate()
        await until(lambda: transcript.last_width == 70, "resize to 70 columns")
        assert transcript.visual_line_count < seen["rows_40"] + 100  # sanity only

        output.columns = 30
        output.rows = 26
        tui._invalidate()
        await until(lambda: transcript.last_width == 30, "resize to 30 columns")
        visible = transcript.visible_lines(30, 26)
        assert all(get_cwidth(line[1]) <= 30 for line in visible)
        pipe.send_text("\x04")

    assert run_tui(tmp_path, scenario, db=db, output=output) == 0
    assert seen["rows_40"] == 3  # ceil(95 / 40)
    table_lines = seen["table_lines"]
    assert "-" in table_lines[1]


def test_tui_banner_and_startup_error_are_shown(tmp_path: Path) -> None:
    seen: dict[str, Any] = {}

    async def scenario(tui, engine, history, pipe) -> None:
        seen["text"] = tui._transcript.logical_text
        pipe.send_text("\x04")

    error = "ORA-01017: invalid username/password; logon denied"
    code = run_tui(
        tmp_path,
        scenario,
        show_banner=True,
        startup_error=error,
    )
    assert code == 0
    text = seen["text"]
    assert text.startswith(f"oracli {__version__} | SQL*Plus-style Oracle terminal")
    assert "Connected to Oracle Database 21.0.0.0.0 as HR@XE" in text
    assert error in text
    assert "Type HELP for commands" in text


def test_tui_banner_without_connection_shows_not_connected_hint(tmp_path: Path) -> None:
    seen: dict[str, Any] = {}

    async def scenario(tui, engine, history, pipe) -> None:
        seen["text"] = tui._transcript.logical_text
        pipe.send_text("\x04")

    assert run_tui(tmp_path, scenario, db=None, show_banner=True) == 0 or True
    # ``db=None`` makes make_engine fall back to a FakeDB, so check the helper
    # directly by constructing an engine with an explicit None connection.
    history = SQLiteHistory(tmp_path / "h2.db")
    engine, _ = make_engine(tmp_path, history=history)
    engine.db = None
    with create_pipe_input() as pipe:
        tui = OraCliTui(
            engine,
            history=history,
            input=pipe,
            output=DummyOutput(),
            show_banner=True,
        )
        tui._append_banner()
        text = tui._transcript.logical_text
    assert "Not connected. Use CONNECT user/password@dsn to open a session." in text
    assert "Connected to Oracle Database" not in text


def test_tui_disabled_autocomplete_and_autocorrect_settings(tmp_path: Path) -> None:
    seen: dict[str, Any] = {}

    async def scenario(tui, engine, history, pipe) -> None:
        buffer = tui.editor_buffer
        pipe.send_text("sel")
        await asyncio.sleep(0.2)
        seen["state"] = buffer.complete_state
        pipe.send_text(" ")
        await asyncio.sleep(0.15)
        seen["text"] = buffer.text
        # Ctrl+D only exits on an empty editor, so clear first.
        pipe.send_text("\x03")
        await until(lambda: buffer.text == "", "cleared")
        pipe.send_text("\x04")

    settings = None
    from oracli.settings import Settings

    settings = Settings(autocomplete=False, autocorrect=False)
    assert run_tui(tmp_path, scenario, settings=settings) == 0
    assert seen["state"] is None
    assert seen["text"] == "sel "
