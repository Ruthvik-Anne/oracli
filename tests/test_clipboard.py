from __future__ import annotations

from pathlib import Path
from typing import Any

from prompt_toolkit.data_structures import Point
from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType

from oracli.tui import TranscriptControl
from tests.test_tui import run_tui, until


def mouse(kind: MouseEventType, x: int, y: int, button: MouseButton = MouseButton.LEFT) -> MouseEvent:
    return MouseEvent(position=Point(x=x, y=y), event_type=kind, button=button, modifiers=frozenset())


def drag(control: Any, start: tuple[int, int], end: tuple[int, int]) -> None:
    control.mouse_handler(mouse(MouseEventType.MOUSE_DOWN, *start))
    control.mouse_handler(mouse(MouseEventType.MOUSE_MOVE, *end))
    control.mouse_handler(mouse(MouseEventType.MOUSE_UP, *end, MouseButton.NONE))


def _control(copied: list[str]) -> TranscriptControl:
    control = TranscriptControl(on_copy=copied.append)
    control.append("alpha beta\ngamma delta\nepsilon", None)
    control.visible_lines(40, 10)
    return control


def test_dragging_copies_within_and_across_lines_in_either_direction() -> None:
    copied: list[str] = []
    control = _control(copied)

    drag(control, (6, 0), (9, 0))
    drag(control, (6, 0), (4, 1))
    drag(control, (4, 1), (6, 0))

    assert copied == ["beta", "beta\ngamma", "beta\ngamma"]


def test_a_plain_click_copies_nothing_and_selection_is_highlighted() -> None:
    copied: list[str] = []
    control = _control(copied)

    drag(control, (2, 0), (2, 0))
    assert copied == []

    drag(control, (0, 0), (4, 0))
    line = control.create_content(40, 10).get_line(0)
    assert [text for style, text in line if "class:selected" in style] == ["alpha"]

    control.clear()
    assert control.selected_text == ""


def test_right_click_on_the_transcript_asks_for_a_paste() -> None:
    pasted: list[int] = []
    control = TranscriptControl(on_paste=lambda: pasted.append(1))

    control.mouse_handler(mouse(MouseEventType.MOUSE_DOWN, 0, 0, MouseButton.RIGHT))

    assert pasted == [1]


def test_tui_right_click_pastes_without_running_or_correcting(tmp_path: Path) -> None:
    seen: dict[str, Any] = {}

    async def scenario(tui, engine, history, pipe) -> None:
        tui.clipboard.set("selct 1\r\nfrom dual;\r\n")
        tui.editor_control.mouse_handler(mouse(MouseEventType.MOUSE_DOWN, 0, 0, MouseButton.RIGHT))
        await until(lambda: tui.editor_buffer.text != "", "pasted")
        seen["text"] = tui.editor_buffer.text
        seen["ran"] = engine.last_executed_statement
        pipe.send_text("\x03\x04")

    assert run_tui(tmp_path, scenario) == 0
    assert seen["text"] == "selct 1\nfrom dual;"
    assert seen["ran"] is None
