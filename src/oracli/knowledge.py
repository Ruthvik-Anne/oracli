"""Combine the bundled error catalog with locally encountered errors."""

from __future__ import annotations

from typing import Iterable

from oracli.encountered_errors import EncounteredError, EncounteredErrorStore
from oracli.error_catalog import (
    ErrorCatalog,
    ErrorEntry,
    format_guidance,
    normalize_code,
)
from oracli.error_guidance import ParsedError

__all__ = ["ErrorAdvisor"]

_WRAPPER_CODES = frozenset({"ORA-06550"})


class ErrorAdvisor:
    """Look up guidance, record new errors, and expose HELP topics."""

    def __init__(
        self,
        catalog: ErrorCatalog | None = None,
        store: EncounteredErrorStore | None = None,
    ) -> None:
        self.catalog = catalog
        self.store = store

    # -- error-time guidance ----------------------------------------------
    def guidance(
        self,
        parsed: ParsedError,
        *,
        statement: str | None = None,
        full: bool = False,
        record: bool = True,
    ) -> list[str]:
        bundled = self._bundled_entry(parsed)
        if bundled is not None:
            return format_guidance(bundled, full=full)

        recorded: list[EncounteredError] = []
        if record and self.store is not None and parsed.distinct_codes():
            known = [
                code
                for code in parsed.distinct_codes()
                if self.catalog is not None and self.catalog.get(code) is not None
            ]
            recorded = self.store.record_parsed(
                parsed,
                statement=statement,
                known_codes=known,
            )

        local = self._best_local(parsed, recorded)
        if local is not None:
            if local.enhanced:
                return format_guidance(local.to_entry(), full=full)
            return [
                f"  {local.code} · new Oracle error recorded",
                f"  Why: {local.oracle_message or parsed.raw_text}",
                "  This error is not in the bundled catalog. It was saved so it can "
                "be enriched later.",
                f"  Inspect: HELP {local.code}",
            ]
        return []

    def _bundled_entry(self, parsed: ParsedError) -> ErrorEntry | None:
        if self.catalog is None:
            return None
        for code in parsed.distinct_codes():
            if code in _WRAPPER_CODES:
                continue
            entry = self.catalog.get(code)
            if entry is not None:
                return entry
        for code in parsed.distinct_codes():
            entry = self.catalog.get(code)
            if entry is not None:
                return entry
        return None

    def _best_local(
        self,
        parsed: ParsedError,
        recorded: Iterable[EncounteredError],
    ) -> EncounteredError | None:
        if self.store is None:
            return None
        candidates: list[EncounteredError] = []
        for entry in recorded:
            candidates.append(entry)
        if not candidates:
            for code in parsed.distinct_codes():
                entry = self.store.get(code)
                if entry is not None:
                    candidates.append(entry)
        if not candidates:
            return None
        # Prefer an enriched entry; otherwise prefer the most specific code.
        enriched = [entry for entry in candidates if entry.enhanced]
        if enriched:
            return enriched[0]
        non_wrapper = [entry for entry in candidates if entry.code not in _WRAPPER_CODES]
        return (non_wrapper or candidates)[0]

    # -- HELP --------------------------------------------------------------
    def lookup(self, code: str) -> ErrorEntry | None:
        if self.catalog is not None:
            entry = self.catalog.get(code)
            if entry is not None:
                return entry
        if self.store is not None:
            local = self.store.get(code)
            if local is not None:
                return local.to_entry()
        return None

    def help_lines(self, topic: str) -> list[str]:
        text = str(topic or "").strip()
        if not text:
            return []
        canonical = normalize_code(text)
        if canonical is not None:
            entry = self.lookup(canonical)
            if entry is not None:
                return format_guidance(entry, full=True)
            local = self.store.get(canonical) if self.store is not None else None
            if local is not None:
                return self._pending_lines(local)
            return [f'  No catalog entry for "{canonical}".']

        results: list[ErrorEntry] = []
        seen: set[str] = set()
        if self.catalog is not None:
            for entry in self.catalog.search(text, limit=8):
                if entry.code not in seen:
                    seen.add(entry.code)
                    results.append(entry)
        if self.store is not None:
            for local in self.store.search(text, limit=8):
                if local.code in seen:
                    continue
                seen.add(local.code)
                results.append(local.to_entry())
        if not results:
            return [
                f'  No catalog entries match "{text}".',
                "  Try HELP with a command name (SET, DEFINE, SPOOL) or an error code.",
            ]
        lines = [f'  Entries matching "{text}":']
        for entry in results:
            lines.append(f"    {entry.code}  {entry.title}")
        lines.append("  Use HELP <code> for the full entry.")
        return lines

    def pending_help(self, limit: int = 50) -> list[str]:
        if self.store is None:
            return ["  No local error store is configured."]
        entries = self.store.pending(limit=limit)
        if not entries:
            return ["  No pending errors have been recorded."]
        lines = ["  Errors waiting for enrichment:"]
        for entry in entries:
            lines.append(
                f"    {entry.code}  seen {entry.count}x  {entry.oracle_message}"
            )
        lines.append(f"  Database: {self.store.path}")
        return lines

    @staticmethod
    def _pending_lines(local: EncounteredError) -> list[str]:
        lines = [
            f"  {local.code} · new Oracle error recorded",
            f"  Why: {local.oracle_message}",
            f"  First seen: {local.first_seen_at}",
            f"  Last seen: {local.last_seen_at}  ({local.count}x)",
        ]
        if local.sample_statement:
            lines.append(f"  Sample statement: {local.sample_statement}")
        lines.append("  This entry has not been enriched yet.")
        return lines
