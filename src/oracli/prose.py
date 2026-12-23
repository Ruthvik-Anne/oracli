"""Word wrapping for explanatory text (help and error guidance).

Result tables are hard-wrapped elsewhere so their columns stay aligned; sentences
should instead break between words and continue under where they started.
"""

from __future__ import annotations

import re

from prompt_toolkit.utils import get_cwidth

__all__ = ["label_width", "wrap_prose"]

# "  Why:   ", "    1. " or a command column followed by two or more spaces.
_LEAD = re.compile(
    r"^(?:\s*(?:Likely|Try|Why|Fix|Docs|Source|Category):\s+"
    r"|\s+\d+\.\s+"
    r"|\s+\S(?:\S| (?! ))*\s{2,}(?=\S)"
    r"|\s*)"
)


def label_width(line: str) -> int:
    """Length of the leading label or command column (0 when the line has none)."""
    lead = _LEAD.match(line).group(0)
    return len(lead) if lead.strip() else 0


def wrap_prose(line: str, width: int) -> list[str]:
    """Break ``line`` between words; continuation lines indent past its label."""
    width = max(1, int(width))
    line = line.replace("\t", "    ").rstrip()
    if get_cwidth(line) <= width:
        return [line]
    lead = _LEAD.match(line).group(0)
    hang = " " * (len(lead) if len(lead) <= width // 2 else 2)
    lines: list[str] = []
    current = lead
    for word in line[len(lead):].split():
        joined = current + word if not current.strip() or current == lead else f"{current} {word}"
        if get_cwidth(joined) <= width:
            current = joined
            continue
        if current.strip() and current != hang:
            lines.append(current.rstrip())
        current = hang + word
        while get_cwidth(current) > width:  # a single word wider than the line
            cut = max(1, width - len(hang))
            lines.append(hang + current[len(hang):][:cut])
            current = hang + current[len(hang) + cut:]
    if current.strip():
        lines.append(current.rstrip())
    return lines
