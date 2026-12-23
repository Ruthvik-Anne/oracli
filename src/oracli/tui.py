"""Full-screen TUI for oracli.

The screen behaves like a terminal running SQL*Plus: output flows from the top and
the inline SQL editor (``SQL>`` plus numbered continuation lines) sits directly
under the last line. Once output fills the screen, the prompt stays at the
bottom and older output scrolls away above it. Scrolling back (PgUp, wheel)
hides the prompt so the whole screen shows history, like terminal scrollback;
typing or Ctrl+End returns to it. There is no status bar, no side pane and no tabs.

Threading model
---------------
* The editor, transcript control, prompt bridge and all prompt_toolkit objects
  live on the UI thread.
* Each submitted statement runs :meth:`Engine.run_interactive` on a short-lived
  worker thread. Output is appended to the transcript through a lock-protected
  control and the UI is invalidated with prompt_toolkit's thread-safe
  ``Application.invalidate``.
* When the engine needs input (``ACCEPT``, ``CONNECT`` password, ``&``
  substitution), the worker blocks on a future. The UI shows a one-line prompt
  row, focuses its buffer, and resolves the future when the user answers.
* Schema snapshots are refreshed on the engine thread. Completion reads those
  immutable snapshot objects, never an ``oracledb`` connection, and runs
  synchronously in the event loop: prompt_toolkit's ``ThreadedCompleter`` blocks
  a default-executor thread on every abandoned completion, which leaks threads
  and can hang process exit.
"""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import Future
from typing import Any, Callable, Iterable, Sequence

from prompt_toolkit.application import Application
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.completion import CompleteEvent, Completer, Completion
from prompt_toolkit.data_structures import Point
from prompt_toolkit.document import Document
from prompt_toolkit.enums import EditingMode
from prompt_toolkit.filters import Condition
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import Float, FloatContainer, HSplit, Layout, Window
from prompt_toolkit.layout.containers import ConditionalContainer
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl, UIContent, UIControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.layout.menus import CompletionsMenu
from prompt_toolkit.layout.processors import ConditionalProcessor, PasswordProcessor
from prompt_toolkit.lexers import PygmentsLexer
from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType
from prompt_toolkit.output import Output
from prompt_toolkit.styles import Style
from prompt_toolkit.utils import get_cwidth
from pygments.lexers.sql import SqlLexer

from oracli import __version__
from oracli.completion import SqlCompleter
from oracli.clipboard import MemoryClipboard, system_clipboard
from oracli.corrector import AutoCorrector
from oracli.feedback import Feedback
from oracli.engine import Engine
from oracli.history import SQLiteHistory
from oracli.render import STYLE_ERROR
from oracli.prose import label_width, wrap_prose
from oracli.schema import SchemaSnapshot
from oracli.terminal import SHIFT_ENTER_KEY, create_platform_input
from oracli.theme import DARK_DEFAULT, detect_background, style_rules

__all__ = ["OraCliTui", "TranscriptControl", "TUI_STYLE"]

# -- styling -----------------------------------------------------------------

_STYLE_MAP: dict[str, str] = {
    "": "",
    "bold": "bold",
    "dim": "class:out-dim",
    "prose": "class:out-prose",
    "heading": "class:out-heading",
    "cyan": "class:out-cyan",
    "bold cyan": "class:out-cyan bold",
    "red": "class:out-red",
    "bold red": "class:out-red bold",
    "yellow": "class:out-yellow",
    "bold yellow": "class:out-yellow bold",
    "green": "class:out-green",
    "bold green": "class:out-green bold",
    "magenta": "class:out-magenta",
    "bold magenta": "class:out-magenta bold",
    "white": "",
    "bold white": "bold",
    "underline": "underline",
    "bold underline": "bold underline",
}

_COLOR_NAMES = {
    "black",
    "red",
    "green",
    "yellow",
    "blue",
    "magenta",
    "cyan",
    "white",
    "gray",
    "grey",
}


def map_style(style: str | None) -> str:
    """Translate an engine/Rich-style name to prompt_toolkit fragment style."""
    if not style:
        return ""
    key = " ".join(str(style).lower().split())
    if key in _STYLE_MAP:
        return _STYLE_MAP[key]
    tokens: list[str] = []
    for token in key.split():
        if token in ("bold", "dim", "italic", "underline", "reverse", "strike"):
            tokens.append(token)
        elif token in _COLOR_NAMES:
            if token in ("gray", "grey"):
                tokens.append("class:out-dim")
            elif token not in ("white", "black"):  # those are the default text colour
                tokens.append(f"class:out-{token}")
        else:
            return ""
    return " ".join(tokens)


# The dark-background palette; a running app builds its own from the real one.
TUI_STYLE = Style.from_dict(style_rules(DARK_DEFAULT))

_PROMPT_WIDTH = 5
_EDITOR_MAX_LINES = 12


# -- transcript control ------------------------------------------------------


def _wrap_display_line(text: str, width: int) -> list[str]:
    """Hard-wrap one logical line to ``width`` terminal cells.

    Tables stay aligned because no words are re-flowed. Tabs are expanded and
    wide (CJK) characters count as two cells.
    """
    width = max(1, int(width))
    text = text.replace("\t", "    ")
    if not text:
        return [""]
    lines: list[str] = []
    current: list[str] = []
    current_width = 0
    for ch in text:
        code = ord(ch)
        if code < 32 or code == 127:
            continue
        cell = get_cwidth(ch)
        if cell == 0:
            current.append(ch)
            continue
        if current_width + cell > width and current:
            lines.append("".join(current))
            current = []
            current_width = 0
        current.append(ch)
        current_width += cell
        if current_width >= width:
            lines.append("".join(current))
            current = []
            current_width = 0
    if current or not lines:
        lines.append("".join(current))
    return lines


# Text in these styles is explanation, so it wraps between words.
_WORD_WRAPPED = ("out-prose", "out-heading", "out-yellow", "out-red")


class TranscriptControl(UIControl):
    """Scrollable transcript that renders only its visible slice.

    ``Window`` normally owns scrolling, but table outputs must be wrapped at
    the exact pane width before they reach it. This control keeps every
    logical line, wraps it into visual lines for the current width, and returns
    only the ``height`` lines that should be visible. The outer ``Window``
    therefore always sees content that fits and never scrolls on its own.
    """

    def __init__(
        self,
        *,
        on_scroll: Callable[[], None] | None = None,
        on_copy: Callable[[str], None] | None = None,
        on_paste: Callable[[], None] | None = None,
    ) -> None:
        self._on_copy = on_copy
        self._on_paste = on_paste
        # Mouse selection as (visual row, character) ends; None when nothing is selected.
        self._anchor: tuple[int, int] | None = None
        self._head: tuple[int, int] | None = None
        self._selecting = False
        # Avoid importing prompt_toolkit.application at module import time
        # cycles; the type is structural.
        self._on_scroll = on_scroll
        self._lock = threading.RLock()
        self._logical: list[tuple[str, str]] = []
        self._cache_width: int | None = None
        self._visual: list[tuple[str, str]] = []
        self._cache_processed = 0
        self._follow = True
        self._scroll_top = 0
        self._last_width = 80
        self._last_height = 20

    # -- writing -----------------------------------------------------------
    def append(self, text: str, style: str | None = None) -> None:
        """Append one block (it may contain newlines) to the transcript."""
        block = str(text).replace("\r\n", "\n").replace("\r", "\n")
        mapped = map_style(style)
        new_lines = [(line, mapped) for line in block.split("\n")]
        with self._lock:
            self._logical.extend(new_lines)
            if self._cache_width is not None:
                for line, line_style in self._logical[self._cache_processed :]:
                    for chunk in self._wrap(line, line_style, self._cache_width):
                        self._visual.append((chunk, line_style))
                self._cache_processed = len(self._logical)

    def clear(self) -> None:
        with self._lock:
            self._anchor = self._head = None
            self._logical.clear()
            self._visual.clear()
            self._cache_processed = 0
            self._follow = True
            self._scroll_top = 0

    # -- cache / geometry --------------------------------------------------
    @staticmethod
    def _wrap(line: str, style: str, width: int) -> list[str]:
        if any(name in style for name in _WORD_WRAPPED):
            return wrap_prose(line, width)
        return _wrap_display_line(line, width)

    def _ensure_cache_locked(self, width: int) -> None:
        width = max(1, int(width))
        if self._cache_width != width:
            self._anchor = self._head = None  # rows move when text rewraps
            visual: list[tuple[str, str]] = []
            for line, style in self._logical:
                for chunk in self._wrap(line, style, width):
                    visual.append((chunk, style))
            self._visual = visual
            self._cache_width = width
            self._cache_processed = len(self._logical)
        elif self._cache_processed < len(self._logical):
            for line, style in self._logical[self._cache_processed :]:
                for chunk in self._wrap(line, style, width):
                    self._visual.append((chunk, style))
            self._cache_processed = len(self._logical)

    def _ensure_for_last_width(self) -> None:
        self._ensure_cache_locked(self._last_width)

    @property
    def last_width(self) -> int:
        with self._lock:
            return self._last_width

    @property
    def last_height(self) -> int:
        with self._lock:
            return self._last_height

    @property
    def follow(self) -> bool:
        with self._lock:
            return self._follow

    @property
    def scrolled_away(self) -> bool:
        """True while the user has scrolled back from the newest output."""
        with self._lock:
            return not self._follow

    @property
    def paused(self) -> bool:
        with self._lock:
            total = len(self._visual) if self._cache_width is not None else 0
            return (not self._follow) and total > self._last_height

    @property
    def scroll_top(self) -> int:
        with self._lock:
            return self._scroll_top

    @property
    def visual_line_count(self) -> int:
        with self._lock:
            self._ensure_for_last_width()
            return len(self._visual)

    @property
    def logical_text(self) -> str:
        with self._lock:
            return "\n".join(line for line, _ in self._logical)

    # -- scrolling ---------------------------------------------------------
    def _max_top_locked(self) -> int:
        return max(0, len(self._visual) - max(1, self._last_height))

    def _current_top_locked(self) -> int:
        max_top = self._max_top_locked()
        if self._follow:
            return max_top
        return min(max(0, self._scroll_top), max_top)

    def follow_bottom(self) -> None:
        with self._lock:
            self._follow = True

    def scroll_up(self, lines: int = 1) -> None:
        with self._lock:
            self._ensure_for_last_width()
            max_top = self._max_top_locked()
            if max_top <= 0:
                self._follow = True
                self._scroll_top = 0
                return
            top = self._current_top_locked()
            new_top = max(0, top - max(1, int(lines)))
            self._scroll_top = new_top
            self._follow = False

    def scroll_down(self, lines: int = 1) -> None:
        with self._lock:
            self._ensure_for_last_width()
            max_top = self._max_top_locked()
            if max_top <= 0:
                self._follow = True
                self._scroll_top = 0
                return
            top = self._current_top_locked()
            new_top = min(max_top, top + max(1, int(lines)))
            self._scroll_top = new_top
            self._follow = new_top >= max_top

    def page_up(self) -> None:
        with self._lock:
            self._ensure_for_last_width()
            page = max(1, self._last_height - 1)
        self.scroll_up(page)

    def page_down(self) -> None:
        with self._lock:
            self._ensure_for_last_width()
            page = max(1, self._last_height - 1)
        self.scroll_down(page)

    def scroll_home(self) -> None:
        with self._lock:
            self._ensure_for_last_width()
            if self._max_top_locked() <= 0:
                self._follow = True
                self._scroll_top = 0
                return
            self._follow = False
            self._scroll_top = 0

    def scroll_end(self) -> None:
        self.follow_bottom()

    # -- prompt_toolkit UIControl -----------------------------------------
    def create_content(self, width: int, height: int) -> UIContent:
        with self._lock:
            width_changed = (
                self._cache_width is not None and self._cache_width != max(1, int(width))
            )
            self._last_width = max(1, int(width))
            self._last_height = max(1, int(height))
            self._ensure_cache_locked(self._last_width)
            if height <= 0 or width <= 0:
                return UIContent(line_count=0, show_cursor=False)
            max_top = self._max_top_locked()
            if max_top == 0:
                # Everything fits, so there is nothing to scroll back to.
                self._follow = True
            if self._follow:
                top = max_top
            else:
                top = min(max(0, self._scroll_top), max_top)
            self._scroll_top = top
            visible = self._visual[top : top + height]

        if width_changed:
            # The layout sizes the transcript from its wrapped line count; ask for
            # another pass now that the width (and so the count) has changed.
            self._notify_scroll()

        def get_line(index: int) -> list[tuple[str, str]]:
            text, style = visible[index]
            split = label_width(text) if "out-prose" in style else 0
            if split:
                parts = [("class:out-label", text[:split]), (style, text[split:])]
            else:
                parts = [(style, text)]
            return _highlight(parts, self._selected_span(top + index, len(text)))

        return UIContent(
            get_line=get_line,
            line_count=len(visible),
            cursor_position=Point(x=0, y=0),
            show_cursor=False,
        )

    # -- selection ---------------------------------------------------------
    def _selected_span(self, row: int, length: int) -> tuple[int, int] | None:
        if self._anchor is None or self._head is None or self._anchor == self._head:
            return None
        (first, start), (last, end) = sorted((self._anchor, self._head))
        if not first <= row <= last:
            return None
        left = start if row == first else 0
        right = end + 1 if row == last else length
        left, right = min(left, length), min(right, length)
        return (left, right) if left < right else None

    @property
    def selected_text(self) -> str:
        """What the mouse has selected, one line per screen row."""
        with self._lock:
            if self._anchor is None or self._head is None or self._anchor == self._head:
                return ""
            first, last = sorted((self._anchor[0], self._head[0]))
            lines = []
            for row in range(first, min(last + 1, len(self._visual))):
                text = self._visual[row][0]
                span = self._selected_span(row, len(text))
                lines.append(text[span[0] : span[1]].rstrip() if span else "")
            return "\n".join(lines)

    def _point(self, mouse_event: MouseEvent) -> tuple[int, int]:
        with self._lock:
            row = self._scroll_top + mouse_event.position.y
            row = max(0, min(row, len(self._visual) - 1))
            return row, max(0, mouse_event.position.x)

    def _finish_selection(self) -> None:
        self._selecting = False
        text = self.selected_text
        if text and self._on_copy is not None:
            self._on_copy(text)

    def _handle_button(self, mouse_event: MouseEvent) -> Any:
        kind, button = mouse_event.event_type, mouse_event.button
        if kind == MouseEventType.MOUSE_DOWN and button == MouseButton.RIGHT:
            if self._on_paste is not None:
                self._on_paste()
            return None
        if kind == MouseEventType.MOUSE_DOWN:
            self._anchor = self._head = self._point(mouse_event)
            self._selecting = True
        elif kind == MouseEventType.MOUSE_MOVE and self._selecting:
            if button == MouseButton.NONE:  # released outside the transcript
                self._finish_selection()
            else:
                self._head = self._point(mouse_event)
        elif kind == MouseEventType.MOUSE_UP and self._selecting:
            self._head = self._point(mouse_event)
            self._finish_selection()
        else:
            return NotImplemented
        self._notify_scroll()  # redraw the highlight
        return None

    def mouse_handler(self, mouse_event: MouseEvent) -> Any:
        if mouse_event.event_type == MouseEventType.SCROLL_UP:
            self.scroll_up(3)
            self._notify_scroll()
            return None
        if mouse_event.event_type == MouseEventType.SCROLL_DOWN:
            self.scroll_down(3)
            self._notify_scroll()
            return None
        return self._handle_button(mouse_event)

    def _notify_scroll(self) -> None:
        callback = self._on_scroll
        if callback is not None:
            try:
                callback()
            except Exception:
                pass

    # -- test helpers ------------------------------------------------------
    def visible_lines(self, width: int, height: int) -> list[tuple[str, str]]:
        content = self.create_content(width, height)
        lines = [content.get_line(i) for i in range(content.line_count)]
        return [(parts[-1][0], "".join(text for _, text in parts)) for parts in lines]


# -- helpers -----------------------------------------------------------------


def _highlight(
    parts: list[tuple[str, str]], span: tuple[int, int] | None
) -> list[tuple[str, str]]:
    """Mark characters ``span[0]:span[1]`` of a styled line as selected."""
    if span is None:
        return parts
    result: list[tuple[str, str]] = []
    offset = 0
    for style, text in parts:
        left = max(0, min(len(text), span[0] - offset))
        right = max(0, min(len(text), span[1] - offset))
        for piece, extra in ((text[:left], ""), (text[left:right], " class:selected"), (text[right:], "")):
            if piece:
                result.append((style + extra, piece))
        offset += len(text)
    return result


class _EditorControl(BufferControl):
    """The editor: dragging copies the selection, right click pastes."""

    def __init__(self, *args: Any, on_copy: Callable[[str], None], on_paste: Callable[[], None], **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._on_copy = on_copy
        self._on_paste = on_paste

    def mouse_handler(self, mouse_event: MouseEvent) -> Any:
        if mouse_event.button == MouseButton.RIGHT:
            if mouse_event.event_type == MouseEventType.MOUSE_DOWN:
                self._on_paste()
            return None
        result = super().mouse_handler(mouse_event)
        if mouse_event.event_type == MouseEventType.MOUSE_UP and self.buffer.selection_state:
            start, end = self.buffer.document.selection_range()
            self._on_copy(self.buffer.text[start:end])
            # Leaving it selected would make the next Space replace the text.
            self.buffer.exit_selection()
        return result


class _FillerControl(FormattedTextControl):
    """The empty rows under the prompt still accept a right-click paste."""

    def __init__(self, on_paste: Callable[[], None]) -> None:
        super().__init__("")
        self._on_paste = on_paste

    def mouse_handler(self, mouse_event: MouseEvent) -> Any:
        if mouse_event.button == MouseButton.RIGHT and mouse_event.event_type == MouseEventType.MOUSE_DOWN:
            self._on_paste()
            return None
        return NotImplemented


class _TuiBuffer(Buffer):
    """Editor buffer with synchronous history loading.

    prompt_toolkit's ``Buffer.reset()`` cancels the background history loader
    and relies on a later render task to repopulate it. Our SQLite history is
    already in memory, so an Up pressed immediately after a statement finished
    could otherwise see an empty history for a few milliseconds. Loading the
    working lines synchronously removes that race.
    """

    _oracli_history_loaded: bool = False

    def reset(self, document: Document | None = None, append_to_history: bool = False) -> None:  # type: ignore[override]
        super().reset(document=document, append_to_history=append_to_history)
        self._oracli_history_loaded = False
        # The prompt is not rendered while a statement runs, so history cannot wait
        # for the next render; load it now so Up works the moment the prompt returns.
        if getattr(self, "history", None) is not None:
            self.load_history_if_not_yet_loaded()

    def load_history_if_not_yet_loaded(self) -> None:
        if self._oracli_history_loaded:
            return
        self._oracli_history_loaded = True
        history = self.history
        if history is None:
            return
        try:
            strings = list(history.load_history_strings())
        except Exception:
            return
        if not strings:
            return
        # SQLiteHistory yields newest first, matching History.load(): each
        # item is pushed to the left of the draft line.
        #
        # Setting ``working_index`` resets the cursor to 0 in prompt_toolkit,
        # and this loader can run lazily during a render after the user has
        # already typed into the fresh draft (e.g. right after Ctrl+C). Save
        # and restore the cursor so completions still see the end of the line.
        cursor = self.cursor_position
        for item in strings:
            self._working_lines.appendleft(item)
        self.working_index = len(self._working_lines) - 1
        self.cursor_position = min(cursor, len(self.text))


class _GatedCompleter(Completer):
    """Enable/disable an inner completer without rebuilding the buffer."""

    def __init__(self, inner: Completer, gate: Callable[[], bool]) -> None:
        self._inner = inner
        self._gate = gate

    def get_completions(
        self, document: Document, complete_event: CompleteEvent
    ) -> Iterable[Completion]:
        if not self._gate():
            return
        yield from self._inner.get_completions(document, complete_event)


def _is_clear_command(text: str) -> bool:
    normalized = " ".join(text.strip().rstrip(";").split()).lower()
    return normalized in ("clear", "clear screen")


class OraCliTui:
    """Full-screen prompt_toolkit application around an :class:`Engine`."""

    def __init__(
        self,
        engine: Engine,
        *,
        history: SQLiteHistory | None = None,
        input: Any | None = None,
        output: Output | None = None,
        completer: Completer | None = None,
        corrector: AutoCorrector | None = None,
        close_engine_on_exit: bool = True,
        show_banner: bool = True,
        startup_error: str | None = None,
        engine_runner: Callable[[str], Any] | None = None,
        background: tuple[int, int, int] | None = None,
        clipboard: Any | None = None,
    ) -> None:
        self.engine = engine
        self.history = history or engine.history
        if self.history is None:
            raise ValueError("OraCliTui needs a SQLiteHistory for the editor buffer")
        self._close_engine_on_exit = bool(close_engine_on_exit)
        self._engine_runner = engine_runner
        self._show_banner = bool(show_banner)
        self._startup_error = startup_error
        self._input = input
        # Only a real console touches the system clipboard.
        self.clipboard = clipboard or (
            system_clipboard() if input is None and output is None else MemoryClipboard()
        )
        # Ask a real terminal for its background before prompt_toolkit takes over.
        self.background = background or detect_background(
            query=input is None and output is None
        )
        if input is None and output is None:
            # Real interactive console on Windows gets Shift+Enter-aware input.
            self._input = create_platform_input()
        self._output = output

        self.model = engine.model
        self.feedback = Feedback(engine)
        # Completion text the user moved to with arrows/Tab but has not accepted.
        self._preview: str | None = None
        # (document text, cursor, typed word, replacement, rows, chosen) of the
        # correction Backspace can still undo, and all corrections of this draft.
        self._undo: tuple[str, int, str, str] | None = None
        self._applied: list[tuple[str, str, list[dict[str, float]], int]] = []
        self._schema_provider: Callable[[], SchemaSnapshot] = engine.get_schema
        base_completer: Completer = completer or SqlCompleter(
            self._schema_provider, self.model, column_loader=self._load_table_columns
        )
        self._sql_completer = base_completer if isinstance(base_completer, SqlCompleter) else None
        self._gated_completer = _GatedCompleter(
            base_completer, lambda: bool(self.engine.settings.autocomplete)
        )
        self.corrector = corrector or AutoCorrector(
            self._schema_provider,
            self.model,
            autocap=True,
            autocorrect=True,
            column_loader=self._load_table_columns,
            column_visible=self._column_visible,
        )

        self._busy = False
        self._cancelling = False
        self._closing = False
        self._exit_reason: str | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._worker_thread: threading.Thread | None = None

        # Prompt bridge state (worker -> UI via future).
        self._prompt_active = False
        self._prompt_hide = False
        self._prompt_label = ""
        self._prompt_future: Future[str | None] | None = None
        self._pending_prompt_future: Future[str | None] | None = None
        self._prompt_lock = threading.Lock()

        self._term_width = 80
        self._term_height = 24

        # Output control and sink.
        self._transcript = TranscriptControl(
            on_scroll=self._invalidate, on_copy=self._copy, on_paste=self._paste
        )
        transcript = engine.transcript
        transcript.sink = self._on_engine_output
        transcript.view_width = self._view_width
        transcript.continuous_tables = True
        # Hook schema refreshes so completion sees new objects immediately.
        # Chain any callback the embedder already installed.
        self._previous_schema_callback = engine._on_schema_changed  # type: ignore[attr-defined]
        engine._on_schema_changed = self._on_schema_changed  # type: ignore[attr-defined]
        # Inline prompts from the engine (ACCEPT, CONNECT, & substitution) go
        # through the prompt bridge instead of blocking the UI thread.
        engine.prompter = self._prompter

        # Editor buffer.
        self.editor_buffer = _TuiBuffer(
            name="editor",
            multiline=True,
            completer=self._gated_completer,
            complete_while_typing=True,
            enable_history_search=False,
            history=self.history,
            accept_handler=self._accept_editor,
            on_completions_changed=self._on_completions_changed,
        )
        self.editor_buffer.on_text_changed += lambda _buffer: self._return_to_prompt()
        self.editor_control = _EditorControl(
            buffer=self.editor_buffer,
            lexer=PygmentsLexer(SqlLexer),
            on_copy=self._copy,
            on_paste=self._paste,
        )
        self.editor_window = Window(
            content=self.editor_control,
            height=Dimension(min=1, max=_EDITOR_MAX_LINES),
            dont_extend_height=True,
            wrap_lines=True,
            get_line_prefix=self._editor_prefix,
            style="class:editor-pane",
        )

        # One-line prompt for ACCEPT / CONNECT / substitution.
        self.prompt_buffer = Buffer(name="prompt", multiline=False)
        self.prompt_control = BufferControl(
            buffer=self.prompt_buffer,
            input_processors=[
                ConditionalProcessor(
                    PasswordProcessor(),
                    Condition(lambda: self._prompt_hide),
                )
            ],
        )
        self.prompt_window = ConditionalContainer(
            content=Window(
                content=self.prompt_control,
                height=Dimension(min=1, max=1, preferred=1),
                wrap_lines=False,
                get_line_prefix=self._prompt_prefix,
                style="class:prompt-row",
            ),
            filter=Condition(lambda: self._prompt_active),
        )

        self.transcript_window = Window(
            content=self._transcript,
            height=self._transcript_height,
            wrap_lines=False,
            style="class:transcript",
            always_hide_cursor=True,
        )
        # Rows left over when the output is shorter than the screen.
        self.filler_window = ConditionalContainer(
            content=Window(
                content=_FillerControl(self._paste),
                height=Dimension(min=0, preferred=0, weight=1),
                style="class:transcript",
            ),
            filter=Condition(lambda: not self._transcript.scrolled_away),
        )
        # The prompt shows only when it can be typed into: not while a statement
        # runs, not while an ACCEPT/CONNECT prompt is open, and not while the user
        # is reading scrolled-back output.
        self.editor_container = ConditionalContainer(
            content=self.editor_window,
            filter=Condition(
                lambda: not self._busy
                and not self._prompt_active
                and not self._transcript.scrolled_away
            ),
        )

        body = HSplit(
            [
                self.transcript_window,
                self.prompt_window,
                self.editor_container,
                self.filler_window,
            ]
        )
        root = FloatContainer(
            content=body,
            floats=[
                Float(
                    xcursor=True,
                    ycursor=True,
                    content=CompletionsMenu(max_height=12, scroll_offset=1),
                )
            ],
        )
        self._key_bindings = self._build_key_bindings()
        self.layout = Layout(root, focused_element=self.editor_control)
        self.app: Application[int] = Application(
            layout=self.layout,
            style=Style.from_dict(style_rules(self.background)),
            # Pygments' built-in colours assume a light background.
            include_default_pygments_style=False,
            key_bindings=self._key_bindings,
            full_screen=True,
            mouse_support=True,
            editing_mode=EditingMode.EMACS,
            enable_page_navigation_bindings=False,
            input=self._input,
            output=self._output,
        )

    # -- layout ------------------------------------------------------------
    def _transcript_height(self) -> Dimension:
        """The output takes the rows it needs, so the prompt follows the last line."""
        if self._transcript.scrolled_away:
            return Dimension(weight=1)
        rows = self._transcript.visual_line_count
        return Dimension(min=0, max=rows, preferred=rows)

    def _return_to_prompt(self) -> None:
        """Leave scrolled-back output and show the prompt again."""
        if self._transcript.scrolled_away:
            self._transcript.follow_bottom()
            self._invalidate()

    # -- engine wiring -----------------------------------------------------
    def _view_width(self) -> int:
        width = self._transcript.last_width
        if width and width > 0 and self._transcript_window_rendered:
            return int(width)
        try:
            size = self.app.output.get_size()
            return max(20, int(size.columns))
        except Exception:
            return max(20, int(width or 80))

    @property
    def _transcript_window_rendered(self) -> bool:
        return self._transcript._cache_width is not None

    def _on_engine_output(self, text: str, style: str | None) -> None:
        self._transcript.append(text, style)
        self._invalidate()

    def _on_schema_changed(self) -> None:
        # Called on the engine worker thread after CONNECT/DISCONNECT/DDL.
        previous = self._previous_schema_callback
        if previous is not None:
            try:
                previous()
            except Exception:
                pass
        self._invalidate()

    def _invalidate(self) -> None:
        try:
            self.app.invalidate()
        except Exception:
            pass

    # -- startup banner ----------------------------------------------------
    def _append_banner(self) -> None:
        text_lines: list[tuple[str, str | None]] = []
        text_lines.append(
            (
                f"oracli {__version__} | SQL*Plus-style Oracle terminal",
                "bold cyan",
            )
        )
        db = self.engine.db
        if db is not None:
            version = ""
            user = ""
            dsn = ""
            try:
                version = db.version
            except Exception:
                version = ""
            try:
                user = db.username or ""
            except Exception:
                user = ""
            try:
                dsn = db.dsn or ""
            except Exception:
                dsn = ""
            line = "Connected to Oracle Database"
            if version:
                line += f" {version}"
            if user:
                line += f" as {user}"
            if dsn and dsn != user:
                line += f"@{dsn}"
            text_lines.append((line, "green"))
        else:
            text_lines.append(
                (
                    "Not connected. Use CONNECT user/password@dsn to open a session.",
                    "yellow",
                )
            )
        text_lines.append(
            (
                "Type HELP for commands, $HELP KEYS for editor keys. Ctrl+D on an empty prompt quits.",
                "dim",
            )
        )
        for line, style in text_lines:
            self._transcript.append(line, style)
        if self._startup_error:
            for line in self._startup_error.splitlines():
                self._transcript.append(line, STYLE_ERROR)
        self._transcript.append("", None)

    def post(self, text: str, style: str | None = None) -> None:
        """Append output to the transcript from outside the engine worker."""
        self._transcript.append(text, style)
        self._invalidate()

    # -- prefixes ----------------------------------------------------------
    def _editor_prefix(self, lineno: int, wrap_count: int) -> list[tuple[str, str]]:
        if wrap_count:
            return [("class:prompt-cont", " " * _PROMPT_WIDTH)]
        if lineno == 0:
            return [("class:prompt", "SQL> ")]
        return [("class:prompt-cont", f"{lineno + 1:>{_PROMPT_WIDTH - 2}}  ")]

    def _prompt_prefix(self, lineno: int, wrap_count: int) -> list[tuple[str, str]]:
        return [("class:prompt-label", self._prompt_label)]

    # -- prompt bridge -----------------------------------------------------
    def _prompter(self, prompt: str, *, hide: bool = False) -> str | None:
        """Called by the engine worker thread; blocks until the UI answers."""
        loop = self._loop
        if self._closing or loop is None or loop.is_closed():
            return None
        future: Future[str | None] = Future()
        with self._prompt_lock:
            self._pending_prompt_future = future
        try:
            loop.call_soon_threadsafe(self._begin_prompt, prompt, hide, future)
        except RuntimeError:
            with self._prompt_lock:
                self._pending_prompt_future = None
            return None
        try:
            return future.result()
        except Exception:
            return None

    def _begin_prompt(
        self, prompt: str, hide: bool, future: Future[str | None]
    ) -> None:
        if self._closing or future.cancelled():
            self._resolve_future_none(future)
            return
        if not self.app.is_running:
            self._resolve_future_none(future)
            return
        self._prompt_future = future
        self._prompt_label = prompt
        self._prompt_hide = hide
        self._prompt_active = True
        self._transcript.follow_bottom()
        self.prompt_buffer.reset()
        self.layout.focus(self.prompt_control)
        self._invalidate()

    @staticmethod
    def _resolve_future_none(future: Future[str | None]) -> None:
        try:
            if not future.done():
                future.set_result(None)
        except Exception:
            pass

    def _finish_prompt(self, *, accept: bool) -> None:
        future = self._prompt_future
        if future is None:
            return
        text = self.prompt_buffer.text if accept else None
        self._prompt_future = None
        with self._prompt_lock:
            self._pending_prompt_future = None
        self._prompt_active = False
        self._prompt_hide = False
        self._prompt_label = ""
        self.prompt_buffer.reset()
        self._focus_editor()
        self._invalidate()
        try:
            if not future.done():
                future.set_result(text)
        except Exception:
            pass

    def _focus_editor(self) -> None:
        try:
            self.layout.focus(self.editor_control)
        except Exception:
            pass

    # -- editor accept / worker -------------------------------------------
    def _accept_editor(self, buffer: Buffer) -> bool:
        text = buffer.text
        if not text or not text.strip():
            return True
        if self._busy:
            return True
        if _is_clear_command(text):
            # Not a statement: it never reaches the engine or the history.
            buffer.reset()
            self._clear_screen()
            return True
        self._learn_from_submission(text)
        self._start_work(text)
        return False

    def _clear_screen(self) -> None:
        self._transcript.clear()
        self._append_banner()
        self._invalidate()

    def _start_work(self, text: str) -> None:
        self._busy = True
        self._cancelling = False
        # A new command always resumes transcript follow and echoes SQL*Plus style.
        self._transcript.follow_bottom()
        self._echo_submission(text)
        self._invalidate()

        thread = threading.Thread(
            target=self._run_engine, args=(text,), name="oracli-engine", daemon=True
        )
        self._worker_thread = thread
        thread.start()

    def _echo_submission(self, text: str) -> None:
        lines = text.split("\n")
        echoed: list[str] = []
        for index, line in enumerate(lines):
            if index == 0:
                echoed.append(f"SQL> {line}")
            else:
                echoed.append(f"{index + 1:>3}  {line}")
        self._transcript.append("\n".join(echoed), None)

    def _run_engine(self, text: str) -> None:
        error: BaseException | None = None
        try:
            if self._engine_runner is not None:
                self._engine_runner(text)
            else:
                self.engine.run_interactive(text, record_history=False)
        except BaseException as exc:  # keep the UI alive; report on the UI thread
            error = exc
        loop = self._loop
        if loop is not None:
            try:
                loop.call_soon_threadsafe(self._run_finished, error)
            except RuntimeError:
                pass

    def _run_finished(self, error: BaseException | None) -> None:
        self._busy = False
        self._cancelling = False
        self._worker_thread = None
        if error is not None:
            self._transcript.append(
                f"oracli internal error: {type(error).__name__}: {error}", STYLE_ERROR
            )
        exit_request = self.engine.exit_request
        if exit_request is not None:
            self._exit_reason = exit_request.reason
            self._exit_app(exit_request.code)
            return
        if self._prompt_active:
            # Should not normally happen: a worker only finishes after its prompt.
            return
        self._focus_editor()
        self._invalidate()

    def _exit_app(self, code: int = 0, reason: str = "EXIT") -> None:
        self._exit_reason = reason
        try:
            if self.app.is_running:
                self.app.exit(result=int(code))
        except Exception:
            pass

    # -- completion --------------------------------------------------------
    def _load_table_columns(self, name: str) -> None:
        # Queues a background lookup if needed; never blocks typing.
        self.engine.ensure_table_columns(name)

    def _column_visible(self, word: str) -> bool:
        return self.engine.column_is_visible(word)

    def notify_lookup_ready(self) -> None:
        # Called on the lookup worker thread; hand the result to the UI loop.
        loop = self._loop
        if loop is None:
            return
        try:
            loop.call_soon_threadsafe(self._apply_lookup_results)
        except RuntimeError:
            pass

    def _apply_lookup_results(self) -> None:
        if self.engine.apply_lookup_results():
            self._invalidate()

    def _on_completions_changed(self, buffer: Buffer) -> None:
        state = buffer.complete_state
        if state is not None and state.completions and state.complete_index is None:
            # Highlight the first row in the dropdown without previewing its
            # text in the buffer. Enter accepts it; typing continues normally.
            state.go_to_index(0)

    def _accept_highlighted_completion(self, buffer: Buffer) -> bool:
        state = buffer.complete_state
        if state is None or state.complete_index is None or not state.completions:
            return False
        self._learn_completion("accepted", state.completions[state.complete_index].text)
        self._preview = None
        text, position = state.new_text_and_position()
        buffer.complete_state = None
        buffer.document = Document(text, position)
        return True

    def _cycle_completion(self, buffer: Buffer, delta: int) -> None:
        state = buffer.complete_state
        if state is None:
            buffer.start_completion(select_first=False)
            return
        completions = state.completions
        if not completions:
            return
        if len(completions) == 1:
            self._accept_highlighted_completion(buffer)
            return
        index = state.complete_index
        if index is None:
            new_index = 0 if delta > 0 else len(completions) - 1
        else:
            new_index = (index + delta) % len(completions)
        buffer.go_to_completion(new_index)

    # -- clipboard -----------------------------------------------------------
    def _copy(self, text: str) -> None:
        if text:
            self.clipboard.set(text)

    def _paste(self) -> None:
        """Insert the clipboard at the cursor. Nothing is run or auto-corrected."""
        if self._busy and not self._prompt_active:
            return
        text = self.clipboard.get().replace("\r\n", "\n").replace("\r", "\n")
        text = text.replace("\t", "    ")
        text = "".join(ch for ch in text if ch == "\n" or ch.isprintable())
        if not text:
            return
        if self._prompt_active:
            self.prompt_buffer.insert_text(text.split("\n")[0])
        else:
            self._return_to_prompt()
            buffer = self.editor_buffer
            buffer.cancel_completion()
            self._forget_draft()
            buffer.insert_text(text.rstrip("\n"), fire_event=False)
        self._invalidate()

    # -- learning from the user ---------------------------------------------
    def _learn_completion(self, kind: str, word: str, statement: str | None = None) -> None:
        offered = self._sql_completer.choice(word) if self._sql_completer else None
        if offered is None:
            return
        rows, index, clause = offered
        self.feedback.record(
            kind, rows, index, word=word, clause=clause,
            statement=statement if statement is not None else self.editor_buffer.text,
        )

    def _remember_preview(self) -> None:
        state = self.editor_buffer.complete_state
        if state is not None and state.complete_index is not None and state.completions:
            self._preview = state.completions[state.complete_index].text

    def _take_preview(self, before: str) -> bool:
        """Count a previewed completion the user kept by typing on."""
        preview, self._preview = self._preview, None
        if preview and before.endswith(preview):
            self._learn_completion("accepted", preview)
            return True
        return False

    def _dismiss_completions(self) -> None:
        top = self._sql_completer.top_choice() if self._sql_completer else None
        self._preview = None
        if top is None:
            return
        rows, word, clause = top
        self.feedback.record(
            "dismissed", rows, 0, word=word, clause=clause,
            statement=self.editor_buffer.text,
        )

    def _can_undo_correction(self) -> bool:
        if self._undo is None or self._prompt_active:
            return False
        document = self.editor_buffer.document
        return (document.text, document.cursor_position) == self._undo[:2]

    def _undo_correction(self) -> None:
        if self._undo is None:
            return
        _, _, typed, replacement = self._undo
        self._undo = None
        buffer = self.editor_buffer
        buffer.delete_before_cursor(len(replacement) + 1)
        buffer.insert_text(typed, fire_event=False)
        for index, (word, fixed, rows, _chosen) in enumerate(self._applied):
            if (word, fixed) == (typed, replacement):
                del self._applied[index]
                # Row 0 is "the typed word was already right".
                self.feedback.record(
                    "undone", rows, 0, word=replacement, typed=typed, statement=buffer.text
                )
                break

    def _learn_from_submission(self, text: str) -> None:
        self._take_preview(text.rstrip(" ;"))
        words = {word.upper() for word in text.replace(";", " ").split()}
        for typed, replacement, rows, chosen in self._applied:
            if replacement.upper() in words:
                self.feedback.record(
                    "kept", rows, chosen, word=replacement, typed=typed, statement=text
                )
        self._forget_draft()

    def _forget_draft(self) -> None:
        self._applied = []
        self._undo = None
        self._preview = None

    # -- key bindings ------------------------------------------------------
    def _build_key_bindings(self) -> KeyBindings:
        kb = KeyBindings()
        editor_active = Condition(lambda: not self._prompt_active)

        def add(*keys: Any, **kwargs: Any) -> Callable[[Callable[[Any], Any]], Callable[[Any], Any]]:
            """Like ``kb.add``, but the key first brings back the prompt if the
            user was reading scrolled-back output."""

            def decorate(handler: Callable[[Any], Any]) -> Callable[[Any], Any]:
                def run(event: Any) -> Any:
                    self._return_to_prompt()
                    return handler(event)

                kb.add(*keys, **kwargs)(run)
                return handler

            return decorate

        def _submit(event: Any) -> None:
            if self._prompt_active:
                self._finish_prompt(accept=True)
                return
            if self._busy:
                return
            buffer = self.editor_buffer
            state = buffer.complete_state
            if state is not None and state.complete_index is not None and state.completions:
                new_text, _ = state.new_text_and_position()
                if new_text.casefold() == state.original_document.text.casefold():
                    # Accepting would not change what was typed (for example
                    # "exit" with EXIT highlighted). Run the statement instead.
                    # Compare with the original document, not the buffer text:
                    # after arrowing through the dropdown the buffer already
                    # shows the highlighted preview and Enter must only accept.
                    buffer.complete_state = None
                elif self._accept_highlighted_completion(buffer):
                    return
            buffer.validate_and_handle()

        # Enter accepts a highlighted completion or runs the statement. It also
        # accepts the inline prompt when the engine is asking for input.
        add("enter")(_submit)
        add("f5")(_submit)

        def _ctrl_j(event: Any) -> None:
            if self._prompt_active:
                self._finish_prompt(accept=True)
                return
            if self._busy:
                return
            self.editor_buffer.cancel_completion()
            self.editor_buffer.validate_and_handle()

        add("c-j")(_ctrl_j)

        @add(SHIFT_ENTER_KEY, filter=editor_active)
        def _newline(event: Any) -> None:
            self.editor_buffer.newline(copy_margin=False)

        @add("up", filter=editor_active)
        def _up(event: Any) -> None:
            if self._busy:
                return
            self.editor_buffer.auto_up(count=event.arg or 1)
            self._remember_preview()

        @add("down", filter=editor_active)
        def _down(event: Any) -> None:
            if self._busy:
                return
            self.editor_buffer.auto_down(count=event.arg or 1)
            self._remember_preview()

        @add("c-space", filter=editor_active)
        def _open_completions(event: Any) -> None:
            if self._busy:
                return
            self.editor_buffer.start_completion(select_first=False)

        @add("tab", filter=editor_active)
        def _tab(event: Any) -> None:
            if self._busy:
                return
            self._cycle_completion(self.editor_buffer, 1)
            self._remember_preview()

        @add("s-tab", filter=editor_active)
        def _shift_tab(event: Any) -> None:
            if self._busy:
                return
            self._cycle_completion(self.editor_buffer, -1)
            self._remember_preview()

        @kb.add("escape")
        def _escape(event: Any) -> None:
            if self._prompt_active:
                self._finish_prompt(accept=False)
                return
            buffer = self.editor_buffer
            if buffer.complete_state is not None:
                self._dismiss_completions()
                buffer.cancel_completion()
            elif buffer.selection_state is not None:
                buffer.exit_selection()

        @add("f3", filter=editor_active)
        def _recall_last(event: Any) -> None:
            if self._busy:
                return
            text = self.engine.last_executed_statement
            if not text:
                recent = self.history.recent(limit=1)
                text = recent[0] if recent else None
            if text:
                # The remembered statement has no terminator; Enter needs one.
                if not text.rstrip().endswith((";", "/")):
                    text = text.rstrip() + ";"
                buffer = self.editor_buffer
                buffer.complete_state = None
                buffer.document = Document(text, len(text))
                self._invalidate()

        @add("backspace", filter=Condition(self._can_undo_correction))
        def _undo_fix(event: Any) -> None:
            self._undo_correction()

        @add(" ")
        def _space(event: Any) -> None:
            if self._prompt_active:
                self.prompt_buffer.insert_text(" ")
                return
            self._insert_space(self.editor_buffer)

        @kb.add("c-l")
        def _clear_transcript(event: Any) -> None:
            self._transcript.clear()
            self._invalidate()

        @add("c-c")
        def _ctrl_c(event: Any) -> None:
            if self._prompt_active:
                self._finish_prompt(accept=False)
                return
            if self._busy:
                self._cancel_running()
                return
            self.editor_buffer.cancel_completion()
            self.editor_buffer.reset()
            self._forget_draft()
            self._invalidate()

        @kb.add("c-d")
        def _ctrl_d(event: Any) -> None:
            if self._prompt_active:
                self._finish_prompt(accept=False)
                return
            if self._busy:
                return
            buffer = self.editor_buffer
            if not buffer.text:
                self._exit_app(0, reason="Ctrl+D")
                return
            if buffer.selection_state is not None:
                buffer.cut_selection()
            elif buffer.document.current_char:
                buffer.delete()

        # Transcript navigation works regardless of which row has focus.
        @kb.add("pageup")
        def _page_up(event: Any) -> None:
            self._transcript.page_up()
            self._invalidate()

        @kb.add("pagedown")
        def _page_down(event: Any) -> None:
            self._transcript.page_down()
            self._invalidate()

        @kb.add("c-home")
        def _scroll_home(event: Any) -> None:
            self._transcript.scroll_home()
            self._invalidate()

        @kb.add("c-end")
        def _scroll_end(event: Any) -> None:
            self._transcript.scroll_end()
            self._invalidate()

        return kb

    # -- typing helpers ----------------------------------------------------
    def _insert_space(self, buffer: Buffer) -> None:
        """Insert a space, applying autocorrect/autocapitalize to the word."""
        if buffer.selection_state is not None:
            buffer.cut_selection()
        before = buffer.document.text_before_cursor
        self._undo = None
        previewed = self._take_preview(before)
        correction = None
        if before:
            self.corrector.autocorrect = bool(self.engine.settings.autocorrect)
            try:
                correction = self.corrector.correct(before)
            except Exception:
                correction = None
        if correction is not None and correction.changed:
            buffer.complete_state = None
            buffer.delete_before_cursor(len(correction.original))
            buffer.insert_text(correction.replacement + " ")
            decision = self.corrector.last_decision
            if correction.kind != "capitalize" and decision is not None:
                self._applied.append(
                    (correction.original, correction.replacement, *decision)
                )
                self._undo = (
                    buffer.text, buffer.cursor_position,
                    correction.original, correction.replacement,
                )
        else:
            if not previewed and before and not before[-1].isspace():
                self._learn_completion("typed", before.split()[-1])
            buffer.insert_text(" ")

    def _cancel_running(self) -> None:
        if not self._busy or self._cancelling:
            return
        self._cancelling = True
        self._invalidate()
        db = self.engine.db
        if db is None:
            return
        try:
            raw = db.raw
            raw.cancel()
        except Exception:
            pass

    # -- lifecycle ---------------------------------------------------------
    def _pre_run(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._closing = False
        if self._show_banner:
            self._append_banner()
            self._show_banner = False
        try:
            size = self.app.output.get_size()
            self._term_width = int(size.columns)
            self._term_height = int(size.rows)
        except Exception:
            pass
        self.app.invalidate()

    def _cleanup(self) -> None:
        self._closing = True
        # Unblock a worker that might still be waiting for input.
        with self._prompt_lock:
            pending = self._pending_prompt_future
            current = self._prompt_future
            self._pending_prompt_future = None
            self._prompt_future = None
        for future in (pending, current):
            if future is not None:
                self._resolve_future_none(future)
        thread = self._worker_thread
        if thread is not None and thread.is_alive():
            try:
                db = self.engine.db
                if db is not None:
                    db.raw.cancel()
            except Exception:
                pass
            thread.join(timeout=1.0)
        self._worker_thread = None
        self._busy = False
        self._prompt_active = False
        self._loop = None
        if self._close_engine_on_exit:
            try:
                self.engine.close()
            except Exception:
                pass

    def run(self) -> int:
        """Blocking entry point; returns the process exit code."""
        try:
            try:
                result = self.app.run(pre_run=self._pre_run)
            except KeyboardInterrupt:
                return 130
            except EOFError:
                return 0
            return int(result or 0)
        finally:
            self._cleanup()

    async def run_async(self) -> int:
        """Async entry point used by tests and embedders."""
        try:
            try:
                result = await self.app.run_async(pre_run=self._pre_run)
            except EOFError:
                return 0
            return int(result or 0)
        finally:
            self._cleanup()
