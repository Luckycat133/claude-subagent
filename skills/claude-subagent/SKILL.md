---
name: claude-subagent
description: Delegate independent engineering work, heavy codebase exploration, parallel implementation/test loops, git worktree isolation, or fresh read-only code reviews to headless Claude Code. Use whenever the user wants to spawn subagents, plan a multi-agent team or swarm, write subagent briefs for strong or weak/local models, choose cost/time-appropriate models across Claude/Ollama/OpenRouter, or resume numbered workspace sessions (#1, #2)—even if they do not name claude-subagent explicitly. Skip trivial one-line edits.
---

# Claude Code delegation

Start by checking `claude-subagent doctor --json` and `claude-subagent models` so you see the user's real configured route, available providers, and `policies.usagePolicy` before planning work.

## Plan teams and divide labor
- **Prefer a single loop for small or sequential work.** Subagents multiply token spend 5–15× and add coordination latency, so handle quick checks, single-file edits, and tightly coupled sequential steps directly.
- **Delegate when isolation or parallelism pays off.** Use subagents to shield your context from 15+ files or noisy logs, run independent tracks in parallel, iterate on test-fix loops, or get a fresh review uncolored by your own editing context.
- **Keep teams lean (2–4 workers) with clear ownership.** Assign distinct roles (scout, implementer, independent reviewer, ops) and keep one writer per file or shared runtime—concurrent edits on the same checkout overwrite each other and corrupt git state. Use `-w [branch]` worktrees for parallel writers and `--readonly` / `--role review` for scouts and reviewers.
- **Write self-contained briefs.** Workers start in a fresh context window with zero access to the parent conversation or memory, so references like "do what we discussed" cannot resolve. Pass the goal, owned scope, key constraints, exact verification command, and desired return format directly (pipe multiline briefs via stdin or `-p -`).
- **Match prompt density to model capability:**
  - *Strong / frontier / reasoning models*: keep briefs concise and outcome/constraint-focused. Over-specifying step-by-step micro-edits or boilerplate fights their native reasoning and wastes tokens.
  - *Weak / small / fast / local models*: narrow the brief to one atomic task with exact files/symbols, ordered steps, concrete output format/examples (`--json-schema`), and deterministic verification, because smaller models lose track across wide open-ended goals.
- Read [team, swarm & prompting guide](references/team-topologies.md) whenever planning 2+ workers or a rotating swarm, adapting briefs for strong vs. weak/local models, or reasoning about model tiering.

## Run, monitor, and verify
```bash
claude-subagent -C /path/to/repo --readonly "Trace session cleanup and report file:line evidence."
claude-subagent -C /path/to/repo -w feat-auth "Fix 401 token handling and run pytest tests/test_auth.py -q."
claude-subagent -C /path/to/repo ps
claude-subagent -C /path/to/repo send 1 "Add a regression test for empty Bearer headers."
```

- **Do not hobble workers with extra flags or artificial micro-limits.** Plain `claude-subagent -C <dir> "<goal>"` already runs your full native Claude Code environment (MCP servers, Chrome, `CLAUDE.md`, plugins, LSPs, auto-memory, route-default effort, native `Agent` delegation, and persistent JSONL transcripts for `send` resume and usage tracking). Unless the user explicitly asks, **never add** `--bare` (cripples CC to 3 tools `Bash/Edit/Read` and wipes plugins/MCPs/`CLAUDE.md`/memory), `--ephemeral` (breaks `send` continuity and omits transcripts from usage trackers), `--strict-mcp`/`--no-chrome`, unrequested `--effort` overrides (inherit the route's default effort just like model/provider—do not invent `--effort xhigh` on routes like `gemini-web` that run `medium`), artificial `--timeout` or prompt micro-caps (like capping `Read` lines or slicing deep work into 1-minute amnesiac jobs), or restrictive `--agent` stubs on open-ended engineering tasks where full CC main prompt and recursive `Agent` delegation matter.
- Pass `-C` (`--cwd`, `--workspace`) pointing to the target repository; its canonical real path scopes `#1`, `#2`, `send`, `fork`, `ps`, `stop`, and `-c`. Use `ps --all` (`--status`, `--limit`, `--prune`) and `sessions prune [--all]` to track or clean up runs. Users who intentionally want to override default `claude` flags can pass one-shot flags (`--strict-mcp`, `--no-chrome`, `-- <args>`) or persist generic defaults via `claude-subagent setup --claude-args "..."` (`""` clears). Active-round resumes are atomically rejected (`fork <id>` or confirm `stop <id>` first); `stop`/`rm`/`clear` confirm process-group exit and round ownership before updating records. Read [recovery](references/exception-handling.md) if a run times out, hits an active-round lock, or degrades mid-session.
- Verify real files, `git status --short`, `git diff --stat`, and exit codes yourself—a clean CLI exit only proves the process returned, not that the task succeeded. Integrate or remove `-w` worktrees before closing.

## Model selection, user consent, and setup
- **Understand model tiering to save cost and time.** Fast, cheap, or local models fit read-only scans, log compression, and tightly scaffolded mechanical edits; balanced models fit everyday multi-file coding; strong frontier models fit subtle concurrency, architecture, and high-stakes reviews.
- **Always get explicit user consent before switching models or overriding effort.** Silently overriding the user's route or reasoning effort (such as injecting `--effort xhigh` onto a route configured for `medium`) can trigger unexpected API billing, fail on unsupported tiers, or violate user preferences. Stay on the persisted `defaultRoute` (and any pre-approved `policies.scenarioOverrides` / `policies.usagePolicy`) with its default effort. When a different tier would meaningfully save money/time or avoid a repeated tool/model failure, explain the tradeoff and propose the exact one-shot `-m` / `--provider` / `--effort` override (noting the saved default stays unchanged), then wait for approval before running it.
- Native aliases passed to `-m` (`sonnet`, `opus`, `haiku`, `fable`, `claude-*`) route to native `claude`; other model IDs inherit the saved provider unless `--provider` is specified.
- If `claude-subagent` is missing, install via `uv tool install claude-subagent` (or `uvx claude-subagent` / `pip install claude-subagent`) once authorized. On exit 2 / `SETUP_REQUIRED`, run `claude-subagent setup --discover` and confirm the persistent provider, model, delegation policy (`proactive`, `ask-first`, `explicit-only`), and `usagePolicy` with the user before saving. Partial `setup` merges onto existing settings. Read [recipes and flags](references/recipes-and-flags.md) for the complete CLI flag reference, `--json-schema`, MCP/Chrome opt-ins, or `setup` syntax.
