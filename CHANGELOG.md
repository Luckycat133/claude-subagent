# Changelog

All notable changes to `claude-subagent` are documented in this file.

## [0.11.1] - 2026-12-26

### Changed
- **Native-style delivery & progress headers (`telemetry.py`, `runner.py`)**: Lead delivery headlines and stderr start/finish lines with the natural-language task title instead of `Session #N`, and place the internal session reference quietly in a compact footer (`ref: #N (follow-up: \`claude-subagent send N\`)`) while keeping `--json`, `ps`, `show`, and `send` unchanged.

## [0.11.0] - 2026-12-26

### Changed
- **OpenClaw-style human interface commands (`tui` & `webui` / `dashboard`)**: Replaced the vague `ui` / `team ui` command with explicit zero-arg human-facing verbs: `claude-subagent tui` (interactive terminal UI with cross-workspace active-team auto-discovery) and `claude-subagent webui` (alias `claude-subagent dashboard`, zero-dep localhost Web UI showing teams + Live Workers across workspaces).
- **Lean, unbiased Agent Skill (`skills/claude-subagent/SKILL.md`)**: Removed human-only UI mentions (`tui`/`webui`/`watch`) and reactive overfitted rules from `SKILL.md`, and moved multi-line `team` recipes to `references/recipes-and-flags.md` so host agents stay biased toward the lightest mode that fits (direct work -> single subagent -> native Claude `--agents` lead -> optional `team`).

## [0.10.1] - 2026-12-26

### Added
- **Zero-argument top-level board launcher (`claude-subagent ui`)**: Run `claude-subagent ui` from any directory without specifying a team name or `-C`. Automatically discovers teams across workspaces (with strict 16-hex hash + realpath symlink containment) and includes a **Live Workers (All Runs)** view showing active and recent single-subagent / native Claude Lead runs alongside managed teams, plus a calm empty-state guide when idle.
- **Zero-argument `claude-subagent team watch`**: Making the team name optional auto-selects the active (or most recently updated) team in the workspace, or prints an actionable one-line hint when none exist.

### Changed
- **Autonomous coordinator UX in `SKILL.md`**: Removed emphasis on internal `Session #N` numbers in user-facing reports and clarified that the coordinator AI handles team creation, adjustment, and cleanup automatically while humans can simply run `claude-subagent ui` to watch live progress.

## [0.10.0] - 2026-12-26

### Added
- **Zero-dependency local Web Collaboration Kanban Board (`claude-subagent team ui [team] [-C dir] [--port 0] [--no-open]`)**: Pure Python 3.9+ stdlib `ThreadingHTTPServer` bound strictly to `127.0.0.1` with zero external CDN URLs, dark-glass 4-column Kanban (`Running`, `Done`, `Merged`, `Failed / Stopped`), live Integration Contract audit banner, click-to-inspect right drawer (`Report`, `Live Logs`, syntax-colored `Unified Diff`), interactive Shared Message Board (`@mention` pills + `Post as coordinator`), `Stop Member`, and persistent `Merge Dry-Run` status feedback.
- **Upgraded interactive terminal collaboration board (`claude-subagent team watch <team>`)**: Adaptive Unicode box-drawn multi-panel TUI with visual progress bar, live `AUDIT: CLEAN` / `VIOLATIONS` badge, cyan `@mention` highlighting, full East Asian / CJK display-width box alignment, and non-blocking TTY hotkeys (`j`/`k` select member, `l` logs drawer, `d` diffstat drawer, `c` contract details, `r` refresh, `q` quit) while preserving `TERM=dumb`, `--once`, and non-TTY safety.
- **Security & resilience hardening**: Per-launch `X-CS-Token` CSRF guard, strict `Host` (DNS-rebinding) and `Origin` allowlists (`403`), `Content-Length` / `Transfer-Encoding` framing guards (`400`/`413`), encoded-slash path rejection (`400`), zero `innerHTML` DOM rendering, socket timeouts, port-in-use `OSError` reporting, and `completion` support for `team ui`, `--port`, and `--no-open`.

## [0.9.0] - 2026-12-26

### Added
- **Single-command declarative team fan-out (`claude-subagent team up <spec.json|->`)**: Initialize a workspace team and spawn all teammates in parallel (`--bg`) from a JSON file, inline JSON object, or stdin (`-`), with upfront atomic preflight validation (rejecting invalid slugs, duplicates, bad effort levels, or incompatible `--watch --json` before mutating state), `--dry-run`, `--wait`, and `--watch`.
- **Zero-dependency live terminal dashboard (`claude-subagent team watch <team>`)**: Pure Python 3.9+ stdlib live dashboard refreshing member status, live activity parsed from worker log tails, elapsed timers, worktree branch labels, changed-file counts, and recent board posts—with TTY cursor restoration on `Ctrl+C`, `TERM=dumb` / non-TTY / `--once` single-frame fallback, and clean auto-exit once settled.
- **Audited auto-commit merge (`claude-subagent team merge --auto-commit`)**: Opt-in per-member auto-commit of dirty worktrees *after* `team check` passes (never committing protected or out-of-scope edits, and never mutating later members' worktrees if an earlier member conflicts), with accurate `--dry-run` previews (`wouldAutoCommit`).
- **Shell tab completion (`claude-subagent completion bash|zsh|fish`)**: Zero-dependency completion script generator covering all top-level commands, `team` subcommands, and key flags (verified with `bash -n` and `zsh -n`).
- **Forced teardown of dirty locked worktrees (`team close --cleanup-worktrees --force`)**: Explicitly unlocks and removes dirty worktrees when both `--cleanup-worktrees` and `--force` are passed, while preserving the safe dirty-worktree guard by default.
- **Refreshed 24s `v0.9.0` demo video & GIF**: Showcases `team up --watch`, live `team watch` dashboard, `team check` + `team diff --stat`, and `team merge --auto-commit --cleanup` from a real end-to-end run.

### Fixed
- Show expected `worktree-<team>-<member>` branch label in `team status` and `team watch` while a `-w` teammate is still running (instead of `shared`).
- Hardened git inspection for unborn repos & richer telemetry hints (merged via PR `#3`).

## [0.8.0] - 2026-12-26

### Added
- **End-to-end worktree diff & serial merge (`team diff`, `team merge`)**:
  - `claude-subagent team diff <team> [member] [--stat] [--json]`: Read-only diffstat and unified diff inspection across active worktrees (including untracked file previews), auto-pruned worktree branches, and closed teams.
  - `claude-subagent team merge <team> [member] [--strategy merge|squash|ff-only] [--dry-run] [--cleanup] [--skip-check] [--json]`: Pre-flight guarded serial branch integration (enforcing clean coordinator working tree while ignoring ephemeral `.claude/worktrees/`, clean member worktrees, `team check` contract audit gate, `git merge-tree` / `ff-only` divergence dry-run preflight, clean conflict abort leaving `HEAD` untouched, idempotent re-merge across `merge`/`squash`/`ff-only`, persisted merge metadata & board posts, and optional `--cleanup` unlocking/removing worktrees and deleting merged branches).
- **Predictable bare `-w` worktree naming in `team spawn`**: Passing bare `-w` now auto-names the teammate's worktree to `<team>-<member>` (`worktree-<team>-<member>`), avoiding random names and concurrent sibling collisions during parallel `--bg` fan-out.
- **TTY-aware semantic terminal styling (`terminal_ui.py`)**: Crisp status highlights in interactive terminals for `team` commands while respecting `NO_COLOR`, `FORCE_COLOR`, non-TTY pipes, and `--json`.
- **Animated workflow demo (`docs/assets/demo.gif`) & release MP4**: Real-output showcase of the 5-step parallel worktree lifecycle (~45 ms CLI cold start, `init` → `spawn -w --bg` → `wait` → `check` → `diff` → `merge --cleanup` → `close`).

### Changed
- **Removed refusal-overfitted no-op writer warnings**: Dropped `noOpWriters` / `[no files changed]` heuristics while retaining universal `lastReport` previews, `team logs`, and `team close --cleanup-worktrees`.
- **Reliable GitHub Actions CI matrix**: Consolidated `macos-latest` to Python `3.12` alongside full Ubuntu `3.9`–`3.13` coverage to avoid free-tier macOS runner queue timeouts.

## [0.7.1] - 2026-12-25

### Added
- **Direct teammate log & report inspection (`claude-subagent team logs <team> <member>`)**: Read-only subcommand (works on both active and closed teams) surfacing a teammate's persisted `lastReport`, session ID, and optional `--raw` / `--tail N` background worker log output (plus `--json`).
- **Safe locked-worktree teardown (`claude-subagent team close --cleanup-worktrees`)**: Opt-in cleanup that unlocks and removes clean member git worktrees (handling Claude Code's default `locked` worktrees cleanly) while preserving the dirty-worktree safety guard.
- **Instant visibility into silent no-op / refused workers**: Plain-text `team status`, `team wait`, and automatic `team board` completion posts now display a 1-line `lastReport` preview and a `[no files changed]` flag for non-readonly writers that exit `0` without changing any files; `team check` also reports `noOpWriters` in JSON and text warnings.

## [0.7.0] - 2026-12-25

### Added
- **Native Claude Code Lead orchestration (`--agents`, `--forward-subagent-text`, `ps --native`, startup diagnostics)**:
  - Added `--agents <json-or-file>` (with JSON object validation) so a single Claude Code coordinator can natively delegate to typed internal subagents via built-in `Task`, `SendMessage`, `ListAgents`, `EnterWorktree`, and `Workflow` tools.
  - Added `--forward-subagent-text` (auto-enabled in `stream-json` mode when `--agents` is set) and upgraded `StreamStateTracker` to surface nested `[subagent]` activity via `parent_tool_use_id` without polluting root turn counts or model tracking, plus richer tool hints for `SendMessage`, `EnterWorktree`/`ExitWorktree`, `ListAgents`, `TaskStop`, `Monitor`, `Workflow`, `ScheduleWakeup`, and `CronCreate`.
  - Added `ps --native` (`sessions list --native`) to query native `claude agents --json` sessions alongside workspace subagents with graceful degradation on older CLIs.
  - Added read-only `claudeStartup` diagnostics in `doctor` reporting active `SessionStart` hooks and enabled plugins loaded on `-p` runs.
- **Controlled Multi-Session Team Control Plane (`claude-subagent team ...`)**:
  - Pure Python 3.9+ stdlib, zero-daemon team coordination split into cohesive modules (`team_store.py`, `team_audit.py`, `team_worker.py`, `teams.py`) stored atomically per workspace (`team.json` + sequence-locked `board.jsonl`): `team init`, `spawn` (blocking or `--bg` parallel background with persisted `lastReport` & log output), `send` (preserving team boundaries & pinned route), `status` (lock-free fast-path live PID reconciliation), `board`, `post` (with `@mentions`), `wait` (member finish / `--any` / `--since` board wakeup / `--timeout`), `check` (Integration Contract Audit for `--protect` shared paths, per-member `--owns` boundaries, committed/uncommitted renames, auto-pruned worktree branches, and cross-member overlaps), `stop`, `close` (dirty worktree safety guard + `--force`), and `list`.
  - Hardened `_worker` spec containment (rejecting symlinks and paths outside `<teams_root>/.../runs/*.json`), prevented concurrent named `-w` worktree hijacking in `git_inspection.py`, ignored ephemeral `.claude/worktrees/` noise on non-worktree siblings, and fixed empty-field `IndexError` in `StreamStateTracker` for `SendMessage`/`Task` tool hints.
- **Upgraded peer-level Team Collaboration & Prompt Craft Skill (`SKILL.md` & `references/team-topologies.md`)**:
  - Teaches host agents an adaptive 4-level decision model (Direct -> Single Subagent -> Native Claude Lead -> Controlled Multi-Session Team), practical integration-contract collaboration, and research/community-backed prompt & messaging craft (anti-telephone-game verbatim constraints, artifact-based handoffs, compression-on-ascent, intentional cross-phase compaction, unanchored adversarial reviews, and real-artifact verification) without micromanaging capable models.

## [0.6.4] - 2026-12-20

### Changed
- **Generalize Agent Skill wording (`SKILL.md` & `references/team-topologies.md`)**: replaced incident-specific examples with concise, general principles—preserve native Claude Code defaults unless the task or user explicitly asks for overrides, and require consent before changing models, providers, or reasoning effort.

## [0.6.3] - 2026-12-20

### Changed
- **Hardened Agent Skill anti-self-sabotage guardrails (`SKILL.md` & `references/team-topologies.md`)**: explicitly forbids orchestrators from hobbling engineering workers with unrequested `--bare` (strips CC to 3 tools and drops MCPs/plugins/`CLAUDE.md`/memory), `--ephemeral` (breaks `send` continuity and omits usage transcripts), `--strict-mcp`/`--no-chrome`, unrequested `--effort` overrides (must inherit the route default like `medium` unless user consents), artificial `--timeout`/read-line micro-caps, or restrictive `--agent` stubs on open-ended engineering work.

## [0.6.2] - 2026-12-20

### Fixed
- **Concurrency-safe `reset_config()` & binary-file prompt resilience**: `reset_config()` now acquires the same exclusive config file lock as `save_config()` and handles concurrent removal cleanly; `_read_input_file()` catches `UnicodeDecodeError` so prompts matching binary filenames fall back safely to literal text.
- **Richer live stream progress for `Agent` / `Skill` / `WebFetch`**: `StreamStateTracker` now surfaces `subagent_type` / `description`, `skill`, and `url` hints in stderr progress lines.

### Changed
- **CI lint gate & docs parity**: added a `ruff check` lint job to GitHub Actions CI, cleaned all 5 Ruff lint warnings (including `TypeError` for invalid `claude_args` types), removed the stale hardcoded version badge in `README.md` / `README.zh-CN.md` in favor of the live PyPI badge, synced `llms.txt` to `v0.6.2`, and added the Python 3.14 Trove classifier.

## [0.6.1] - 2026-12-20

### Added
- **Generic persistent default `claude` args (`setup --claude-args`)**:
  - Keep pure native interactive Claude Code (`claudeArgs: []`) as the out-of-the-box default, while giving users one clean generic knob to customize or disable default Claude flags persistently (e.g., `claude-subagent setup --claude-args "--no-chrome --strict-mcp-config"`, or `""` to clear back to native defaults).
  - Supports single leading-dash values with space syntax (`--claude-args "--no-chrome"`), deduplicates and overrides conflicting flags cleanly when one-shot `--chrome`/`--no-chrome`/`--effort`/`--with-mcp` or `-- <extra>` args are passed, and keeps `--dry-run` / JSON metadata consistent with the effective command.

## [0.6.0] - 2026-12-20

### Changed
- **Native interactive Claude Code by default (zero extra setup flags)**:
  - `claude-subagent` now inherits your native Claude Code environment out of the box—no longer injecting `--strict-mcp-config` or `--no-chrome` by default, so your global/project MCP servers, Chrome setting, `CLAUDE.md`, plugins, LSPs, hooks, auto-memory, effort, and native `Agent` delegation all work identically to interactive `claude` with zero extra flags.
  - Removed redundant `setup` policy knobs (`--match-cc`, `--chrome-default`, `--effort`, `--strict-mcp-default`, `--with-mcp-default`) and dropped `strictMcp`/`chrome`/`effort` clutter from `config.json` and `doctor` output. Legacy `schemaVersion=1` configs with those keys still load cleanly.
  - Kept `--strict-mcp`, `--mcp-config`, `--chrome`, `--no-chrome`, `--effort`, and `--bare` strictly as optional one-shot overrides on individual runs (`--with-mcp` remains a hidden backwards-compatible no-op).

## [0.5.1] - 2026-12-20

### Fixed
- **Unborn-HEAD (`git init`) change & initial-commit reporting**: `capture_git_baseline()` now falls back to `git rev-parse --is-inside-work-tree` when `HEAD` is unborn (including through `runner.py`'s `head_fn=cli.get_git_head` path), and `get_git_changes()` computes initial-commit stats against the repo's own empty tree (`git hash-object -t tree <devnull>`) so SHA-1 and SHA-256 newly initialized repos both report untracked files, run-deltas, and initial commits accurately.

## [0.5.0] - 2026-12-20

### Added
- **Interactive Claude Code parity (`setup --match-cc`, `--chrome-default`, `setup --effort`)**:
  - Added `claude-subagent setup --match-cc` preset (`strictMcp=false`, `chrome="inherit"`) so headless subagents inherit your native interactive Claude Code MCP servers, Chrome integration, `CLAUDE-subagent` plugins, LSPs, hooks, memory, and settings without forcing `--strict-mcp-config` or `--no-chrome`.
  - Added `setup --chrome-default off|inherit|on` and one-shot `--chrome` / `--no-chrome` overrides (when resolved to `inherit`, neither `--chrome` nor `--no-chrome` is emitted).
  - Added `setup --effort low|medium|high|xhigh|max|inherit` to persist a default reasoning effort (or clear back to Claude Code / `crouter` default with `inherit`), exposed in `--dry-run`, `doctor --json`, and `--json` delivery envelopes.
  - Guarded `extra_claude_args` passthrough (`-- --effort ...`, `-- --chrome`, `-- --no-chrome`) against emitting duplicate flags.

## [0.4.4] - 2026-12-20

### Changed
- **Skill best-practice polish & A/B eval verification (`skill-creator`)**: broadened `SKILL.md` frontmatter `description` for stronger trigger coverage across multi-agent/swarm planning, strong-vs-weak prompting, and model tiering; reframed rigid imperatives across `SKILL.md` and `references/team-topologies.md` to explain the underlying rationale ("explain the why"); added explicit "when to read" cues on all 3 reference links; verified with `quick_validate.py` and a 3-scenario A/B behavioral benchmark (`100%` pass rate vs `75%` on `v0.4.2`).

## [0.4.3] - 2026-12-20

### Added
- **Team/swarm planning, adaptive prompting & consent-first model tiering in Agent Skill**: upgraded `skills/claude-subagent/SKILL.md` and `skills/claude-subagent/references/team-topologies.md` with official Anthropic/Claude Code multi-agent guidance (single-loop default & anti-sprawl gate, zero-context-inheritance briefing, single-writer worktree isolation, 5 team/swarm & rotation topologies), explicit **strong frontier/reasoning vs. weak/small/local model prompt templates** (concise goal-and-constraint briefs vs. narrow step-by-step scaffolding), and **cost/time-aware model tiering paired with a strict non-override user-consent guard** (never silently switch models or spend unapproved budget; propose one-shot `-m`/`--provider` overrides for user approval first).
- **Multi-turn proxy/web tool-degradation recovery**: expanded `skills/claude-subagent/references/exception-handling.md` to diagnose mid-session tool-call degradation on emulated/proxy routes without blindly retrying or silently switching models.

## [0.4.2] - 2026-12-19

### Changed
- **Packaging & CI modernization**: migrated `pyproject.toml` to PEP 639 (`license = "MIT"`, `license-files = ["LICENSE"]`, `setuptools>=77.0.3`, removing deprecated license classifier), upgraded `publish.yml` artifact actions (`upload-artifact@v7.0.2`, `download-artifact@v8.0.2`) to eliminate Node.js 20 deprecation warnings, converted remaining relative links in `README.md` and `README.zh-CN.md` to absolute GitHub URLs for PyPI rendering, and updated `skills/claude-subagent/SKILL.md` to install from PyPI (`uv tool install claude-subagent` / `uvx claude-subagent`).

### Fixed
- **`rm latest` / `close latest` / `sessions delete latest` deletion**: `_cmd_delete` now rejects synthetic non-registry entries (`id is None`) and passes `str(entry["id"])` to `delete_session(...)` with `expected_entry`, preventing `rm latest` from terminating a running worker and then failing to remove its record.
- **UTF-8 decode resilience on subprocess pipes**: pass `encoding="utf-8", errors="replace"` in `run_subprocess_streaming`, `_run_git`, and `_probe_command_stdout` so invalid UTF-8 bytes or `LC_ALL=C` locales never crash the stream reader thread or drop the final JSON result.
- **Git subdirectory & rename delta tracking**: `snapshot_git_state` resolves `git rev-parse --show-toplevel` as the `os.stat` base, passes `-c core.quotepath=false`, and handles `old -> new` rename targets so `-C <repo>/subdir` accurately detects run-delta edits.
- **`send` / `fork` trailing `-r` / `-c` flag order**: scan all tokens before `"--"` when checking for explicit `-r`/`--resume`/`-c` so `claude-subagent send "msg" -r 1` no longer consumes the prompt as the session ID.
- **`show <unknown-uuid>`, relative `CLAUDE_SUBAGENT_CONFIG`, idle `stop`, JSON errors & `install.sh`**: `show` returns exit `1` for nonexistent long UUIDs without a native transcript; `_file_lock` and `_write_json_atomic` resolve `os.path.abspath` parent directories for bare relative filenames; `stop` leaves already-idle sessions untouched without bumping `updated_at`; `setup --scenario` errors and non-`SETUP_REQUIRED` runner `RuntimeError`s respect `--json`; `install.sh` honors `CLAUDE_CONFIG_DIR` for starter agents and validates missing `--bin-dir`/`--skill-dir` values.

## [0.4.1] - 2026-12-19

### Added
- **Animated terminal workflow demo & team rotation protocol**: added a lightweight pure-SVG/CSS terminal demo (`docs/assets/demo.svg`) embedded in `README.md` and `README.zh-CN.md`, and documented the 4-role rotation, direct management protocol, and anti-spam cadence guardrails in `docs/TEAM_ROTATION.md`.

### Changed
- **Clean skill discovery (`skills.sh`)**: removed unused maintainer-only skill copies (`github-release`, `python-pypi-package-builder`) from `.agents/skills/` and `.claude/skills/` so `npx skills add Luckycat133/claude-subagent --list` exposes only `claude-subagent`.

### Fixed
- **Batch-safe `clear` / `clear_sessions`**: preflight pending PIDs across the entire workspace before signalling any worker, confirm process-group teardown off lock, and re-verify session ownership under the exclusive lock before clearing—preserving all records and returning nonzero (`ok:false`, `removed:0` in `--json`) when any PID is unconfirmed, a process group survives, or sessions change concurrently.
- **`--agent` + `crouter` model precedence**: forward canonical `--model` after `--` on `crouter` routes whenever `--agent` is active (resolved read-only via `crouter --plan` with `list`/`use` fallbacks), preventing hardcoded agent frontmatter `model:` from overriding `--provider`/`-m` routes while avoiding duplicate passthrough `-- --model`.
- **`--provider` override labels & `CLAUDE_CONFIG_DIR` parity**: stopped `--provider` overrides without `-m` from leaking `defaultRoute.model` into stderr banners or `<synthetic>` error labels, and unified `get_claude_config_dir()` across discovery, `--role` lookup, and transcript recovery.

## [0.4.0] - 2026-12-19

### Added
- **Session filtering, sorting & stale-PID cleanup**: added `ps --status <status> --limit <N> --sort recent|id --prune` and `claude-subagent sessions prune [--all]` to list recent sessions cleanly and mark dead-PID `running` entries as `interrupted` under registry locks while preserving live process groups and PID-less starting rounds.
- **Head+tail error formatting & `<synthetic>` model protection**: `truncate_error` now preserves both leading error headers and tail details; `<synthetic>` upstream error payloads no longer overwrite real session `model` entries and render as `<model> (upstream error)`.

### Changed
- **De-bloated native architecture**: preserved native Claude Code `--session-id` transcript persistence by default (unless `--ephemeral`), removed redundant registry/telemetry duplication, unified leading-flag dispatch and single-pass `show|stop|rm` handlers, and eliminated duplicate `find_crouter()`, `list_git_worktrees()`, and `ps` registry scans.

### Fixed
- **Require terminal `result` event**: incomplete streams that exit `0` without a final `result` payload now fail cleanly instead of reporting `SUCCESS`, and `--raw-json` propagates error exit codes.
- **Leading-flag subcommand dispatch**: `_extract_leading_verb` walks past registered `build_parser()` flags (`-C`, `--provider`, `-m`, `--json`, `-w`, etc.) before dispatching verbs (`send`, `fork`, `ps`, `show`, `stop`, `rm`, `doctor`), preventing accidental LLM runs when flags precede a verb.
- **Target verb strictness & `--help`**: `show|stop|rm|close --help` prints usage and exits `0`, while unknown flags fail fast.
- **Interrupted runs & deleted-worktree transcripts**: negative POSIX signal returncodes are recorded as `interrupted`, `update_session_pid` returns a `bool` with non-fatal stderr warning on failure, `recover_session_telemetry` falls back from `worktree_path` to `cwd`, and `_parse_session_timestamp` normalizes fractional ISO timestamps on Python 3.9+.

## [0.3.3] - 2026-12-02

- Atomically reject concurrent resume/continue of an active or unconfirmed session round. Preserve its original process ownership; a confirmed dead round can still resume.

## [0.3.2] - 2026-12-01

### Fixed
- Confirm process-group termination before reporting a stopped session or deleting its record. Missing PIDs and surviving child processes retain tracking and return a failure instead of false success.
- Bind CLI PID updates and all finalization paths to one execution round, so late workers cannot overwrite resumed sessions or recreate deleted records. A new round clears the previous stop request.
- Check the observed round under the registry lock before stop/delete updates, preserving a session resumed during termination.
- Add offline lifecycle regressions and reap the test-owned subprocess concurrently so shutdown tests verify actual process-group exit.

## [0.3.1] - 2026-11-29

### Fixed
- Skill installation protects overlapping checkout paths and stages replacements before switching from the previous copy. Repeated installations through directory aliases use one destination.

## [0.3.0] - 2026-11-27

### Added
- **Native-grade minimal CLI syntax**: positional prompt (`claude-subagent "do X"`), automatic `stdin` reading when piped, smart `-w "<prompt>"` promotion, `-R`/`--readonly`, `--role research|review|implement`, and `-C`/`--workspace` aliases for `--cwd`.
- **Flexible model selection with preserved default**: added `-m` shorthand alongside `--model`, auto-routing native Claude aliases/models (`sonnet`, `opus`, `haiku`, `fable`, `claude-*`) when `--provider` is omitted while inheriting the persisted provider for all other model IDs, plus `claude-subagent models [--json]` to inspect all configured routes.
- **Native-style session verbs**: `send <id> "msg"` (aliases `reply`, `followup`, `resume`), `fork <id> "msg"`, `ps` (alias `list`, with `--all` across workspaces), `show <id>`, `stop <id>` (terminates running process group while preserving session), `rm <id>` (alias `close`), and `clear`.

### Changed
- Sessions remain cleanly bound to the target workspace (`-C` / `--cwd` / `--workspace`) via `realpath`, keeping behavior uniform across all host IDEs without host-specific adapters.
- Removed `.claude/skills/claude-subagent` and `${HOME}/.claude/skills` from `install.sh` (Claude Code already provides native `Agent` subagents), and updated `install.sh` to copy `skills/claude-subagent` as a real directory instead of symlinking.

## [0.2.0] - 2026-11-25

### Added
- Live NDJSON streaming execution (`--output-format stream-json --verbose`) with real-time `stderr` turn/tool progress updates (`-q`/`--quiet` to suppress) and crash-safe live telemetry capture.
- Crash-proof `running` session lifecycle pre-registration (`register_running_session`, `update_session_pid`, `finalize_session`) with automatic stale-PID detection (`interrupted (stale pid)`) in `sessions list` / `sessions show`.
- Composable CLI subcommands: `claude-subagent doctor [--json] [--cwd <dir>]`, `claude-subagent sessions [list|show <id>|delete <id>|clear] [--cwd <dir>] [--json]`, `claude-subagent list`, and `claude-subagent run`.
- Structured machine-readable `--json` delivery envelope (`ok`, `status`, `exitCode`, `session`, `route`, `metrics`, `git`, `report`, `lastActivity`, `error`).
- Fast headless defaults (`--strict-mcp-config` and `--no-chrome` enabled by default), with opt-in overrides `--with-mcp`, `--mcp-config <file|json>`, `--chrome`, and persistent `setup --strict-mcp-default` / `--with-mcp-default`.
- New Claude Code 2.1.x pass-through flags: `--fork` / `--fork-session` (creates a new numbered session branch), `--fallback-model`, `--json-schema` (inline or file), `--ephemeral` / `--no-session-persistence`, and `-- <extra claude args...>` raw escape hatch.

### Fixed
- Registry path canonicalization now uses `os.path.realpath(cwd)` with legacy `abspath` fallback, unifying symlinked workspaces (e.g. `/tmp` vs `/private/tmp` on macOS).
- Passing `--model` without `--provider` now inherits persisted `defaultRoute.backend` and `defaultRoute.provider` instead of falling back to `crouter run`.
- Resuming a worktree session (`-r <id>` without `-w`) now preserves `worktree_path` and inspects git changes inside the worktree rather than the main checkout.
- Partial `claude-subagent setup` updates now merge onto existing configuration instead of clobbering untouched fields (pass `--replace` to overwrite).
- Process-group teardown (`_terminate_process_group`) now checks descendant pipe/process-group liveness across `SIGINT -> SIGTERM -> SIGKILL` so backgrounded child processes cannot survive timeouts.
- Skipped redundant git subprocess calls on non-git directories and dirty-delta snapshots.

## [0.1.4] - 2026-11-24

### Changed
- Removed default delivery report truncation (`--max-output-chars` now defaults to unlimited and only caps output when explicitly passed).
- Simplified `skills/claude-subagent/` guidance to remove rigid backend-specific concurrency rules and keep the skill general-purpose.

## [0.1.3] - 2026-11-24

### Added
- Pre-assigned `--session-id <uuid>` for new sessions so interrupted or timed-out runs still preserve their numbered `#N` session entry and print an actionable `Resume:` command.
- Automatic crash/timeout transcript recovery (`recover_session_telemetry`) from Claude Code's native session JSONL to surface actual executed `Model`, completed `turns`, and `Last Activity Before Interruption`.
- Automatic archival of full uncut Markdown delivery reports to `~/.local/state/claude-subagent/reports/` whenever inline output hit the length ceiling.

### Changed
- Synchronized `README.md` and `README.zh-CN.md` version badges to `0.1.3`.

## [0.1.2] - 2026-11-24

### Changed
- Removed the hardcoded 300s default `--timeout` in `claude-subagent` (`cli.py`, `execute_subagent`, `run_subprocess_safely`) so local models and long cloud chains run without arbitrary interruption; `--timeout <sec>` remains available as an explicit opt-in (`0` or omitted disables timeout).
- Added project-level distribution/packaging skills (`python-pypi-package-builder`, `directory-submissions`, `clawhub`, `github-release`) under `.agents/skills/` and `.claude/skills/`.

## [0.1.1] - 2026-11-23

### Changed
- Simplified persistent configuration to a unified `defaultRoute` with free-form `policies.usagePolicy` and optional `scenarioOverrides` (removed rigid separate routing modes).
- Added repository-local `.agents/skills/claude-subagent` and `.claude/skills/claude-subagent` symlinks for automatic skill discovery inside checkouts.
- Polished `claude-subagent` skill guidance on proactive team spin-up, outcome-oriented briefing, and structured exception recovery.

## [0.1.0] - 2026-11-23

### Added
- Initial release of `claude-subagent` (`Skill + CLI` architecture, Python 3.9+ stdlib only).
- First-run discovery & persistent configuration (`claude-subagent setup --discover`, `setup`, `config show|path|reset`) stored at `~/.config/claude-subagent/config.json`:
  - Records confirmed default backend/provider/model, delegation posture (`proactive` / `ask-first` / `explicit-only`), free-form `usagePolicy`, and optional per-agent `scenarioOverrides`.
  - Enforces a first-run `SETUP_REQUIRED` gate (exit code `2`) so agents never silently pick an unconfirmed model.
- Standalone native `claude` support out of the box, plus optional seamless `crouter` pairing (`--once` preserves saved `crouter use`).
- File-locked, atomic numbered session registry (`#1`, `#2`, `--list`, `-r`, `-c`, `--delete-session`, `--clear-sessions`).
- Worktree-aware (`-w [name]`) and dirty-tree run-delta Git change reporting (including committed deltas).
- Process-group timeout teardown (`SIGINT -> SIGTERM -> SIGKILL`) and `TMUX` env stripping.
- Universal Agent Skill (`skills/claude-subagent/`) covering setup preflight, proactive team planning, concise outcome-oriented briefing, and structured exception handling (`references/exception-handling.md`), validated by official `skills-ref`.
