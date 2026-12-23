# oracli

A SQL*Plus-style Oracle terminal with a modern inline SQL editor, whole-statement
history, and offline Oracle error guidance stored in SQLite.

oracli keeps the familiar SQL*Plus transcript (`SQL>` prompts, dashed result
tables, `N rows selected.`, `SP2-` and `ORA-` messages) and adds a full-screen
editor with completion, typo correction, and plain-English guidance for errors.
It does not need `sqlplus.exe`.

It is built for learning SQL: explore tables, practise queries the way you would
in SQL*Plus, and read plain-English explanations when something goes wrong.

Status: **v1 in development.** See [Testing status](#testing-status) for what has
and has not been verified.

> **Warning:** run with no arguments, oracli logs in **as SYSDBA** using your operating-system
> account, when that account is allowed to. SYSDBA can change or drop anything. Use it only
> on a throwaway practice database. Otherwise start with `oracli /nolog` or
> `oracli user@dsn`.

## Install

Latest release:

```powershell
python -m pip install https://github.com/Ruthvik-Anne/oracli/releases/download/v0.1.0/oracli-0.1.0-py3-none-any.whl
```

From a clone of this repository:

Requires Python 3.11 or newer.

```powershell
python -m pip install .
oracli --version
```

For development (editable install plus tests):

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -e ".[dev]"
.venv\Scripts\python.exe -m pytest -q
```

Dependencies: `oracledb` (python-oracledb, thin mode by default),
`prompt-toolkit`, and `Pygments`.

## Starting oracli

```text
oracli                          connect as SYSDBA with OS authentication (automatic)
oracli /nolog                   start disconnected; CONNECT later
oracli scott/tiger@XE           connect at startup (thin mode)
oracli scott@XE                 prompts for the password
oracli / as sysdba              OS authentication (needs Thick mode, see below)
oracli /nolog                   start without connecting
oracli -u scott -p tiger -d XE  same as scott/tiger@XE
oracli --script run.sql scott/tiger@XE   run a script headlessly and exit
```

Logon forms accepted by the positional argument, `--connect`, and `CONNECT`:

| Form | Meaning |
| --- | --- |
| `user/password@dsn` | password logon |
| `user@dsn` | prompts for the password |
| `user` | prompts for the password, no DSN |
| `/` or `/@dsn` | external (OS) authentication |
| `... AS SYSDBA` / `AS SYSOPER` | privileged logon |
| `/nolog` | no connection |

Quote a password that contains special characters, for example `scott/'p@ss'@XE`.

### Command-line options

| Option | Purpose |
| --- | --- |
| `-u`, `-p`, `-d` | user, password, DSN (cannot be combined with a logon string) |
| `-s FILE`, `--script FILE` | run a script non-interactively; exit code comes from `EXIT n` (or `WHENEVER`) |
| `--thick` | enable python-oracledb Thick mode before connecting |
| `--lib-dir DIR` | Oracle Client library directory (implies `--thick`) |
| `--no-autocomplete` | start with inline completion off |
| `--no-autocorrect` | start with typo correction and autocapitalize off |
| `--no-guidance` | hide plain-English error guidance (unknown errors are still recorded) |
| `-V`, `--version` | print the version |

Interactive mode needs a real terminal. Without one, oracli exits with code 2 and
suggests `--script`.

### Thick mode

Thin mode covers ordinary password logons. OS authentication (`/`) and
`AS SYSDBA`/`AS SYSOPER` need Thick mode and Oracle Client libraries. oracli
looks for them in `ORACLI_ORACLE_LIB_DIR` first, then `ORACLE_HOME` (using its
`bin` subfolder when present). Use `--lib-dir` to point elsewhere.

## Colors

oracli asks the terminal for its background color and picks each color to reach a
WCAG contrast ratio of at least 4.5:1 against it, on light or dark themes. If the
terminal does not answer, set it yourself:

```powershell
$env:ORACLI_BACKGROUND = "light"    # or "dark", or a value such as "#fdf6e3"
```

The legacy 16-color console rounds colors, so contrast is not guaranteed there. A
theme changed while oracli is running takes effect on the next start.

## Editor keys

| Key | Action |
| --- | --- |
| Enter | run the statement; accepts the highlighted completion while the menu is open |
| Shift+Enter | newline inside the statement |
| F5 / Ctrl+J | run the statement (fallback when a terminal captures Enter) |
| F3 | recall the last executed SQL/PL/SQL statement |
| Up / Down | move inside a multiline statement first; at the edges, browse whole-statement history |
| Tab / Shift+Tab | open and cycle the completion dropdown |
| Backspace | right after a typo correction: undo it |
| Ctrl+Space | open the completion list, showing what you can type at this point |
| Esc | close the dropdown or cancel a prompt |
| PgUp / PgDn | scroll back through the output (the prompt is hidden while you read history) |
| Ctrl+Home / Ctrl+End | jump to the start or end; Ctrl+End, typing, Enter or Up/Down bring the prompt back |
| Ctrl+L / `clear` | clear the screen and show the banner again (history is kept) |
| Ctrl+C | cancel a running query; when idle, clear the editor |
| Ctrl+D | quit when the editor is empty |
| Mouse wheel | scroll back through the output |
| Drag with the mouse | select text; it is copied when you release |
| Right click | paste at the cursor (nothing is run or auto-corrected) |

Type `$HELP KEYS` in oracli for the same list.

### Completion, typo correction, and autocapitalize

- The dropdown offers SQL and PL/SQL keywords, data types, built-in functions,
  and the tables, views, synonyms, and columns in your own schema (read from
  `USER_*` dictionary views when you connect). A table's columns are read the first
  time you use that table, so large schemas open quickly.
- Pressing Space after a word capitalizes SQL keywords (`select` becomes
  `SELECT`) and corrects close misspellings such as `slect` or `form` (in SQL
  context). Text inside strings, comments, quoted identifiers, and after `.`,
  `&`, or `:` is left alone.
- `$SET AUTOCORRECT OFF` and `$SET AUTOCOMPLETE OFF` turn these features off
  (`ON` turns them back on).

## oracli commands (`$`)

Plain SQL and PL/SQL are typed as they are. Commands that belong to oracli itself
start with `$`. SQL*Plus commands keep their normal spelling, so scripts written for
SQL*Plus still run unchanged.

| Command | Purpose |
| --- | --- |
| `$SET AUTOCORRECT ON\|OFF` | typo correction and autocapitalize while typing |
| `$SET AUTOCOMPLETE ON\|OFF` | the inline completion dropdown |
| `$HELP KEYS` | editor keys |
| `$HELP PENDING` | unknown Oracle errors waiting for enrichment |
| `$report` | the last error explanation was wrong |

The same `$` rule applies inside `--script` and `@` files. A plain `SET AUTOCORRECT`
is reported as an unknown SQL*Plus option and points you to the `$` form.

## How suggestions are ranked

A small local model ranks completions and decides typo corrections. It combines
word-sequence statistics (Kneser-Ney), where you are in the statement, a small SQL
grammar (what can legally come next), column data types, and your own schema. After
`sal >` numeric columns come first, and the dropdown shows each column's type. It ships with weights trained on example SQL and keeps counting the words in
statements you run, stored in `model.db`. Nothing leaves your machine.

It also learns from you: the suggestion you pick, the word you type instead, closing the
list with Esc, and corrections you keep or undo. **Press Backspace right after a
correction to undo it**; that word is not corrected again. This is online preference
learning inspired by RLHF, on a few dozen weights. `model.db` keeps an event log with
the SQL text involved (`CONNECT` passwords masked); delete the file to reset.

On 992 generated typos in statements it was not trained on, it fixed 85%, chose the
wrong word for 0.3%, and left 15% alone. These are generated typos, not real ones.

## Ending statements

SQL typed at the prompt must end with `;` or with `/` on its own line, otherwise nothing
runs and oracli says so. A PL/SQL block may simply end with `END;`. Commands such as
`SET`, `DESC` and `EXIT` need no terminator. SQL*Plus would wait on a continuation line
instead; in oracli, use Shift+Enter for a new line and Up to get a rejected entry back.

## SQL*Plus commands supported

`SET`, `SHOW`, `DEFINE`, `UNDEFINE`, `ACCEPT`, `PROMPT`, `SPOOL`, `WHENEVER
SQLERROR` / `WHENEVER OSERROR`, `DESC[RIBE]`, `CONNECT`, `DISCONNECT`,
`EXECUTE`/`EXEC`, `START`, `@`, `@@`, `HELP`, `EXIT`/`QUIT`.

Anything else is reported as not supported in oracli v1 rather than guessed at.
Commands such as `COLUMN`, `BREAK`, `TTITLE`, `HOST`, and `SAVE` are not
implemented yet.

`SUBSTITUTION`: `&name` prompts when undefined; `&&name` also remembers the
answer. `DEFINE name = value` defines a variable and quoted values may contain
spaces. Use `ACCEPT ... HIDE` for passwords, which masks typed input.

### SET options

`SERVEROUTPUT`, `FEEDBACK ON|OFF|n`, `HEADING`, `PAGESIZE n`, `LINESIZE n`,
`TIMING`, `VERIFY`, `DEFINE ON|OFF|<char>`, `ESCAPE`, `TERMOUT`, `TRIMOUT`,
`TRIMSPOOL`, `WRAP`, `SQLBLANKLINES`, `NULL '<text>'`, `AUTOCOMMIT ON|OFF|IMMEDIATE`,
plus oracli's own `$SET AUTOCORRECT` and `$SET AUTOCOMPLETE` (see above). `SHOW <option>` and `SHOW ALL`
display current values.

## Errors and guidance

- **Bundled catalog.** A read-only SQLite FTS5 catalog ships inside the package. It
  covers curated `ORA-`, `PLS-`, `TNS-`, and `SP2-` entries with plain-English
  explanations and links to the Oracle documentation. Use `HELP ORA-00942` for the
  full guidance, or `HELP <keyword>` to search.
- **Unknown errors.** An ORA error without a curated entry is recorded in a local,
  writable SQLite store (`~/.oracli/encountered_errors.db`) for later enrichment.
  `$HELP PENDING` lists these. Hiding guidance with `--no-guidance` still records
  them.
- **Enrichment.** Export pending entries with `EncounteredErrorStore.export_json()`
  and import enhancements with `import_file()`. There is no CLI for this in v1.
- **Your statement.** For common errors oracli first says what is probably wrong in
  *your* statement (misspelled table or column, missing quotes, `LIMIT`, stray comma,
  missing `GROUP BY`). These are rules and can be wrong.
- **Reporting.** `$report` records the latest error explanation as wrong. It is ranked
  lower next time and hidden after three reports.
- **Scripts.** Guidance never goes into `SPOOL` files.

## Files oracli writes

| Path | Contents | Override |
| --- | --- | --- |
| `~/.oracli/history.db` | statement history (passwords in `CONNECT` lines are masked) | `ORACLI_HISTORY_DB` |
| `~/.oracli/encountered_errors.db` | unknown ORA errors awaiting enrichment | `ORACLI_ERRORS_DB` |
| `~/.oracli/model.db` | word statistics learned from the statements you run | `ORACLI_MODEL_DB` |

The error catalog is read-only package data. oracli never writes to the Oracle
database on its own: no DDL or DML is run except the statements you type.

## Differences from SQL*Plus

These are deliberate and documented so nothing surprises a SQL*Plus user:

- **Autocommit is OFF by default.** Uncommitted work is rolled back when you exit
  (`EXIT COMMIT` commits first). `AUTOCOMMIT ON` changes this.
- **Feedback starts at one row** (`FEEDBACK 1`), not SQL*Plus's six.
- **`VERIFY` is off** by default.
- **`LINESIZE 0`** means table output is not wrapped at an arbitrary width; the
  output wraps to the window width and scrolls.
- **History is stored** in `~/.oracli/history.db`, with `CONNECT` passwords masked.
- **Full-screen interface that reads like a terminal.** Output flows from the top and the
  `SQL>` prompt sits directly under the last line. When output fills the screen the
  prompt stays at the bottom and older output scrolls away above it. There is no status
  bar, side pane or tab. The prompt is hidden while a statement runs and returns under
  the result.

## Testing status

Automated tests: `python -m pytest -q` (358 tests). They cover the parser, engine,
renderer, history, error help, completion and correction, the full-screen app driven
through simulated input, the command line, and the connection layer using fakes.

Checked against a local Oracle 21c XE as SYSDBA, read-only: connecting, queries, `DESC`,
script runs with `SPOOL`, error explanations, and schema loading. The installed wheel was
started in a real Windows console, where mouse events (injected, not from a physical
mouse) copied and pasted.

Not yet verified:

- Hands-on use: Shift+Enter, Ctrl+Space, function keys, a physical mouse, resizing.
- A light terminal theme, and the legacy 16-color console.
- A normal (non-SYS) database account, and DML or DDL against a live database.
- Python 3.11 (declared minimum; only 3.12 was tested), Linux and macOS.

## Project layout

```text
src/oracli/
  cli.py            command line, logon parsing, --script
  tui.py            full-screen prompt_toolkit application
  engine.py         statement execution, commands, guidance hookup
  db.py             python-oracledb wrapper (thin/thick, connect, execute)
  sql_script.py     SQL*Plus script splitting and @ / START
  settings.py       SET / SHOW options
  render.py         SQL*Plus-style tables and feedback
  completion.py     completion sources
  corrector.py      typo correction and autocapitalize
  model.py          small local SQL model used for ranking
  error_catalog.py  bundled read-only error catalog (SQLite FTS5)
  encountered_errors.py  local store for unknown errors
  history.py        statement history (SQLite)
  knowledge.py      error advisor (catalog first, then local)
  error_guidance.py  guidance text rendering
tests/              pytest suite
```
