"""Terminal / spool output plumbing.

The engine emits plain strings plus an optional Rich style name. Console
output is styled and soft-wrapped by Rich; spool files and headless runs get
plain text. Guidance is never sent to a spool file.
"""

from __future__ import annotations

from typing import Callable, IO, Iterable, Sequence

Line = tuple[str, "str | None"]


class Transcript:
    """Write output to a Rich console, a plain stream, a TUI sink, and/or spool.

    ``sink`` is used by the full-screen TUI: it receives each rendered block
    with its style name. ``view_width`` reports the current viewport width so
    the engine can size tables to the visible console.
    """

    def __init__(
        self,
        *,
        console=None,
        plain: IO[str] | None = None,
        sink: Callable[[str, "str | None"], None] | None = None,
        view_width: Callable[[], int] | None = None,
    ) -> None:
        self.console = console
        self.plain = plain
        self.sink = sink
        self.view_width = view_width
        self.spool: IO[str] | None = None
        self.spool_name: str | None = None
        # SET LINESIZE: 0 means unlimited. When positive, output lines are
        # hard-wrapped at this many characters, like SQL*Plus does.
        self.width = 0
        # SET TERMOUT: when False, terminal output is suppressed but spool
        # output still happens.
        self.show_terminal = True
        # SET TRIMOUT: strip trailing whitespace on terminal lines.
        self.trim_output = False
        # The full-screen TUI scrolls its transcript itself, so tables never
        # paginate with repeated page headings. Headless output keeps the
        # SQL*Plus PAGESIZE page breaks.
        self.continuous_tables = False

    def viewport_width(self) -> int | None:
        if self.view_width is not None:
            try:
                width = int(self.view_width())
            except Exception:
                return None
            return width if width > 0 else None
        return None

    # -- spool management -------------------------------------------------
    def open_spool(self, file: IO[str], name: str) -> None:
        self.close_spool()
        self.spool = file
        self.spool_name = name

    def close_spool(self) -> None:
        if self.spool is not None:
            try:
                self.spool.close()
            finally:
                self.spool = None
                self.spool_name = None

    # -- output -----------------------------------------------------------
    def emit(
        self,
        text: str = "",
        style: str | None = None,
        *,
        spool: bool = True,
        wrap: bool = True,
    ) -> None:
        block = str(text)
        if wrap and self.width > 0:
            block = _wrap_block(block, self.width)

        if self.show_terminal:
            terminal_block = block
            if self.trim_output:
                terminal_block = "\n".join(line.rstrip() for line in block.split("\n"))
            if self.sink is not None:
                self.sink(terminal_block, style)
            elif self.console is not None:
                self.console.print(terminal_block, style=style, markup=False, highlight=False)
            elif self.plain is not None:
                self.plain.write(terminal_block + "\n")
                self._flush(self.plain)

        if spool and self.spool is not None and not self.spool.closed:
            self.spool.write(block + "\n")
            self._flush(self.spool)

    def emit_lines(
        self,
        lines: Sequence[Line] | Iterable[Line],
        *,
        spool: bool = True,
        wrap: bool = True,
    ) -> None:
        """Emit styled lines, grouping consecutive lines that share a style."""
        group: list[str] = []
        current_style: str | None = None
        have_style = False

        def flush() -> None:
            nonlocal group, have_style
            if group:
                self.emit("\n".join(group), current_style, spool=spool, wrap=wrap)
                group = []
                have_style = False

        for text, style in lines:
            if have_style and style != current_style:
                flush()
            current_style = style
            have_style = True
            group.append(text)
        flush()

    @staticmethod
    def _flush(stream: IO[str]) -> None:
        try:
            stream.flush()
        except (AttributeError, OSError, ValueError):
            pass


def _wrap_block(block: str, width: int) -> str:
    """Hard-wrap every line of ``block`` at ``width`` characters."""
    width = max(1, int(width))
    out: list[str] = []
    for line in block.split("\n"):
        if len(line) <= width:
            out.append(line)
            continue
        for start in range(0, len(line), width):
            out.append(line[start : start + width])
    return "\n".join(out)
