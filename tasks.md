# oracli tasks

Last updated: 2026-12-21. This is the master list of everything the user has asked for.
Rules for this file:

- A new request goes in here FIRST, with a status, before any code is written.
- Status key: `[x]` done and verified, `[~]` built but not fully verified, `[!]` in
  progress or currently broken, `[ ]` not started.
- "Verified" means a test or a live run showed it, not that the code was written.
- Do not run DDL/DML or create DB users without asking the user first.
- Not done means not done: say so in the report, do not round it up.

## Snapshot (2026-12-22, later)

- Tests: **305 pass**. Wheel rebuilt, installed in `%TEMP%\opencode\cleanvenv3`, launched in
  a real console (stayed up, no stderr). Nobody has typed in it yet.
- [x] A3 remainder: other schemas in the dropdown (`OWNER`, then `OWNER.table`). XE: 18 owners,
  1,295 objects, 0.6 s.
- [x] A8 `clear`: tested; `CLEAR SCREEN` in scripts is a no-op.
- [x] A11 `$report`; [x] A12 context-aware error help (`diagnose.py`), seven cases checked
  live on XE. Rules only; codes without a rule get the catalog text.
- [x] A13 learning from interaction (`feedback.py`): accepted, typed, dismissed, kept, undone
  (Backspace), event log, `replay()`. No command runs `replay` yet. Effect on ranking quality
  has **not** been measured with real use.
- [x] Missing tests added: typos, n-grams, model store, ranker learning, corrector accuracy.
- Open: autocorrect accuracy 84% vs proposed 95%; user's hands-on test of keys, mouse,
  resize and layout; non-SYS account; Python 3.11; em dash display in PowerShell pipes.

## Update 2026-12-22: adaptive colours (A14)

- [x] A14. Colours adapt to the terminal background and are chosen by WCAG contrast
  (`theme.py`; OSC 11 query, `ORACLI_BACKGROUND` override). 317 tests pass; wheel rebuilt.
  Checked in Windows Terminal with a dark theme: background read in 57 ms, no stray input.
  Not seen: a light theme in a real terminal, legacy conhost, how the colours look to a
  person.

## Update 2026-12-22: output layout and semicolons

- [x] A15. Help grouped under headings with a highlighted command column; help and error text
  wrap between words with hanging indent (`prose.py`), errors use `Likely / Try / Why / Fix`.
  Result tables unchanged. Seen as a rendered 64-column screen, not by a person.
- [x] A16. Typed SQL without `;` or `/` is an error and nothing runs (commands exempt;
  PL/SQL may end in `END;`). F3 now adds the `;`. Deliberately differs from SQL*Plus.
- 329 tests pass; wheel rebuilt.

## Update 2026-12-22: mouse copy and paste

- [~] A17. Copy on select (output and editor) and paste on right click (`clipboard.py`).
  333 tests; in a real console with injected mouse events: drag copied, right click pasted,
  clipboard round trip ok. **Not tried with a physical mouse.** Selection cannot extend past
  the visible screen by dragging; resizing clears it.

## Update 2026-12-23: type tags, SQL grammar, publishing

- [x] A18. Column data-type tags in the dropdown; type-aware ranking; SQL grammar rules
  (`grammar.py`) as ranker features, prior retrained. 358 tests. Listing 8,700 tables after
  `FROM ` takes about 160-200 ms (was 80 ms): optimise if it is felt. Corrector on generated
  typos: 85% fixed, 0.3% wrong. New small issue: `DBMS_OUTPUT` suggestion fixed.
- [x] A19. Published 2026-12-23: https://github.com/Ruthvik-Anne/oracli (public, MIT),
  release v0.1.0 with wheel and sdist. Installed from the release URL into a fresh venv and
  checked: version, shipped ranker prior, error catalog. `.pypirc` not used. Not on PyPI.

## A. Requests from the user, and where each stands

### Done
- [x] A1. `$` prefix for oracli-only commands; SQL and SQL*Plus commands stay plain; same
  rule in scripts. `$SET AUTOCORRECT|AUTOCOMPLETE`, `$HELP KEYS`, `$HELP PENDING`; plain
  `SET AUTOCORRECT` / `HELP KEYS` print a hint. Tests in `tests/test_engine.py`.
- [x] A2. Load columns on demand (fixes the silent 400-table cap). Live-checked on XE.
- [x] A3. Discover tables/columns the way `DESC` does: `Database.describe` reused, remote
  `OWNER.TABLE` objects, cached "is this a real column anywhere I can see" lookup so the
  corrector leaves real columns alone. Tests: `tests/test_schema.py`.
- [x] A4. Automatic OS login with no flags: plain `oracli` connects `/ as sysdba`
  (throwaway DB, user confirmed). `/nolog` starts disconnected; `--script` never
  auto-connects. Live-checked with Oracle env vars cleared (Thick found via PATH).
- [x] A5. Fix startup crash `ImportError: cannot import name 'DWORD' from 'ctypes'` and add
  `tests/test_terminal.py` (the pipe tests never built the real Win32 input stack).

### Built, not fully verified
- [~] A6. Ctrl+Space opens the completion list (works on an empty editor). Pipe-input test
  passes. **Not tried in a real terminal.**
- [~] A7. Column lookup off the UI thread: `src/oracli/lookup.py` worker thread with its own
  connection, results applied on the UI thread; engine wiring, CLI wiring, 8 tests,
  live-checked against XE. Decision: thread, not a separate process (threads already
  share memory). **Open:** first answer took ~9 s live (includes opening the 2nd
  connection) and was never profiled; never exercised inside a running TUI.
- [x] A8. `clear` command (clears the screen, shows the banner again, history kept):
  `_is_clear_command` / `_clear_screen` in `tui.py`, `HELP CLEAR` text. **No test written,
  never run.** Also: the engine's `CLEAR` is still listed as unsupported for `--script`.
- [~] A9. Context- and position-aware completion. Built: Kneser-Ney trigram model
  (`model.py`), clause/position classifier `query_position` (`completion.py`,
  13 cases in `tests/test_context.py`), learned clause statistics instead of hand-set
  boosts, persistent model store (`model_store.py`, `~/.oracli/model.db`, override
  `ORACLI_MODEL_DB`), first-version learned ranker (`ranker.py`) updated from accepted
  completions. **Open:** 3 tests failing (above); `model_store.py` has no tests; the TUI
  never calls `record_choice`, so the ranker never actually learns; the engine does not
  save ranker weights. Research done (SnipSuggest VLDB 2010, interpolated Kneser-Ney,
  DataGrip/DBeaver engines).

### Not started
- [~] A10 (**BUILT 2026-12-21, pipe-tested and screen-dumped; not seen in a real
  terminal**). Tests: `test_tui_prompt_sits_directly_under_the_last_output_line`,
  `test_tui_scrolling_back_hides_prompt_and_typing_returns_to_it`, plus the rewritten
  prompt/busy/scroll/resize tests. Rendered screens checked at 60x14 for: fresh start
  (banner, `SQL>` right under it), after a query, output filling the screen (prompt on the
  last row), scrolled back (whole screen is history), typing (prompt returns, completion
  menu opens above it). Fixed on the way: history now loads when the editor resets,
  because the editor is no longer rendered while a statement runs.
  Known: while the editor is hidden, the focused window is still the editor (Ctrl+C
  cancel works). `docs`/README updated. Original request below.
  A10. **REPL-style layout.** The input line must not be pinned to the bottom; it must
  sit directly under the last output line like a normal REPL, while still using a
  full-screen TUI internally. User decision: the **whole screen scrolls like a terminal**
  (transcript and prompt scroll together) and the **status bar is removed**.
  Findings: prompt_toolkit's `ScrollablePane` forces the focused window into view on every
  render, so scrolling up would snap back; wheel events are handled by `TranscriptControl`,
  not the pane. Needs a custom container or a rework of `TranscriptControl` so the editor
  is part of the scrolled content, plus updates to many `tests/test_tui.py` tests that read
  the status text. D1 is answered: no busy indicator.
  **Chosen implementation (in progress):** instead of a `ScrollablePane` (it renders a
  10,000-line virtual screen every frame and snaps back to the focused window) keep the
  windowed `TranscriptControl` and make the layout flow like a terminal:
  1. the transcript window's height is its own content height (capped to the screen), so
     the prompt sits directly under the last output line;
  2. an empty filler window below absorbs the leftover rows;
  3. when output fills the screen the prompt is at the bottom and output scrolls above it;
  4. scrolling up (PgUp, wheel, Ctrl+Home) hides the prompt so the whole screen shows
     history, like terminal scrollback; typing, Enter, history keys or Ctrl+End bring it back;
  5. the prompt is hidden while a statement runs and returns under the new output;
  6. the status bar and its key-hint footer are removed (the banner points to `$HELP KEYS`).
  Tests that read the status text or the old fixed pane heights must be rewritten.
- [x] A11. **Report a wrongly interpreted error.** A command to flag the last (or a named)
  error message as wrongly interpreted. **Open question D2** (name, what is stored, what it
  changes).
- [x] A12. **Context-aware, smarter error helper.** Oracle codes are too general (for
  example ORA-00942 covers a typo, a missing privilege and the wrong schema). Today
  `ErrorAdvisor.guidance(parsed, statement=...)` receives the failing statement but never
  uses it; guidance is a lookup by code. Ideas to confirm (**D3**): use the error offset
  (`ExecutionError.offset` already exists), the statement and its clause, and the schema
  (did-you-mean for tables and columns using the same edit-distance scoring as the
  corrector), plus the user's reports from A11.

- [x] A13. **RLHF-style learning from human interaction** ("apply concepts of RLHF based on
  the human interaction and everything"). Not started; builds on the redesign in section B.
  Plan (needs confirmation, see D5): treat what the user does as preference feedback on the
  ranker's choices, and update the policy with a KL-style pull back to the shipped
  reference (the prior), as RLHF does.
  - Signals to capture: accepted completion (positive; the shown alternatives are the
    rejected ones), completion list dismissed with Esc or typed past (negative for the top
    suggestion), an autocorrection the user immediately undoes (strong negative, and the
    typed word becomes evidence for "already correct"), an autocorrection kept, and later
    `$report` of a wrong error explanation (A11/A12).
  - Update rule: listwise Bradley-Terry (softmax) preference step per event, AdaGrad,
    L2 anchor to the prior (already in `ranker.py`), plus a stored interaction log so the
    ranker can be re-fit offline from the whole log (replay).
  - Honest limit to state in the README: this is RLHF-inspired online preference learning
    on a few dozen weights from one user, not RLHF on a language model.
  - Missing today: an undo-autocorrect gesture; dismiss/typed-past detection; any event log.

### Principles the user stated (apply to every task)
- The tool is for beginners to explore and learn SQL, using SQL as in SQL*Plus. Not for
  production. Errors and help should teach.
- Do not hardcode the suggestion system; make it intelligent and learn. The learned model
  must be persistent, not rebuilt each start.
- Do not scope creep: new requests are written here first.

## B. In progress: ranker and corrector redesign (covers A9 plus the three items below)

User asks, all part of this redesign:
- [x] B1. Autocorrect must work for **all SQL keywords**. Example from the user: typing
  `lik` did not become `LIKE`.
- [x] B2. The corrector must **reuse the ranker's scores** (one shared context scoring path).
- [~] B3. The ranker must be much more advanced, powerful and intelligent. User chose a
  **small learned ranker** (not a neural language model), trained online, small to store.

Measured baseline of the current corrector (held-out statements, 992 typos, script at
`%TEMP%\opencode\eval_corrector.py`):

| Measure | Result |
|---|---|
| Fixed correctly | 79.5% |
| Wrongly "fixed" | 0.4% |
| Not corrected | 20.1% |
| Stopped-early typos (`lik`, `selec`) | 0% fixed |
| Correct identifiers rewritten | 16 of 105 (14 were `orders` -> `ORDER`) |

Root cause of `lik`: `LIKE` scores 0.627, `LINK` 0.603, margin 0.024 is under the required
0.05. Nothing in the scoring knows `WHERE x lik` means `LIKE`.

Design (decided, not all built):
1. Class-based n-grams: names that are not SQL vocabulary become `<ID>`, so `WHERE <ID> LIKE`
   is learned once for every table. Word-level and class-level Kneser-Ney both feed the ranker.
2. Noisy-channel corrector: score = P(typo | word) x P(word | context). The typo model is
   keyboard-aware (neighbour keys, swaps, drops, doubles, stopping early). A "the typed word
   is already right" hypothesis competes; correct only if the posterior is high. This
   replaces the fixed margin rule.
3. One shared scoring path (`ContextFeatures`): the completer and the corrector use the same
   context features and two weight heads (`complete`, `correct`).
4. Initial weights are **trained, not hand-set**: synthetic-typo and next-token training on
   `seed_corpus.py` (k-fold so the model never scores a statement it counted), shipped as
   `oracli/data/ranker_prior.json`. Personal learning (accepts) is stored as small deltas
   in `model.db` and anchored to the prior (AdaGrad, L2 toward prior).
5. No training at startup; startup only loads counts and weights.

Files (all uncommitted, no git repo): `typos.py` (keyboard-aware typo model, fast edit
distance), `seed_corpus.py` (TRAIN and held-out EVAL statements and schemas), `ngram.py`
(Kneser-Ney core), `sqlpos.py` (clause/position classifier moved out of `completion.py`),
`model.py` (word and `<ID>`-class n-grams, clause statistics, recency, accepts, journal),
`ranker.py` (v2: two heads, AdaGrad, prior anchor, persisted deltas), `scoring.py` (shared
`ContextFeatures`), `completion.py` (rewritten: candidates ranked by the `complete` head),
`corrector.py` (rewritten: noisy-channel posterior, "already correct" hypothesis,
`candidate_rows` shared with training), `train_ranker.py` (k-fold training, threshold
tuning, held-out evaluation), `model_store.py` (counts + ranker deltas, schema version 2),
`lookup.py`; wiring in `engine.py` (`save_learning`) and `cli.py`.

Steps:
- [x] `model.py` on top of `ngram.py` with `<ID>` classes and role-based kinds for names.
- [x] `ranker.py` v2: heads, AdaGrad, prior anchor, persisted deltas.
- [x] `scoring.py`: `ContextFeatures`, edit features, null hypothesis.
- [x] Rewrite `SqlCompleter` ranking and `AutoCorrector` decision on the shared path.
- [x] Training module (`python -m oracli.train_ranker`, `--eval-only`, `--write`).
- [x] Shipped prior `src/oracli/data/ranker_prior.json` (12 epochs, threshold 0.61).
- [ ] Wire `record_choice` in `tui.py` (so accepts teach the ranker) and call
  `engine.save_learning()` afterwards. Not wired: the ranker does not learn from use yet.
- [ ] Hit the acceptance targets below, then tune `train_ranker.py` if not.
- [ ] Tests: `typos`, `ngram`, `model`, `model_store` round trip, ranker learning,
  corrector eval thresholds, completer ordering. Then update the 14 failing tests only
  where the new behaviour is the intended one.
- [ ] Policy change to document: while the async lookup is pending, an unverified word
  currently counts as a known column (so it is NOT corrected the first time it is typed).
  Decide whether pending should mean "allow correction" instead (see A7).

First measured result of the new design (2 epochs only; held-out typos, no schema):
fixed 62.7%, wrongly fixed 0.3%, not corrected 37.0%; correct names rewritten 0 of 105
(baseline 16 of 105); stop-early typos 42% fixed (baseline 0%). The correction threshold
fell back to its 0.99 cap, so the corrector is under-correcting. The 12-epoch run is the
next data point; fix rate must come up before this counts as an improvement over the old
corrector (79.5%).

Proposed acceptance targets (**confirm with the user**), on the held-out typo set:
- at least 95% of typos of keywords with 4+ letters fixed, including stopped-early ones;
- at most 0.5% wrongly "fixed";
- at most 1% of correctly typed identifiers changed (baseline 15%);
- `WHERE x lik` becomes `LIKE`; no training work at startup; model survives a restart.
Caveat to repeat in the report: these are synthetic typos, not real user typos.

## C. Verification debt (never checked, do not claim these work)

- Real Windows Terminal / console: Shift+Enter, Ctrl+Space, F-keys, mouse wheel, resize.
  Only simulated pipe input has been used.
- Launch of the installed wheel's TUI from an unrelated folder.
- Any user other than SYS on the live DB; `WHENEVER SQLERROR EXIT` and `CONNECT` in a script
  run live; DML/DDL paths (ask the user first).
- Python 3.11 (declared minimum; only 3.12 tested).
- Console encoding: the em dash in guidance prints as `?` through PowerShell (see defect 10).
- A flaky pipe test (`test_tui_completion_works_immediately_after_a_statement_runs` and
  `test_tui_multiline_editing_and_history_navigation`) has failed intermittently.
- Not built (said earlier): `$SHOW`; a CLI for enriching recorded errors; showing other
  schemas' object names in the dropdown (user approved, not built); foreign-key aware
  JOIN suggestions (a DataGrip feature, not requested).

## D. Decisions (answered by the user on 2026-12-21)

- **D1. Answered:** busy / cancelling / waiting-for-input states **need not be shown**. No
  status bar and no replacement indicator. (Ctrl+C still cancels a running statement;
  an `ACCEPT` prompt is still its own input line.)
- **D2. Answered:** the command is **`$report`**. It takes no argument and **automatically
  reports the latest error result**. Still to design inside that: what is stored (code,
  message, statement, the guidance shown, timestamp) and how it feeds back (see A12).
- **D3. Answered:** error helper = **both** rule-based refinement for common codes **and**
  learning from `$report` reports.
- **D4. Answered, order of work (first version):**
  1. Finish the ranker/corrector redesign and get the tree green (section B).
  2. REPL layout (A10).
  3. `clear` command tests and polish (A8).
  4. Error helper and `$report` (A11, A12).
  5. Rebuild the wheel, update the README, then a manual run in a real terminal.
- **D4 revised by the user on 2026-12-21:** write everything here, **complete the UI first
  (A10), then build the wheel**. The rest (section B remainder, A13 RLHF, A8, A11, A12)
  follows the wheel. The wheel still needs the trained ranker prior and a green suite.
- **D5. Answered 2026-12-22: numbers AND a local event log** (SQL text included, `CONNECT`
  passwords masked), so the ranker can be re-fit from history. Now in progress, in order:
  learning signals and log (A13), `$report` + context-aware error helper (A11/A12), `clear`
  test (A8), missing tests, other schemas' names in the dropdown (approved earlier).

---

# Archive: original v1 checklist and defect log (kept for history)

## Remaining v1 work (original checklist)

- [x] Manual TUI probes (pipe input, one app instance per scenario; probe script
      in `%TEMP%\opencode\oracli_probe_tui.py`, all 8 scenarios PASS)
  - [x] Completion: type `sel`, confirm async completions arrive, first row highlighted
        WITHOUT previewing text in the buffer, Enter accepts; Tab cycles; Esc cancels;
        Up/Down move through the dropdown before cursor/history.
  - [x] Autocorrect / autocapitalize on space: `slect ` -> `SELECT `, `form ` -> `FROM `
        (in SQL context), not inside strings/comments/quoted identifiers, not after
        `.`/`&`/`:`; respect `SET AUTOCORRECT OFF`.
  - [x] Multiline editing: Shift+Enter newline; Up moves within multiline before history;
        Up recalls the whole multiline statement; Down restores the draft; F3 recalls
        last executed statement; F5/Ctrl+J submit.
  - [x] Prompt bridge (`ACCEPT ... HIDE PROMPT 'Password: '`): prompt row shown, hidden input,
        Enter accepts, Esc/Ctrl+C cancels; `CONNECT` missing-password path (live check below).
  - [x] `EXIT [n]` returns the requested code; Ctrl+D on empty editor exits 0; DB closed.
  - [x] Ctrl+C idle clears the editor; Ctrl+C while busy cancels via `db.raw.cancel()`.
  - [x] Transcript: PageUp/PageDown/Ctrl+Home/Ctrl+End; follow pauses on scroll-up and
        resumes on a new command; status footer shows READY/RUNNING/CANCEL/SCROLL/INPUT.
  - [x] Width calibration: transcript wraps to actual pane width; resize rewraps; wide
        table auto-fits (continuous mode, no page breaks) at 40 cols and rewraps 40->70->30.
- [x] Fix defects found by the probes in `src/oracli/tui.py` (or related modules).
- [x] Regression tests
  - [x] `tests/test_tui.py`: TranscriptControl (wrap, CJK/tabs, scroll, follow/pause,
        mouse scroll, width rewrap, logical_text); OraCliTui pipe-input scenarios above
        (use `ORACLI_HISTORY_DB`/`ORACLI_ERRORS_DB` or tmp paths, never touch `~/.oracli`).
  - [x] `tests/test_cli.py`: `parse_logon` forms (`user/pass@dsn`, `user@dsn`, `user`,
        `/`, `/@dsn`, `/ as sysdba`, `user/pass as sysdba`, `/nolog`, quoted), flag
        conflicts, `--script` output + exit code, missing script SP2-0310, `--no-guidance`,
        non-TTY interactive message (rc 2), `--thick` failure (rc 1), `--lib-dir` implies
        Thick, interactive launch via stubbed `OraCliTui`.
  - [x] `tests/test_history.py`: password redaction in `store_string`/`append_string`,
        `record_history=False` does not double-store, `CONNECT` redaction through the engine.
  - [x] `tests/test_render.py`: `format_scalar`, heading/pagesize/continuous rules,
        `max_width` fit + wrap, `render_describe`.
  - [x] `tests/test_db.py`: thin default logon, external/privileged thick activation,
        thick failure handling, driver error mapping, `activate_thick_mode` once,
        `thick_library_dir`, schema snapshot from a fake connection (+ partial failure).
  - [x] `tests/test_intelligence.py`: transposed typo `select 1 form` -> `FROM`.
- [x] Full pytest green: 249 passed (`.venv\Scripts\python.exe -m pytest -q`).
- [~] Live read-only integration against Oracle XE (user approved `/ as sysdba`, read-only only):
  - Plain `"/"` (OS auth as this Windows user) -> `ORA-01017`, rc 1 (no `OPS$` mapping).
  - [x] `oracli --script` read-only script with `/ as sysdba`
    (`%TEMP%\opencode\live_readonly.sql`): `SELECT USER, SYSDATE FROM dual` -> `SYS`,
    `DESC dual` -> DUMMY VARCHAR2(1), `ORA-00942` error with guidance on screen,
    `SPOOL` file written without guidance, `PROMPT`, rc 0.
  - [x] Schema snapshot against XE (`load_schema_snapshot`, SYS): 8,717 objects loaded in
    1.8 s, no error. Found defect 11 below.
  - [ ] `WHENEVER SQLERROR EXIT` failure path, `CONNECT` in script, and DML/DDL paths: not
        run (DML/DDL needs approval; `WHENEVER` failure path not yet run live).
  - [ ] TUI manual run against XE: connect banner, schema completion, query + table,
        error guidance, scroll.
  - [ ] Ask the user BEFORE creating any DB user/schema objects or running DML/DDL.
- [x] `README.md`: features, keybindings, `SET` options, TUI/CLI usage, logon forms, error
      catalog + local learning/enrichment workflow, divergences from SQL*Plus (autocommit
      off + rollback on exit), untested/known limitations (real Windows Terminal
      Shift+Enter, legacy Win32 console, mouse).
- [x] Build wheel + sdist (`uv build --wheel --sdist --out-dir dist`): `dist/oracli-0.1.0-py3-none-any.whl`
      contains `oracli/data/error_catalog.db` and the `oracli` console script.
- [x] Clean venv install (`%TEMP%\opencode\cleanvenv`, Python 3.12, from the wheel):
      `oracli --version` -> `oracli 0.1.0`; run from `%TEMP%\opencode`, package loaded from
      site-packages; `--script` ran `PROMPT` + `HELP ORA-00942` from the bundled catalog
      and returned rc 4 from `EXIT 4`.
  - [ ] Interactive TUI launch from the installed wheel: not run (no real terminal in this session).
- [ ] Final report: what was verified, what was NOT tested, next steps.

## Gaps / defects found

Probe round 1 (all fixed; regression tests pending):

1. `src/oracli/tui.py` — `_start_work` ran `self._engine_runner` directly instead of
   `_run_engine`, so the test/embedding hook never scheduled `_run_finished`; TUI stayed
   RUNNING forever. Fixed: worker thread always targets `_run_engine`, which invokes the
   hook when set.
2. `src/oracli/tui.py` — editor buffer wrapped `SqlCompleter` in prompt_toolkit's
   `ThreadedCompleter`. Its `generator_to_async_generator` blocks a default-executor
   thread forever on `q.get()` whenever a completion is abandoned; threads leak and
   `asyncio.run()` shutdown (i.e. app exit) can hang. It also left stale in-flight
   completion states that blocked new completions right after a statement executed.
   Fixed: completion now runs synchronously in the event loop against the immutable
   schema snapshot (no executor threads); probe/exit is clean. Watch UI latency with
   very large schemas.
3. `src/oracli/corrector.py` — transposed typo `form` scored trigram similarity 0
   against `FROM`, so `select * form ` was not corrected and bare `form ` was
   mis-corrected to `FOR`. Fixed by scoring `max(trigram, bigram)` character-gram
   Jaccard (`bigram_similarity`), plus regression tests in `tests/test_intelligence.py`.
7. `src/oracli/engine.py` — `HELP PENDING` text told users to run `python -m oracli.errors`,
   which does not exist. Corrected the text to the real `EncounteredErrorStore`
   export/import API and noted there is no CLI in v1. A CLI for enrichment is a
   post-v1 item (not built, to avoid scope creep).
8. Live check: OS-auth logon to XE returns ORA-01017 (see Remaining v1 work; blocked on user).
9. Cleanup (approved by user): removed unused `rich` from `pyproject.toml` (nothing imported
   it). Removed `src/oracli/editor.py` (legacy prompt_toolkit PromptSession path, superseded
   by `tui.py`; only `tests/test_editor.py` imported it) and `tests/test_editor.py`. The
   behaviours it tested (Enter/Shift+Enter/F3/F5/Up/Down history) are covered by
   `tests/test_tui.py` against the shipped app. Fixed a stale comment in `terminal.py`.
11. Defect (FIXED; user chose on-demand loading): `src/oracli/schema.py` `load_schema_snapshot` stops reading
    column rows once 400 distinct tables have columns (`len(columns) >= 400` break). Rows are
    ordered by table name, so every later table keeps an empty column list and completion
    silently shows no columns for it. Measured on XE: 400 tables with columns, 1,688 plain
    tables without (for example `DUAL`). Affects any schema with more than 400 tables.
    `MAX_SCHEMA_COLUMNS = 6000` is a separate cap; the live SYS schema totals 4,314 columns,
    so that cap was not hit.
12. Observation (before the fix): the SYS schema snapshot took 1.8 s at startup. After the fix,
    table names load in 0.25 s and each table's columns load on first use:
    `Engine.ensure_table_columns` (called from completion and the corrector, only while no
    statement runs). Live check on XE: `DUAL` returned `DUMMY VARCHAR2 NOT NULL=False`
    on demand. Tests: `tests/test_schema.py`. Trade-off: the corrector knows only the columns
    of tables the statement references, because it loads them before correcting.
13. Decision (user): oracli-only commands take `$`: `$SET AUTOCORRECT|AUTOCOMPLETE`,
    `$HELP KEYS`, `$HELP PENDING`. SQL*Plus commands stay plain, so SQL*Plus scripts run
    unchanged, and the `$` rule also applies in scripts. A plain `SET AUTOCORRECT` or
    `HELP KEYS` gets a hint pointing to the `$` form. The corrector skips `$`-prefixed words.
14. Feature (user request): Ctrl+Space opens the completion list with everything that can be
    typed at the cursor (keywords, functions, tables, columns in scope). Pipe test:
    `test_tui_ctrl_space_opens_completion_list_without_typing`. Not yet checked in a real
    terminal (Ctrl+Space arrives as NUL; prompt_toolkit maps it to `c-space`).
15. Flaky (observed once): `test_tui_multiline_editing_and_history_navigation` failed in one
    full-suite run and passed on rerun and in isolation. Timing-sensitive pipe test; watch it.
10. Open (observation): when `--script` output is piped through PowerShell, the em dash in
    guidance headers (`ORA-00942 — ...`) shows as `�`. This looks like console code-page
    decoding rather than an oracli bug, but it has not been checked in Windows Terminal or
    a redirected SPOOL file. Non-ASCII glyphs (`—`, `·`) may need an ASCII fallback if the
    console encoding is not UTF-8.

4. Earlier (pre-probe) fixes already in tree: `_TuiBuffer` synchronous history load
   (Up immediately after execution), `editor_window`/prompt/status explicit heights,
   Enter running the statement when the highlighted completion matches it exactly
   (`exit`), `pyproject.toml` upper bound `prompt-toolkit>=3.0.52,<4`.

Test-writing round (all fixed; covered by `tests/test_tui.py`):

5. `src/oracli/tui.py` — `_TuiBuffer.load_history_if_not_yet_loaded` appended the SQLite
   history to the left of the draft and then set `working_index`, which prompt_toolkit
   resets to cursor position 0. Because the loader runs lazily on the next render, typing
   `sel` right after a statement (fresh draft + reloaded history) left the cursor at 0,
   so the completer saw an empty prefix and showed no dropdown. Fixed: save/restore the
   cursor around the index change. Regression:
   `test_tui_completion_works_immediately_after_a_statement_runs`.
6. `src/oracli/tui.py` — Enter compared the highlighted completion with `buffer.text`
   instead of `complete_state.original_document.text`. After arrowing through the
   dropdown the buffer already showed the preview, so Enter executed e.g. `CODE` as a
   statement instead of only accepting the completion. Fixed: compare with the original
   typed document. Regression: `test_tui_up_down_move_through_dropdown_before_history`.
