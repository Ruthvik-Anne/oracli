"""Train and evaluate the learned ranker.

    python -m oracli.train_ranker                 train, then evaluate on held-out statements
    python -m oracli.train_ranker --write         ...and write ``oracli/data/ranker_prior.json``
    python -m oracli.train_ranker --eval-only     evaluate the shipped prior without training

Training is self-supervised from ``seed_corpus``:

* *Completion*: at every word of a statement, pretend the user typed 0-4 letters and
  ask the head to rank the true word above everything else that starts the same way.
* *Correction*: take every vocabulary word, make realistic keyboard typos of it, and
  ask the head to pick the true word (or "already correct" for names) in that context.

Statistics for each example come from a model that never counted that statement
(k-fold), so the ranker learns how far to trust the n-grams on unseen SQL. The
correction threshold is tuned on one held-out fold, and the shipped prior is then
measured on ``EVAL_STATEMENTS``, which training never touches.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any, Callable

from oracli.completion import _column_types, extract_table_refs
from oracli.corrector import AutoCorrector
from oracli.model import MiniSqlModel, token_kind
from oracli.ranker import PRIOR_PATH, Head, Ranker
from oracli.schema import ColumnInfo, SchemaSnapshot, TableInfo
from oracli.scoring import ContextFeatures
from oracli.seed_corpus import (
    COLUMN_TYPES,
    EVAL_SCHEMA,
    EVAL_STATEMENTS,
    TRAIN_SCHEMA,
    TRAIN_STATEMENTS,
)
from oracli.sql_lex import WORD_RE, current_statement_text, strip_non_code
from oracli.sql_vocab import FUNCTIONS, KEYWORDS, PSEUDO_COLUMNS, TYPES
from oracli.sqlpos import clause_key, query_position
from oracli.typos import typo_variants

__all__ = ["train", "evaluate", "schema_from", "main"]

Example = tuple[list[dict[str, float]], int]

_VOCAB: dict[str, str] = {}
for _word in (*KEYWORDS, *TYPES, *FUNCTIONS, *PSEUDO_COLUMNS):
    _VOCAB[_word.upper()] = token_kind(_word)
_NAME_SUFFIXES = ("s", "es", "_id", "_no", "_name", "_date", "_code", "_type", "_count")
_PRECISION_TARGET = 0.99


def schema_from(tables: dict[str, tuple[str, ...]], owner: str = "SEED") -> SchemaSnapshot:
    snapshot = SchemaSnapshot(owner=owner, loaded=True)
    for name, columns in tables.items():
        snapshot.add_table(
            TableInfo(
                name=name,
                kind="table",
                owner=owner,
                columns=tuple(
                    ColumnInfo(name=column, data_type=COLUMN_TYPES.get(column, ""))
                    for column in columns
                ),
            )
        )
        snapshot.column_loaded.add(name)
    return snapshot


# -- example generation ------------------------------------------------------


def _scope(schema: SchemaSnapshot, statement: str) -> set[str]:
    names: set[str] = set()
    for ref in extract_table_refs(statement):
        table = schema.resolve(ref.name)
        if table is not None:
            names.update(column.name.upper() for column in table.columns)
    return names


def completion_examples(
    model: MiniSqlModel, statement: str, schema: SchemaSnapshot, rng: random.Random
) -> list[Example]:
    code = strip_non_code(statement)
    scope = _scope(schema, statement)
    names: dict[str, str] = {}
    for table in schema.tables.values():
        names[table.name.upper()] = "table"
    for table in schema.tables.values():
        for column in table.columns:
            names.setdefault(column.name.upper(), "column")
    examples: list[Example] = []
    for match in WORD_RE.finditer(code):
        word = match.group(0)
        upper = word.upper()
        before = current_statement_text(code[: match.start()])
        position = query_position(before)
        clause = clause_key(position)
        kind = _VOCAB.get(upper) or token_kind(word, schema, clause)
        kind = "alias" if kind == "other" else kind
        context = ContextFeatures(
            model, before, scope=scope, position=position,
            column_types=_column_types(schema, extract_table_refs(statement), None),
        )
        lengths = sorted({k for k in (0, 1, 2, 3, len(word)) if k <= len(word)})
        for length in rng.sample(lengths, min(2, len(lengths))):
            prefix = upper[:length]
            pool = {w: k for w, k in _VOCAB.items() if w.startswith(prefix)}
            pool.update({w: k for w, k in names.items() if w.startswith(prefix)})
            pool[upper] = kind
            keys = [key for key in pool if key != upper]
            cap = 40 if length == 0 else 59
            if len(keys) > cap:
                keys = rng.sample(keys, cap)
            keys.append(upper)
            rows = []
            for key in keys:
                row = context.candidate(key, pool[key])
                row.update(context.match(prefix, key))
                _add_habit(row, key == upper, rng)
                rows.append(row)
            examples.append((rows, len(rows) - 1))
    return examples


def _add_habit(row: dict[str, float], chosen: bool, rng: random.Random) -> None:
    """Simulate a user's habits: what they picked before tends to be picked again."""
    if rng.random() < (0.35 if chosen else 0.03):
        row["accepted_here"] = rng.choice((0.33, 0.67, 1.0))
    if rng.random() < (0.35 if chosen else 0.03):
        row["recent"] = rng.uniform(0.3, 1.0)


def _correction_example(
    corrector: AutoCorrector,
    before: str,
    typed: str,
    intended: str | None,
    schema: SchemaSnapshot,
) -> Example | None:
    text = before + typed
    built = corrector.candidate_rows(text, typed, len(before), schema, extract_table_refs(text))
    if built is None:
        return None
    rows, options = built
    if intended is None:
        return (rows, 0)
    for index, (candidate, _) in enumerate(options):
        if candidate.upper == intended:
            return (rows, index + 1)
    return None


def correction_examples(
    corrector: AutoCorrector,
    statement: str,
    schemas: tuple[SchemaSnapshot, SchemaSnapshot],
    rng: random.Random,
    identifier_positions: list[str],
    per_word: int = 4,
) -> list[Example]:
    empty, full = schemas
    code = strip_non_code(statement)
    examples: list[Example] = []
    for match in WORD_RE.finditer(code):
        word = match.group(0)
        upper = word.upper()
        before = current_statement_text(code[: match.start()])
        in_schema = upper in full.tables or full.is_known_word(upper)
        if upper in _VOCAB and len(upper) >= 4 or in_schema and len(upper) >= 4:
            variants = typo_variants(upper)
            for typo, _ in rng.sample(variants, min(per_word, len(variants))):
                schema = full if in_schema or rng.random() < 0.5 else empty
                example = _correction_example(corrector, before, typo, upper, schema)
                if example is not None:
                    examples.append(example)
        elif upper not in _VOCAB and len(upper) >= 3:
            identifier_positions.append(before)
            example = _correction_example(corrector, before, word, None, empty)
            if example is not None:
                examples.append(example)
    return examples


def name_examples(
    corrector: AutoCorrector,
    positions: list[str],
    rng: random.Random,
    count: int,
    empty: SchemaSnapshot,
) -> list[Example]:
    """Names that look like keywords (``orders``, ``group_id``) typed where a name belongs."""
    if not positions:
        return []
    stems = [word for word in _VOCAB if len(word) >= 4 and word.isalpha()]
    examples: list[Example] = []
    for _ in range(count):
        typed = rng.choice(stems).lower() + rng.choice(_NAME_SUFFIXES)
        example = _correction_example(corrector, rng.choice(positions), typed, None, empty)
        if example is not None:
            examples.append(example)
    return examples


# -- fitting -------------------------------------------------------------------


def fit(
    head: Head,
    examples: list[Example],
    *,
    epochs: int,
    rng: random.Random,
    lr: float = 0.5,
    l2: float = 1e-4,
) -> None:
    ordered = list(examples)
    for _ in range(epochs):
        rng.shuffle(ordered)
        for rows, chosen in ordered:
            head.learn(rows, chosen, lr=lr, l2=l2, anchor=False)


def threshold_curve(head: Head, examples: list[Example]) -> list[tuple[float, int, float]]:
    """``(confidence cut-off, corrections applied, share of them that are right)``."""
    scored: list[tuple[float, bool]] = []
    for rows, chosen in examples:
        if len(rows) < 2:
            continue
        probabilities = head.probabilities(rows)
        best = max(range(1, len(rows)), key=lambda index: probabilities[index])
        scored.append((probabilities[best], best == chosen))
    curve = []
    for step in range(50, 100):
        tau = step / 100
        applied = [ok for confidence, ok in scored if confidence >= tau]
        curve.append((tau, len(applied), sum(applied) / len(applied) if applied else 1.0))
    return curve


def choose_threshold(head: Head, examples: list[Example]) -> float:
    """Smallest confidence at which applied corrections are right ``_PRECISION_TARGET`` of the time."""
    for tau, applied, precision in threshold_curve(head, examples):
        if applied >= 30 and precision >= _PRECISION_TARGET:
            return tau
    return 0.99


def accuracy(head: Head, examples: list[Example]) -> float:
    right = sum(1 for rows, chosen in examples if _argmax(head.probabilities(rows)) == chosen)
    return right / max(1, len(examples))


def _argmax(values: list[float]) -> int:
    return max(range(len(values)), key=values.__getitem__)


def train(
    *,
    seed: int = 13,
    epochs: int = 6,
    folds: int = 5,
    log: Callable[[str], None] = print,
) -> Ranker:
    rng = random.Random(seed)
    statements = list(TRAIN_STATEMENTS)
    schema = schema_from(TRAIN_SCHEMA, "TRAIN")
    empty = SchemaSnapshot(owner="X", loaded=True)
    complete: list[tuple[int, Example]] = []
    correct: list[tuple[int, Example]] = []
    started = time.perf_counter()
    for fold in range(folds):
        held_out = statements[fold::folds]
        model = MiniSqlModel(corpus=[s for i, s in enumerate(statements) if i % folds != fold])
        corrector = AutoCorrector(lambda: empty, model)
        positions: list[str] = []
        for statement in held_out:
            complete += [(fold, e) for e in completion_examples(model, statement, schema, rng)]
            correct += [
                (fold, e)
                for e in correction_examples(
                    corrector, statement, (empty, schema), rng, positions
                )
            ]
        correct += [
            (fold, e) for e in name_examples(corrector, positions, rng, len(held_out) * 20, empty)
        ]
    log(
        f"examples: {len(complete)} completion, {len(correct)} correction "
        f"({time.perf_counter() - started:.1f}s to generate)"
    )

    def strip(items: list[tuple[int, Example]], keep: Callable[[int], bool]) -> list[Example]:
        return [example for fold, example in items if keep(fold)]

    # Tune the correction threshold on fold 0 with a head that never saw it.
    probe = Head()
    fit(probe, strip(correct, lambda f: f != 0), epochs=epochs, rng=rng)
    validation = strip(correct, lambda f: f == 0)
    threshold = choose_threshold(probe, validation)
    curve = threshold_curve(probe, validation)
    log(
        "held-out fold, corrections applied / precision: "
        + ", ".join(f"{t:.2f}: {n}/{p:.1%}" for t, n, p in curve if round(t * 100) % 10 == 0 or t == 0.95)
    )
    log(
        f"threshold {threshold:.2f} (held-out fold: "
        f"{accuracy(probe, strip(correct, lambda f: f == 0)):.1%} top-1 incl. 'already right')"
    )

    ranker = Ranker({})
    fit(ranker.head("complete"), strip(complete, lambda f: True), epochs=epochs, rng=rng)
    fit(ranker.head("correct"), strip(correct, lambda f: True), epochs=epochs, rng=rng)
    ranker.thresholds["correct"] = threshold
    log(
        f"fit accuracy: complete {accuracy(ranker.head('complete'), strip(complete, lambda f: True)):.1%}, "
        f"correct {accuracy(ranker.head('correct'), strip(correct, lambda f: True)):.1%} "
        f"({time.perf_counter() - started:.1f}s total)"
    )
    return Ranker(ranker.to_prior())


# -- evaluation on held-out statements ---------------------------------------


def evaluate(
    ranker: Ranker,
    *,
    use_schema: bool = False,
    per_occurrence: int = 8,
    seed: int = 7,
    max_typos: int | None = None,
) -> dict[str, Any]:
    """Measure the corrector on typos at real positions of ``EVAL_STATEMENTS``."""
    rng = random.Random(seed)
    model = MiniSqlModel()
    model.ranker = ranker
    schema = schema_from(EVAL_SCHEMA, "EVAL") if use_schema else SchemaSnapshot(owner="X", loaded=True)
    corrector = AutoCorrector(lambda: schema, model)
    outcome: Counter[str] = Counter()
    by_kind: dict[str, Counter[str]] = {}
    mistakes: list[tuple[str, str, str]] = []
    started = time.perf_counter()
    done = 0
    for statement in EVAL_STATEMENTS:
        code = strip_non_code(statement)
        for match in WORD_RE.finditer(code):
            word = match.group(0)
            upper = word.upper()
            if upper in _VOCAB and len(upper) >= 4:
                variants = typo_variants(upper)
                for typo, kind in rng.sample(variants, min(per_occurrence, len(variants))):
                    if max_typos is not None and done >= max_typos:
                        break
                    done += 1
                    result = corrector.correct(statement[: match.start()] + typo)
                    if result is None:
                        label = "none"
                    elif result.replacement.upper() == upper:
                        label = "fixed"
                    else:
                        label = "wrong"
                        mistakes.append((upper, typo, result.replacement))
                    outcome[label] += 1
                    by_kind.setdefault(kind, Counter())[label] += 1
            elif upper not in _VOCAB and len(upper) >= 3 and not use_schema:
                outcome["names"] += 1
                result = corrector.correct(statement[: match.start()] + word)
                if result is not None:
                    outcome["names_changed"] += 1
                    mistakes.append(("NAME", word, result.replacement))
    total = outcome["fixed"] + outcome["wrong"] + outcome["none"]
    return {
        "typos": total,
        "fixed": outcome["fixed"] / max(1, total),
        "wrong": outcome["wrong"] / max(1, total),
        "none": outcome["none"] / max(1, total),
        "names": outcome["names"],
        "names_changed": outcome["names_changed"],
        "by_kind": {
            kind: {label: counts[label] / max(1, sum(counts.values())) for label in ("fixed", "wrong", "none")}
            for kind, counts in sorted(by_kind.items())
        },
        "mistakes": mistakes,
        "seconds": time.perf_counter() - started,
    }


def _report(label: str, result: dict[str, Any], log: Callable[[str], None]) -> None:
    log(f"{label}: {result['typos']} typos in {result['seconds']:.1f}s")
    log(
        f"  fixed {result['fixed']:.1%} | wrong {result['wrong']:.1%} | "
        f"not corrected {result['none']:.1%}"
    )
    if result["names"]:
        log(f"  correct names rewritten: {result['names_changed']} of {result['names']}")
    for kind, shares in result["by_kind"].items():
        log(
            f"    {kind:7s} fixed {shares['fixed']:.0%}  wrong {shares['wrong']:.0%}  "
            f"none {shares['none']:.0%}"
        )
    if result["mistakes"]:
        log(f"  mistakes: {result['mistakes'][:8]}")


def write_prior(ranker: Ranker, path: Path = PRIOR_PATH) -> None:
    payload = ranker.to_prior()
    payload["trained_on"] = {
        "statements": len(TRAIN_STATEMENTS),
        "note": "python -m oracli.train_ranker --write",
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=1, sort_keys=True) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m oracli.train_ranker")
    parser.add_argument("--write", action="store_true", help="write the trained prior into the package")
    parser.add_argument("--eval-only", action="store_true", help="evaluate the shipped prior only")
    parser.add_argument("--epochs", type=int, default=6)
    parser.add_argument("--seed", type=int, default=13)
    args = parser.parse_args(argv)

    ranker = Ranker() if args.eval_only else train(seed=args.seed, epochs=args.epochs)
    if args.write and not args.eval_only:
        write_prior(ranker)
        print(f"wrote {PRIOR_PATH}")
    _report("held-out, no schema", evaluate(ranker), print)
    _report("held-out, with schema", evaluate(ranker, use_schema=True), print)
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
