---
name: claude-subagent
description: Delegate independent work, heavy exploration, implementation and test loops, reviews or worktrees to headless Claude Code. Resume numbered sessions in their original workspace. Skip trivial edits.
---

# Claude Code delegation

Check `claude-subagent doctor --json` and `claude-subagent models` to inspect the user's configured route, available providers, and `policies.usagePolicy`.

## Plan teams and divide labor
- **Default to a single loop** for quick checks, single-file edits, and strictly sequential steps (subagents multiply token spend 5–15×).
- **Delegate selectively** when context shielding (15+ files or noisy logs), parallel independent tracks, iterative test-fix loops, or fresh independent review pays off.
- **Keep teams minimal (2–4 workers)** with distinct single-responsibility roles (scout, implementer, independent reviewer, ops), **one writer per file or shared runtime**, `-w [branch]` worktrees for parallel writers, and `--readonly` / `--role review` for scouts and reviewers.
- **Zero context inheritance**: workers never see the parent chat or memory. Pass self-contained briefs (goal, owned scope, hard boundaries, exact verification command, return format). Pipe multiline briefs via stdin or `-p -`.
- **Adapt prompt density to model tier**:
  - **Strong / frontier / reasoning models**: keep briefs concise and goal/constraint-driven—skip micromanaged step lists, redundant few-shot examples, and generic boilerplate.
  - **Weak / small / fast / local models**: scope to one atomic task with exact files/symbols, explicit ordered steps, concrete output format/examples (`--json-schema`), and mandatory deterministic verification.
  - See [team, swarm & prompting guide](references/team-topologies.md).

## Run, monitor, and verify
```bash
claude-subagent -C /path/to/repo --readonly "Trace session cleanup and report file:line evidence."
claude-subagent -C /path/to/repo -w feat-auth "Fix 401 token handling and run pytest tests/test_auth.py -q."
claude-subagent -C /path/to/repo ps
claude-subagent -C /path/to/repo send 1 "Add a regression test for empty Bearer headers."
```

- Set `-C` (`--cwd`, `--workspace`) to the target directory; its real path scopes `#1`, `#2`, `send`, `fork`, `ps`, `stop`, and `-c`. Use `ps --all` (`--status`, `--limit`, `--prune`) and `sessions prune [--all]` to track or clean up runs.
- Defaults enable `--strict-mcp-config`, `--no-chrome`, `bypassPermissions`, stderr progress (`-q` to quiet), and native Claude Code `--session-id` transcripts (`--ephemeral` skips persistence). Active-round resumes are atomically rejected (`fork <id>` or confirm `stop <id>` first); `stop`/`rm`/`clear` verify process-group exit and round ownership before modifying records. See [recovery](references/exception-handling.md).
- Always verify actual files, `git status --short`, `git diff --stat`, and exit codes yourself—a clean CLI exit alone never proves task completion. Integrate or clean up `-w` worktrees before closing.

## Model selection, consent, and setup
- **Know how to tier models to save cost and time**: fast/cheap/local models fit read-only scans, log compression, and tightly scaffolded boilerplate; balanced models fit everyday multi-file coding; strong/frontier models fit subtle concurrency, architecture, and final reviews.
- **Never switch models without user consent**: always run on the user's saved `defaultRoute` (or pre-authorized `policies.scenarioOverrides` / `policies.usagePolicy`). Do **not** silently pass `-m` / `--provider` to change models, call an unapproved paid route, or overwrite `config.json`. When a different tier would materially save cost/time or avoid a model/tool failure, **propose the exact one-shot `-m` / `--provider` override with cost/time rationale and wait for explicit approval**.
- Native aliases passed to `-m` (`sonnet`, `opus`, `haiku`, `fable`, `claude-*`) route to native `claude`; other model IDs inherit the saved provider unless `--provider` is specified.
- If missing, install via `uv tool install claude-subagent` (or `uvx claude-subagent` / `pip install claude-subagent`) when authorized. On exit 2 / `SETUP_REQUIRED`, run `claude-subagent setup --discover` and confirm persistent provider, model, delegation policy (`proactive`, `ask-first`, `explicit-only`), and `usagePolicy` with the user before writing config. Partial `setup` merges existing settings. See [recipes and flags](references/recipes-and-flags.md).
