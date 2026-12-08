# agent-pulse

**Mission control & safe time-machine for local AI coding agents.**

[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Textual](https://img.shields.io/badge/TUI-Textual-5A56E0)](https://textual.textualize.io/)
[![MIT License](https://img.shields.io/badge/license-MIT-22c55e.svg)](LICENSE)
[![Release](https://img.shields.io/github/v/release/ASCTeam-prog/agent-pulse?sort=semver)](https://github.com/ASCTeam-prog/agent-pulse/releases/latest)
[![CI](https://github.com/ASCTeam-prog/agent-pulse/actions/workflows/ci.yml/badge.svg)](https://github.com/ASCTeam-prog/agent-pulse/actions/workflows/ci.yml)

`agent-pulse` is a compact terminal UI for watching an AI coding agent work and undoing the
turns that went sideways. Sessions on the left, the turn-by-turn timeline in the middle, live
telemetry and file changes on the right. When something breaks, **Safe Rollback** restores
selected files from OpenCode's snapshot store — with a byte-level drift check and a mandatory
backup before anything on disk is touched.

```
◆ AGENT PULSE   demo / Fix flaky auth test                                       DEMO
┌─ SESSIONS · 2 ───────────┐ ┌─ TIMELINE · T03/4 ─────────┐ ┌─ TELEMETRY ───────────┐
│                          │ │ ▼ ✓ T03  Patching the ...  │ │ SOURCE                │
│ ● LIVE  0s               │ │   ├── ✓ THINK  Patching... │ │ source    DEMO        │
│ Fix flaky auth test      │ │   ├── ✓ EDIT   src/auth... │ │ status    ● LIVE      │
│ aurora  103.4k tok       │ │   └── ✖ BASH   pytest ...  │ │ updated   0s ago      │
│                          │ │ ▶ ✓ T04  Adding a bound... │ │ ...                   │
│ ◐ IDLE  0s               │ │                            │ │ FILES                 │
│ Refactor CLI ...         │ │                            │ │ M src/auth/session.py │
│                          │ │                            │ │                       │
└──────────────────────────┘ └────────────────────────────┘ └───────────────────────┘
 j/k sessions  h/l turns  enter detail  d diff  r rollback  tab focus  q quit
```

## Features

- **Live mission control** — auto-refreshing session cards, turn timelines, token usage, cost,
  model names, tool calls, errors, and file changes.
- **Safe Rollback** — restore or delete selected files from a single turn using OpenCode's
  shadow-git snapshots. Drift is detected byte-for-byte and the current file is backed up first.
- **Streaming demo** — a realistic four-turn agent session with partial output, a failing test,
  and a follow-up fix. Runs without touching disk; `--speed` makes it faster or slower.
- **OpenCode native** — reads the current SQLite v2 schema and legacy v1 tables directly, with
  no OpenCode server, export step, or write access to the database.
- **Auto demo fallback** — if no local OpenCode data is available, the demo starts with a notice.
  `--source opencode` opts out and shows an explicit empty state instead.
- **Read-only monitoring** — the SQLite database is opened with `mode=ro` and
  `PRAGMA query_only=ON`; snapshot repositories are only read.
- **Cross-platform** — Windows, macOS, and Linux, including standalone release binaries.

## Quickstart

Requires **Python 3.11+**. Safe Rollback also needs `git` on `PATH`. The package is not on PyPI
yet; install it from this repository.

### Demo with `uvx` (no checkout)

```bash
uvx --from git+https://github.com/ASCTeam-prog/agent-pulse.git agent-pulse --demo
```

### From a checkout with `uv`

```bash
git clone https://github.com/ASCTeam-prog/agent-pulse.git
cd agent-pulse
uv run agent-pulse --demo
```

`uv run` creates the environment and installs the project automatically.

### Install with `pipx`

```bash
pipx install git+https://github.com/ASCTeam-prog/agent-pulse.git
agent-pulse --demo
```

### Live OpenCode sessions

Start an OpenCode session first, then run:

```bash
agent-pulse                 # auto-discover OpenCode; fall back to the demo
agent-pulse --source opencode   # OpenCode only; show an empty state when unavailable
```

By default, `agent-pulse` looks for OpenCode data in this order:

1. `$OPENCODE_DATA_DIR`
2. `$XDG_DATA_HOME/opencode`
3. `~/.local/share/opencode`
4. macOS: `~/Library/Application Support/opencode`
5. Windows: `%LOCALAPPDATA%\opencode`, then `%APPDATA%\opencode`

Use `--db PATH` to point at a specific OpenCode SQLite database. The snapshot store is expected
at `<db-parent>/snapshot`.

### Standalone binaries

Every tagged release includes:

| Platform | Artifact |
| --- | --- |
| Linux x86_64 | `agent-pulse-linux-x86_64` |
| macOS arm64 | `agent-pulse-macos-arm64` |
| Windows x86_64 | `agent-pulse-windows-x86_64.exe` |

Download them from [Releases](https://github.com/ASCTeam-prog/agent-pulse/releases/latest).

```bash
chmod +x agent-pulse-linux-x86_64
./agent-pulse-linux-x86_64 --demo
```

## Keybindings

| Key | Action |
| --- | --- |
| `j` / `k` | Next / previous session |
| `h` / `l` | Previous / next turn |
| `↑` / `↓` | Move the focused list or tree cursor |
| `Tab` / `Shift+Tab` | Move focus between panes |
| `Space` | Expand or collapse a turn in the timeline |
| `Enter` | Open the selected turn (or step) detail |
| `d` | Show the diff for the selected turn |
| `r` | Open Safe Rollback for the selected turn |
| `Esc` / `q` | Close a dialog. Outside dialogs, `q` quits. |

In the rollback dialog, `Space` toggles a file, `a` applies the selected files, and `Esc` cancels.

## How Safe Rollback Works

OpenCode records a pair of git **tree** objects for many turns in a shadow repository:
`before` immediately before the turn and `after` immediately after it. `agent-pulse` reads those
trees directly. It never runs `git checkout`, `git reset`, or any command that mutates your
worktree.

```
OpenCode shadow repo
  before tree ──┐
                ├── changed files ──→ preview ──→ select ──→ drift check ──→ backup ──→ restore
  after tree  ──┘                                                       │
                                                                  blocked if bytes differ
```

When you press `r`:

1. **Read the turn** — changed files are computed with a read-only `git diff` between the two
   snapshot trees.
2. **Check for drift** — each selected file is compared byte-for-byte with the `after` tree. If it
   changed after the turn, or a file appeared where none should exist, the file is marked
   **drifted** and cannot be applied.
3. **Back up** — the current file is copied into a timestamped directory with a `manifest.json`
   describing the session, turn, worktree, actions, and hashes.
4. **Apply atomically** — selected files are restored from the `before` tree, or deleted if the
   turn created them, using a temporary file and an atomic replace. Symlinks and paths outside
   the project worktree are refused.

Backups live in the platform data directory:

| Platform | Default backup directory |
| --- | --- |
| Windows | `%LOCALAPPDATA%\agent-pulse\backups` |
| macOS | `~/Library/Application Support/agent-pulse/backups` |
| Linux | `$XDG_DATA_HOME/agent-pulse/backups` or `~/.local/share/agent-pulse/backups` |

Set `AGENT_PULSE_DATA_DIR` to override the root; backups go to `<root>/backups`. Backups are not
pruned automatically in this MVP.

If `git` is unavailable, the turn has no snapshot pair, or no snapshot store is found, the
rollback dialog explains why and nothing on disk is touched.

## Architecture

```
src/agent_pulse/
  cli.py        Typer entry point, source selection, demo fallback, safe-rollback setup
  app.py        Textual app: three panes, timeline tree, telemetry, detail/diff/rollback dialogs
  app.tcss      Textual stylesheet
  models.py     Shared dataclasses and enums (Session, Turn, AgentStep, Usage, FileChange, ...)
  sources.py    Source protocol, OpenCode SQLite v2/v1 parser, streaming DemoSource
  rollback.py   Safe Rollback planning, drift checks, backups, atomic writes
packaging/
  agent_pulse_entry.py   PyInstaller entry point for standalone binaries
tests/
  test_sources.py        Demo contract and read-only real-OpenCode tests
  test_rollback.py       Synthetic shadow-git rollback, drift, and path-safety tests
  test_cli.py            Source selection, auto fallback, explicit empty state
.github/workflows/
  ci.yml        Lint + test matrix: Windows, macOS, Linux × Python 3.11–3.13
  release.yml   Wheel/sdist + PyInstaller binaries attached to every v* tag
docs/
  demo.tape     VHS recording script for a local demo GIF
```

Data flows through one small interface:

```
OpenCode SQLite ──┐
                  ├── Source protocol ──→ Session / Turn / AgentStep ──→ Textual UI
DemoSource ───────┘                                      │
                                                         └──→ RollbackService ──→ shadow-git trees
```

Runtime dependencies are limited to `textual`, `rich`, `typer`, and the Python standard library.
`Source` is the extension point for new agent adapters.

## Supported Sources and Roadmap

| Source | Status | Notes |
| --- | --- | --- |
| OpenCode SQLite v2 | Shipped | `session_v2`, `session_message`, `session_part` |
| OpenCode legacy v1 | Shipped | `session`, `message`, `part` tables |
| Built-in demo | Shipped | Deterministic synthetic session with streaming output |
| Claude Code | Next (P1) | Adapter planned behind the `Source` protocol |
| Cursor | Planned (P2) | Adapter planned behind the `Source` protocol |

Planned after the adapters:

- line-level/hunk-level rollback in addition to file-level restore
- session search and filtering
- richer subagent and task-tree views
- configurable retention for Safe Rollback backups

## Development

```bash
uv sync --group dev
uv run pytest
uv run ruff check src tests
uv run agent-pulse --demo
uv build
```

The real-OpenCode tests are read-only and skip cleanly when no local database is installed. They
assert structure only; session titles and message content are never printed. Rollback tests build
throwaway git repositories under the pytest temporary directory.

To build a standalone binary locally:

```bash
uv sync --group build
uv run pyinstaller --noconfirm --clean --onefile --name agent-pulse \
  --collect-all textual --collect-all rich --collect-data agent_pulse \
  packaging/agent_pulse_entry.py
```

The VHS tape at `docs/demo.tape` can be recorded locally with
[VHS](https://github.com/charmbracelet/vhs); no GIF is committed to the repository yet.

## Limitations

- This is the **P0 release**: OpenCode and the demo only. Claude Code and Cursor are next.
- Rollback is file-level, not line-level. Select the files you want to restore.
- Only turns with resolvable OpenCode snapshot pairs can be rolled back.
- Live mode polls the SQLite database; it does not subscribe to agent events.
- Backups are never deleted automatically. Add your own retention policy if needed.
- Safe Rollback is a convenience, not a replacement for version control. Keep your worktree in
  git as the final safety net.

## License

MIT. See [LICENSE](LICENSE).
