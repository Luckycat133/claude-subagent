---
name: claude-subagent
description: Orchestrate headless Claude Code as a single subagent, a native multi-agent Claude Lead (--agents), or a controlled multi-session team (claude-subagent team) with isolated git worktrees, ownership contracts, a shared board, and a zero-arg local Web Kanban board (claude-subagent ui). Use whenever deciding between direct execution, simple delegation, native Claude Code team orchestration, or multi-session swarm coordination, writing briefs for strong or weak/local models, or choosing models across Claude/Ollama/OpenRouter—even if claude-subagent is not named explicitly. Skip trivial one-line edits.
---

# Claude Code Orchestration & Delegation

Start with `claude-subagent doctor --json` and `claude-subagent models` so your plan matches the user's real configured route, providers, `policies.usagePolicy`, and `claudeStartup` (`SessionStart` hooks and enabled plugins loaded on `-p` runs).

## Choose the lightest execution mode that fits
Subagents trade 5–15× token spend and coordination latency for clean context, parallelism, and independent verification. Decide dynamically rather than forcing one mode:

1. **Work directly** — quick lookups, 1–3 file edits, or tightly coupled sequential steps.
2. **Single subagent** — shield your context from wide exploration (`--readonly`), noisy test-fix loops, or one isolated feature (`-w`).
3. **Native Claude Lead (`--agents`)** — hand a multi-part goal to one Claude Code session so it natively coordinates internal `Task`, `SendMessage`, `ListAgents`, `EnterWorktree`, and `Workflow` tools itself (`--forward-subagent-text` is enabled automatically with `--agents` so nested progress streams to stderr). Best when everything runs on Claude Code without cross-provider routing or external merge gates.
4. **Controlled multi-session team (`claude-subagent team ...`)** — spawn independent sessions under your own control (individually via `team spawn` or in one call via `team up <spec.json|->`) when you need explicit file-ownership contracts (`--owns`, `--protect`, `team check`), mixed models/providers, parallel `--bg` fan-out (`team wait`, interactive `team watch` TUI, or zero-arg local Web Kanban via `claude-subagent ui`), member log & diff inspection (`team logs`, `team diff`), a shared message board (`team board` / `post`), or guarded serial merges (`team merge --auto-commit --cleanup`). Handle team creation, adjustment, and cleanup autonomously as the coordinator—never ask the human to run manual `team` commands or repeat internal `Session #N` IDs in user-facing updates (refer to workers by role or task instead; if the user wants to watch live progress, they can simply run `claude-subagent ui`).

```bash
# Single subagent / resume:
claude-subagent -C /repo --readonly "Trace session cleanup and report file:line evidence."
claude-subagent -C /repo -w feat-auth "Fix 401 token handling and run pytest tests/test_auth.py -q."
claude-subagent -C /repo send 1 "Add a regression test for empty Bearer headers."

# Native Claude Lead (one session manages internal subagents):
claude-subagent -C /repo --agents '{"scout":{"description":"Maps code","prompt":"Read-only codebase scout"},"reviewer":{"description":"Audits diffs","prompt":"Independent bug reviewer"}}' \
  "Investigate the auth regression, implement the fix with tests, and have reviewer audit your diff."

# Controlled multi-session team (explicit ownership, parallel --bg or 1-cmd `team up`, live watch, audit, diff & merge):
claude-subagent team init auth-fix -C /repo --goal "Fix 401 & refresh races" --protect pyproject.toml
claude-subagent team spawn auth-fix backend "Fix 401 handler and run pytest tests/test_auth.py" -C /repo -w --owns src/auth/,tests/test_auth.py --bg
claude-subagent team spawn auth-fix reviewer "Audit auth error paths" -C /repo --readonly --bg
claude-subagent team wait auth-fix -C /repo    # or interactive `team watch` / Web Kanban `team ui auth-fix -C /repo`
claude-subagent team check auth-fix -C /repo   # verifies ownership, protected files & cross-member overlaps
claude-subagent team diff auth-fix --stat -C /repo && claude-subagent team merge auth-fix --auto-commit --cleanup -C /repo
```

## Briefing, messaging & team craft
- **Isolate context, don't simulate org charts.** Use subagents to absorb noisy exploration or run orthogonal workstreams—not hierarchical "CEO/PM/QA" chains that burn tokens writing memos. Partition writers by integration contract (`--owns` + `-w`), keep shared surfaces coordinator-owned (`--protect`), and anchor shared interfaces/plans in a concrete file on disk rather than lossy chat summaries. Merge worktrees serially after `team check` and combined tests pass.
- **Avoid the telephone game; brief self-contained by reference.** Workers inherit project `CLAUDE.md` and auto-memory, not your parent chat history—so pass user invariants, exact identifiers, and negative constraints verbatim instead of paraphrasing them away, and avoid dangling pronouns, persona fluff, or full-file dumps. Include the goal, exact paths/symbols, raw failing output if any, write scope + stop conditions, exact verification command, and a compressed return format (pipe multiline briefs via stdin or `-p -`).
- **Calibrate density & effort to model and task.** Frontier reasoning models work best with concise outcomes, invariants, and closed-loop verification; small, fast, or local models need narrower atomic slices, exact files/symbols, ordered steps, explicit stop conditions, and `--json-schema` when strict output shape matters. Ask read-only scouts to compress findings on return (tables/`file:line`, not raw logs) and split parallel searches into disjoint angles.
- **Counter conformity bias and message chatter.** Give a fresh `--readonly` / `--role review` worker the requirement, diff (embed or pipe diffs under `--readonly`, which grants `Read,Grep,Glob` without `Bash`), and concrete adversarial risk questions—never the author's conclusion. On `send`, `team send`, `team post`, or `SendMessage`, skip acknowledgments and essays: send only actionable state deltas (`@target`, `file:line`, raw failing output, interface change, verification command + exit status, or one blocker).
- **Compact intentionally across phases.** Use `send` / `team send` for surgical follow-ups on the same slice, `fork` to branch an alternative design, and a **fresh session** seeded with verified facts/specs when crossing phases (Research -> Plan -> Implement), starting an unrelated task, or escaping a polluted/drifting thread.
- Read [team collaboration & prompt craft guide](references/team-topologies.md) for Native Lead vs. Multi-Session Team trade-offs, artifact-based handoffs, messaging anti-patterns, adaptive prompt shapes, and model-tiering guidance.

## Runtime defaults, consent & verification
- **Preserve native Claude Code defaults.** Plain `claude-subagent -C <dir> "<goal>"` inherits the user's full native Claude Code environment (MCPs, Chrome, `CLAUDE.md`, plugins, LSPs, auto-memory, native `Task`/`SendMessage`/`EnterWorktree`, and persistent JSONL transcripts). Add opt-in restrictions (`--bare`, `--ephemeral`, `--strict-mcp`, `--no-chrome`, `--timeout`, `--agent`, or `setup --claude-args`) only when the task or user explicitly asks for them.
- **Get explicit user consent before switching models, providers, or effort.** Stay on the saved `defaultRoute` (and pre-approved `policies.scenarioOverrides` / `policies.usagePolicy`); when a faster/cheaper or stronger tier would clearly help, explain the tradeoff and propose the exact one-shot `-m` / `--provider` / `--effort` override first.
- **Verify real artifacts yourself.** Check `git status --short`, `git diff --stat`, `team check`, and actual command exit codes before claiming completion, and integrate or clean up `-w` worktrees and closed teams.
- Read [recovery](references/exception-handling.md) on timeouts, active-round locks, or mid-session degradation, and [recipes and flags](references/recipes-and-flags.md) for the complete CLI flag and `team` subcommand reference. If `claude-subagent` is missing, install via `uv tool install claude-subagent` once authorized; on exit 2 (`SETUP_REQUIRED`), run `claude-subagent setup --discover` and confirm defaults with the user.
