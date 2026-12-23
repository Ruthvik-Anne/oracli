"""Learning from what the user does (preference feedback, RLHF-inspired).

Every completion or correction is a choice between alternatives, so each user
action is a preference signal for the ranker:

==============  ===========================================================
accepted        the chosen suggestion beats the others shown
typed           the word the user typed out beats the others
dismissed       Esc: the top suggestion was not wanted
kept            a typo correction survived until the statement was run
undone          Backspace after a correction: the typed word was right
==============  ===========================================================

Updates are small softmax steps, pulled back toward the shipped weights (as the
reference policy is in RLHF). Each event is also logged locally, so the weights
can be re-fit from the whole history with :func:`replay`. This is online
preference learning on a few dozen weights, not RLHF on a language model.
"""

from __future__ import annotations

from typing import Any, Callable, Iterable

from oracli.history import redact_statement
from oracli.ranker import Ranker

__all__ = ["Feedback", "replay", "KEEP"]

KEEP = "keep"
_LOGGED_ROWS = 20
# How hard each signal pushes the weights.
_STEP = {"accepted": 0.3, "typed": 0.1, "dismissed": 0.1, "kept": 0.1, "undone": 0.5}


def _apply(ranker: Ranker, kind: str, rows: list[dict[str, float]], chosen: int) -> None:
    head = ranker.head("correct" if kind in ("kept", "undone") else "complete")
    if kind == "dismissed":
        head.reject(rows, chosen, lr=_STEP[kind])
    else:
        head.learn(rows, chosen, lr=_STEP[kind])


def _trim(rows: list[dict[str, float]], chosen: int) -> tuple[list[dict[str, float]], int]:
    """Keep the chosen row and the first few others, to bound the log size."""
    if len(rows) <= _LOGGED_ROWS:
        return rows, chosen
    if chosen < _LOGGED_ROWS:
        return rows[:_LOGGED_ROWS], chosen
    return rows[: _LOGGED_ROWS - 1] + [rows[chosen]], _LOGGED_ROWS - 1


class Feedback:
    """Turns user actions into ranker updates, word counts and log events."""

    def __init__(
        self,
        engine: Any,
        save: Callable[[], None] | None = None,
    ) -> None:
        self.engine = engine
        self._save = save or engine.save_learning

    def record(
        self,
        kind: str,
        rows: list[dict[str, float]],
        chosen: int,
        *,
        word: str,
        clause: str = "",
        typed: str = "",
        statement: str = "",
    ) -> None:
        model = self.engine.model
        if not rows or not 0 <= chosen < len(rows):
            return
        _apply(model.ranker, kind, rows, chosen)
        if kind in ("accepted", "typed"):
            model.observe_accept(clause, word)
        elif kind == "undone":
            # The typed word is a real word to this user: never "correct" it again.
            model.observe_accept(KEEP, typed)
        store = self.engine.model_store
        if store is not None:
            logged, index = _trim(rows, chosen)
            store.log_event(
                kind,
                {
                    "word": word,
                    "typed": typed,
                    "clause": clause,
                    "statement": redact_statement(statement)[:2000],
                    "rows": logged,
                    "chosen": index,
                },
            )
        self._save()


def replay(ranker: Ranker, events: Iterable[tuple[str, dict[str, Any]]]) -> int:
    """Re-fit ``ranker`` from logged events; returns how many were applied."""
    applied = 0
    for kind, payload in events:
        rows = payload.get("rows") or []
        chosen = payload.get("chosen", -1)
        if kind in _STEP and 0 <= chosen < len(rows):
            _apply(ranker, kind, rows, chosen)
            applied += 1
    return applied
