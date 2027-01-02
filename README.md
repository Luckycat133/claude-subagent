# claude-subagent

[![PyPI](https://img.shields.io/pypi/v/claude-subagent.svg)](https://pypi.org/project/claude-subagent/)
[![PyPI Downloads](https://img.shields.io/pypi/dm/claude-subagent.svg)](https://pypistats.org/packages/claude-subagent)
[![CI](https://github.com/Luckycat133/claude-subagent/actions/workflows/ci.yml/badge.svg)](https://github.com/Luckycat133/claude-subagent/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](https://github.com/Luckycat133/claude-subagent/blob/main/LICENSE)
[![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-blue.svg)](https://github.com/Luckycat133/claude-subagent/blob/main/pyproject.toml)
[![Zero Dependencies](https://img.shields.io/badge/dependencies-stdlib%20only-brightgreen.svg)](https://github.com/Luckycat133/claude-subagent/blob/main/pyproject.toml)

English | [简体中文](https://github.com/Luckycat133/claude-subagent/blob/main/README.zh-CN.md) | [llms.txt](https://github.com/Luckycat133/claude-subagent/blob/main/llms.txt)

**`claude-subagent` is a Python 3.9+ stdlib-only CLI and universal Agent Skill (`Skill + CLI`) that turns Claude Code into a persistent, worktree-isolated, context-shielding subagent pool for external AI coding agents and terminal orchestrators.**

Works standalone with **native Claude Code** (`claude` in `PATH`)—no extra routing tool required. Optionally pairs with [`crouter`](https://github.com/Luckycat133/crouter) (`--once`) for multi-provider, local Ollama, or free-tier model routing.

Built for **Antigravity**, **Codex**, **Cursor**, **Windsurf**, **Gemini CLI**, **OpenClaw**, and **Cline** with **zero permanent MCP server overhead** and **zero third-party Python dependencies**. (Claude Code already has built-in `Agent` subagents, so the Skill targets external orchestrators.)

![claude-subagent v0.9.0 parallel worktree team demo](https://raw.githubusercontent.com/Luckycat133/claude-subagent/main/docs/assets/demo.gif)

![claude-subagent v0.10.0 local Web Collaboration Kanban Board](https://raw.githubusercontent.com/Luckycat133/claude-subagent/main/docs/assets/team-kanban-ui.png)

```text
          +--------------------------------------------------+
          |         Any Orchestrator Agent / Developer       |
          |  - Checks persisted config & usage policy        |
          |  - Plans minimal team (2-4 workers) & scopes     |
          |  - Dispatches outcome briefs via `claude-subagent`|
          |  - Reviews report + actual `git diff`            |
          +-------------------------+------------------------+
                                    |
        Persistent default route    | Structured report, telemetry,
        + `--title` + `-w <branch>` | run-delta Git diff & `#1` ID
                                    v
          +--------------------------------------------------+
          |        Headless Claude Code Worker Pool          |
          |  - Native `claude` OR `crouter --once`           |
          |  - Isolated process group (clean killpg exit)    |
          |  - Optional git worktree (`-w`) isolation        |
          |  - Numbered multi-turn sessions (`#1`, `#2`)     |
          +--------------------------------------------------+
```

## Key Features

- **Fast, zero-dependency, native Claude Code out of the box**: ~45 ms cold CLI startup, zero daemon, zero third-party dependencies. Spawn with `claude-subagent "do X"`, `claude-subagent -C /repo -R "..."`, or `claude-subagent -w "..."` (or piped `stdin`). Inherits your interactive Claude Code MCP servers, Chrome setting, `CLAUDE.md`, plugins, LSPs, auto-memory, and effort by default—no extra flags required.
- **Two multi-agent orchestration modes**:
  - **Native Claude Lead (`--agents`)**: Hand a multi-part goal to one Claude Code session with typed subagent definitions (`--agents <json-or-file>`) and automatic `--forward-subagent-text` progress streaming, letting Claude Code coordinate internal `Task`/`SendMessage`/`EnterWorktree`/`Workflow` workers natively.
  - **Controlled Multi-Session Team (`claude-subagent team ...`)**: End-to-end parallel worktree control plane (`init`, `up`, `spawn -w --bg`, `send`, `watch`, `logs`, `status`, `board`, `post`, `wait`, `check`, `diff`, `merge`, `stop`, `close`, `list`) with 1-command JSON spec fan-out (`team up --watch`), auto-named worktree branches (`<team>-<member>`), mixed models/providers, integration contract audit (`--owns`, `--protect`, overlap detection), conflict-preflight dry-run (`team merge --dry-run`), audited `--auto-commit` serial merging, and zero-trace `--cleanup` teardown.
- **Zero-dependency human monitoring UIs (`tui` & `webui`)**: Run `claude-subagent tui` for an interactive terminal UI (`j`/`k`/`l`/`d`/`c`/`r`/`q` hotkeys, progress bar, CJK-aligned borders, live contract badge) or `claude-subagent webui` (alias `claude-subagent dashboard`) for a localhost-only (`127.0.0.1`) dark-glass Web UI showing teams and Live Workers across workspaces.
- **Zero-dependency shell tab completion**: `claude-subagent completion bash|zsh|fish` generates instant completions for all top-level verbs, `team` subcommands, and flags.
- **Target-workspace session binding (IDE-agnostic)**: Numbered sessions (`#1`, `#2`, `-c`, `send`, `fork`, `ps`, `show`, `stop`, `rm`) bind strictly to the target directory (`-C` / `--cwd` / `--workspace`) canonicalized via `realpath`. Works identically across every IDE without host-specific adapters (`ps --all` lists across workspaces; `ps --native` also queries `claude agents --json`).
- **Native-style worker verbs & observability**: `send <id> "msg"`, `fork <id> "msg"`, `ps [--all] [--status S] [--limit N] [--sort recent|id] [--prune]`, `sessions prune [--all]`, `show <id>`, `stop <id>`, `rm <id>`, `models`, `doctor --json`, and structured `--json` output backed by real-time `stream-json` `stderr` progress.
- **Flexible model selection with preserved default**: Keeps your persisted default route while supporting one-shot `-m <model>` overrides (`sonnet`/`opus`/`haiku`/`fable`/`claude-*` auto-route to native `claude`; other model IDs inherit your saved provider), `--provider <p>`, and `--fallback-model`.
- **Native Claude Code transcript persistence**: Passes pre-assigned `--session-id` by default (skip with `--ephemeral` / `--no-session-persistence`) so native Claude Code JSONL transcripts and crash/timeout telemetry recovery work out of the box.
- **Git worktree isolation**: `-w` / `--worktree [name]` isolates parallel edits on a worktree branch, preserves `worktree_path` across `send`/`-r` resumes, and inspects run-delta git changes.
- **Atomic active-round admission & process-group teardown**: Concurrent resume/continue (`send`, `-r`, `-c`) of an active or starting round is atomically rejected before launching a second worker while preserving the live owner; `stop` and `rm` escalate `SIGINT -> SIGTERM -> SIGKILL` across the full process group and confirm exit before reporting success.
- **Mandatory first-run setup & zero idle token tax**: Discovers `claude` and optional `crouter` providers once (`~/.config/claude-subagent/config.json`), merges partial `setup` updates safely, and keeps `crouter` calls scoped with `--once` so global `crouter use` defaults stay untouched.

## Installation

### 1. Install the Universal Agent Skill

```bash
npx skills add Luckycat133/claude-subagent
```

Or clone and install CLI + detected skill directories + starter agents together:

```bash
git clone https://github.com/Luckycat133/claude-subagent.git
cd claude-subagent
./install.sh --all
```

Pass `--skill-dir DIR` to install into `DIR/claude-subagent`. Updates stage the complete Skill before replacing an existing installation; pointing at the checkout's own Skill is safe.

### 2. Install the CLI

```bash
# uv tool (recommended, from PyPI):
uv tool install claude-subagent

# or run one-off without installing:
uvx claude-subagent --version

# or pip:
pip install claude-subagent

# or local symlink from a cloned repo:
./install.sh
```

### Prerequisites

- Python **3.9+** (standard library only)
- [Claude Code CLI](https://code.claude.com/) (`claude` in `$PATH` or `~/.local/bin/claude`)
- **Optional (for multi-provider / local / free-tier routing)**: [`crouter`](https://github.com/Luckycat133/crouter)

## Quick Start

### Step 1 — First-Run Discovery & Setup (Required Once)

```bash
# Discover installed Claude CLI & optional crouter providers/models:
claude-subagent setup --discover

# Interactive terminal wizard:
claude-subagent setup

# Or non-interactive setup:
# Option A: Native Claude Code directly (no crouter needed):
claude-subagent setup --backend native --provider claude --delegation-mode proactive

# Option B: Paired with crouter:
claude-subagent setup \
  --backend crouter \
  --provider openrouter \
  --model nvidia/nemotron-3.5-super-vl:free \
  --delegation-mode proactive \
  --usage-policy "Use proactively; remind me when special boundaries apply."
```

### Step 2 — Run, Resume & Review

```bash
# Inspect health, available routes & workspace sessions:
claude-subagent doctor --json
claude-subagent models

# Minimal spawn, target-workspace read-only scout, and one-shot model override:
claude-subagent "Fix the off-by-one bug in parser.py and run pytest -q."
claude-subagent -C /path/to/repo --readonly "Audit src/auth/ for missing token checks."
claude-subagent -m sonnet "Review this critical concurrency fix."

# Scoped coding worker in an isolated git worktree:
claude-subagent -w "Refactor auth 401 errors in src/auth/ and run pytest tests/test_auth_errors.py -q."

# Native Claude Lead (one session manages typed internal subagents with live [subagent] progress):
claude-subagent -C /path/to/repo \
  --agents '{"scout":{"description":"Maps code","prompt":"Read-only scout"},"reviewer":{"description":"Audits diffs","prompt":"Independent reviewer"}}' \
  "Map auth entrypoints with scout, fix expired-token handling with tests, and have reviewer audit the diff."

# Controlled multi-session team (1-command `team up --watch`, contract audit, diff, audited auto-commit merge & cleanup):
claude-subagent team up - -C /path/to/repo --watch <<'EOF'
{
  "name": "auth-fix",
  "goal": "Fix 401 & docs",
  "protect": ["pyproject.toml"],
  "members": [
    {"name": "backend", "worktree": true, "owns": ["src/auth/", "tests/test_auth.py"], "prompt": "Fix 401 handler and run pytest tests/test_auth.py"},
    {"name": "docs", "worktree": true, "owns": ["docs/auth.md"], "prompt": "Update docs/auth.md error contract"}
  ]
}
EOF
claude-subagent tui                                    # interactive terminal UI (auto-selects active team)
claude-subagent webui                                  # local browser Web UI (alias: dashboard; 127.0.0.1)
claude-subagent team check auth-fix -C /path/to/repo && claude-subagent team diff auth-fix --stat -C /path/to/repo
claude-subagent team merge auth-fix --auto-commit --cleanup -C /path/to/repo
claude-subagent team close auth-fix -C /path/to/repo

# Optional shell tab completion:
source <(claude-subagent completion zsh)   # or bash / fish

# Inspect sessions, prune stale PIDs, follow up, fork, stop, or remove:
claude-subagent ps -C /path/to/repo --native --status running --limit 10 --sort recent
claude-subagent ps -C /path/to/repo --prune
claude-subagent sessions prune --all
claude-subagent show 1 -C /path/to/repo
claude-subagent send 1 -C /path/to/repo "Handle missing Authorization header and re-run pytest."
claude-subagent fork 1 -C /path/to/repo "Try alternative middleware design."
claude-subagent stop 1 -C /path/to/repo
claude-subagent rm 1 -C /path/to/repo
```

`stop` and `rm` report success only after process-group exit is confirmed; if a PID is unconfirmed or termination fails, they return a nonzero exit code (`ok:false` in `--json`) and preserve the session record. Inspect `show <id>` before retrying.

`clear` checks the entire workspace for pending launches before signalling workers. If any PID is unconfirmed, a process group survives, or the set of rounds changes during shutdown, no records are removed (nonzero exit; JSON: `ok:false`, `removed:0`). Some workers may already have stopped. Inspect `ps` before retrying.

## Quick Reference

| Command | Purpose | Key Flags |
|---|---|---|
| `claude-subagent [run] "<prompt>"` | Spawn worker or native Claude Lead in target workspace | `-C`, `-w [branch]`, `-R`/`--readonly`, `--role research\|review\|implement`, `--agents <json\|file>`, `--forward-subagent-text`, `-m`, `--provider`, `--json`, `-q` |
| `claude-subagent tui [team]` | Interactive terminal UI (TUI) for live teams | `-C`, `--once`, `--interval`, `--keep-open`, `--timeout` |
| `claude-subagent webui [team]` | Local browser Web UI (alias: `dashboard`; teams + Live Workers) | `-C`, `--port`, `--no-open` |
| `claude-subagent team <subcmd>` | Multi-session team control plane (`init`, `up`, `spawn`, `send`, `watch`, `logs`, `status`, `board`, `post`, `wait`, `check`, `diff`, `merge`, `stop`, `close`, `list`) | `-C`, `-w`, `--owns`, `--protect`, `--bg`, `--readonly`, `--watch`, `--once`, `--stat`, `--strategy`, `--dry-run`, `--auto-commit`, `--cleanup`, `--cleanup-worktrees`, `--force`, `--json` |
| `claude-subagent completion <shell>` | Generate shell tab completion (`bash`, `zsh`, `fish`) | — |
| `claude-subagent send <id> "<msg>"` | Resume numbered session `#id` (`reply`, `followup`, `resume`) | `-C`, `-m`, `--provider`, `--json`, `-q` |
| `claude-subagent fork <id> "<msg>"` | Branch session `#id` into a new numbered session | `-C`, `-w`, `-m`, `--json`, `-q` |
| `claude-subagent ps` | List workspace sessions (`list` alias) | `-C`, `--all`, `--native`, `--status running\|completed\|failed\|interrupted\|stopped`, `--limit N`, `--sort recent\|id`, `--prune`, `--json` |
| `claude-subagent show \| stop \| rm <id>` | Inspect, terminate process group, or remove (`close` alias) | `-C`, `--json` |
| `claude-subagent clear` | Clear all session records for a workspace | `-C`, `--json` |
| `claude-subagent sessions <action>` | Manage sessions (`list`, `show`, `stop`, `delete`, `clear`, `prune`) | `-C`, `--all`, `--status`, `--limit`, `--sort`, `--prune`, `--json` |
| `claude-subagent models` | List saved default, native aliases & `crouter` providers | `--json` |
| `claude-subagent doctor` | Read-only health check for config, binaries & sessions | `-C`, `--json` |
| `claude-subagent setup` | Discover routes & persist default config | `--discover`, `--backend`, `--provider`, `-m`, `--delegation-mode`, `--permission-mode`, `--usage-policy`, `--scenario`, `--claude-args`, `--replace`, `--json` |
| `claude-subagent config <action>` | Inspect or reset persisted config (`show`, `path`, `reset`) | — |

For all execution flags (`--agent`, `--effort`, `--json-schema`, `--fallback-model`, `--strict-mcp`, `--mcp-config`, `--chrome`, `--no-chrome`, `--bare`, `--ephemeral`, `--budget`, `--timeout`, `-- <extra args>`) and environment variables, see [Recipes & Flags](https://github.com/Luckycat133/claude-subagent/blob/main/skills/claude-subagent/references/recipes-and-flags.md).

## Project Layout (`Skill + CLI`)

| Path | Purpose |
|---|---|
| `src/claude_subagent/` | Python CLI, parser, subcommands, session registry, Git worktree inspection, and telemetry (stdlib only) |
| `src/claude_subagent/configuration.py` | Route configuration and executable discovery |
| `src/claude_subagent/sessions.py` | Workspace session registry, lifecycle transitions, and display |
| `src/claude_subagent/teams.py`, `team_store.py`, `team_audit.py`, `team_merge.py`, `team_up.py`, `team_watch.py`, `team_ui.py`, `team_worker.py`, `terminal_ui.py`, `completion.py` | Zero-dependency Team Control Plane & human monitoring UIs (storage, contract audit, worktree diff/auto-commit merge, 1-command `team up`, `tui`/`team watch`, `webui`/`dashboard`, worker lifecycle, TTY-safe styling & shell completion) |
| `src/claude_subagent/file_storage.py`, `process_control.py` | Shared atomic persistence, file locks, and process-group shutdown |
| `bin/claude-subagent` | Executable entrypoint |
| `skills/claude-subagent/SKILL.md` | Universal Agent Skill (team/swarm planning, strong-vs-weak prompting, consent-first model tiering) |
| `skills/claude-subagent/references/team-topologies.md` | Team/swarm topologies, strong vs. weak/local prompt templates & consent-first model tiering |
| `skills/claude-subagent/references/exception-handling.md` | Structured recovery playbook (active-round contention, timeouts, outages) |
| `skills/claude-subagent/references/recipes-and-flags.md` | Complete flag, setup, and environment reference |
| `agents/workflow-*.md` | Optional starter Claude Code roles (`workflow-researcher`, `workflow-implementer`, `workflow-reviewer`) |
| `tests/` | Deterministic offline unit & integration tests |

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```

## License

[MIT](https://github.com/Luckycat133/claude-subagent/blob/main/LICENSE)
