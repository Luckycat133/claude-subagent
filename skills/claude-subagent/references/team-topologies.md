# Team & Swarm Planning, Adaptive Prompting, and Model Tiering

Grounded in Anthropic's multi-agent engineering practices (*Building Effective Agents*, *How we built our multi-agent research system*, Claude Code subagents) and production coding-agent workflows.

---

## 1. Single Loop vs. Subagent vs. Swarm (Anti-Sprawl Gate)

Subagents trade higher token spend (**5–15×** a single chat) and coordination overhead for isolated context, parallel wall-clock speed, and independent verification. Default to the simplest pattern that solves the task cleanly:

| Pattern | When to Use | Avoid When |
|---|---|---|
| **Single Loop (do it yourself)** | Quick lookups, 1–3 file edits, strictly sequential steps, tight interactive iteration | Reading 15+ files, noisy test/build logs, or 2+ independent tracks |
| **1 Subagent (Context Compressor / Worker)** | Broad repo exploration (`--readonly`), noisy test-fix loops, or 1 isolated feature (`-w`) | Trivial 2-minute edits where prompt setup costs more than doing the edit |
| **Parallel Team (2–4 Workers)** | 2–4 disjoint modules/repos, parallel research + implementation, or writer → fresh reviewer | Shared mutable files without `-w` isolation, or tight sequential dependencies |
| **Multi-Role Swarm (3–4 Roles + Rotation)** | Large multi-sprint projects needing continuous dev, QA, ops/CI, and docs/release discipline | One-off fixes (over-engineered swarms create coordination drag) |

### Non-Negotiable Division-of-Labor Rules
1. **Zero Context Inheritance**: A subagent **never** sees your main conversation history, auto-memory, or prior skills. Never write *"implement what we just discussed"*. Include exact file paths, contracts, raw error messages, and acceptance commands directly in the brief.
2. **Single Writer per File or Shared Runtime**: Never assign two concurrent workers to edit overlapping files or control the same live server/GUI. Use `-w <branch>` to give parallel writers isolated git worktrees.
3. **Least-Privilege Tool Scoping**: Give exploration and review workers `--readonly` (`Read,Grep,Glob`) or `--role review`—never write/mutation tools they do not need.
4. **Summary-Only Compression**: Ask workers to absorb noisy logs/files in their disposable context and return only structured findings, exact `file:line` references, diff stats, and verification output.
5. **Workspace Binding**: Sessions `#1`, `#2`, and `-c` bind strictly to the canonicalized `-C` (`--cwd` / `--workspace`) path, regardless of where the orchestrator runs.

---

## 2. Proven Team & Swarm Topologies

### 1. Scout → Parallel Implementers
Best when the target area spans unfamiliar subsystems.
1. Dispatch 1 read-only scout (`claude-subagent -C <repo> --role research "..."`) to map entrypoints, contracts, and test commands.
2. Partition edits into disjoint file scopes (or `-w <slice>` worktrees) and launch 1–3 implementers concurrently in the same turn.
3. Coordinator integrates diffs, resolves cross-slice interfaces, and runs combined verification.

### 2. Parallel Writers → Fresh Independent Read-Only Reviewer
Best for refactors, concurrency/security changes, or multi-module features.
1. Dispatch writers with exclusive path ownership or separate `-w <name>` worktrees.
2. Dispatch a **fresh** read-only reviewer (`claude-subagent -C <repo> --role review "..."`) given **only** the requirement, exact diff/paths, and 1–3 concrete risk questions—**never** the implementer's self-praise or reasoning chain.
3. Feed actionable `file:line` findings back to the owning implementer via `claude-subagent send <id> -C <repo> "..."` and re-verify until clean.

### 3. Persistent Implementer Loop (+ Forking)
Best for deep single-module features or iterative test-fix work.
1. Start session `#1` with a clear goal and verification command.
2. Inspect real `git diff` and test output yourself after each turn.
3. Send targeted deltas via `send 1 -C <repo> "..."` so `#1` keeps full context—or branch a risky alternative with `fork 1 -C <repo> "..."` without polluting `#1`.

### 4. Multi-Repo Fan-Out
Best when an audit or coordinated update spans multiple repositories.
1. Preflight `git remote -v` to separate user-owned repos from read-only third-party clones.
2. Launch 1 `claude-subagent -C <repo> "..."` per repository concurrently (relying on the default unlimited timeout). Each repo maintains its own clean `#1`, `#2` registry.

### 5. Multi-Role Swarm & Sprint Rotation (Continuous Projects)
Best for ongoing repositories managed across multiple cycles:
- **Coordinator (you)**: Owns task decomposition, single-writer boundaries, integration, git commits/pushes, and user approvals. Never lets workers collide on files or external side effects.
- **4 Distinct Roles**:
  - **Dev Core** *(only repo writer during a sprint)*: Implements scoped changes + regression tests.
  - **QA / Adversarial Reviewer** *(read-only)*: Audits diff, runs tests/builds/hygiene checks, and bounces concrete `file:line` issues back to Dev until 0 blockers remain.
  - **Ops / Packaging** *(read-only during Dev)*: Checks CI health, build warnings, dependencies, branches, and release readiness.
  - **Docs / Growth** *(read-only on code)*: Keeps docs, changelogs, and user-approved external channels accurate.
- **Rotation & Handoff**: Rotate role ownership across sprints (e.g., previous QA takes Dev; previous Dev takes QA) so blind spots get caught. Require a short handoff note per cycle: `baseline SHA`, `verified diff & test count`, `open risks`, and `next priority`. Park idle workers between sprints.

---

## 3. Adaptive Prompting: Strong Models vs. Weak / Small / Local Models

Match prompt density and task size to the worker model's capability. Over-specifying hurts strong reasoning models; under-specifying breaks weak/local models.

| Dimension | Strong / Frontier / Reasoning Models *(e.g. Opus, Sonnet, flagship reasoning)* | Weak / Small / Fast / Local Models *(e.g. Haiku, 7B–35B local Ollama, cheap/free tiers)* |
|---|---|---|
| **Prompt Style** | **Concise, goal- & constraint-driven**: state outcome, boundaries, and verification, then get out of the way | **Detailed, structured scaffolding**: narrow atomic scope, explicit file/symbol pointers, ordered step checklist |
| **Task Size** | Multi-file feature, root-cause debugging, architectural review | One narrow, concrete sub-task per call (1–3 files or single mechanical transform) |
| **Examples / Few-Shot** | Omit unless a strict wire/output schema is required (excess examples degrade native reasoning) | Include 1 concrete input/output example or enforce `--json-schema` |
| **Failure Mode** | Wasted "search token tax" if prompt is bloated/contradictory; deep errors if premise is wrong | Drift, missed edge cases, or plausible-looking code that silently fails tests |
| **Verification** | Verification command + fresh independent review on risky diffs | Mandatory deterministic test/lint command + strict coordinator `git diff` audit |

### Template A — Strong / Frontier / Reasoning Models (Concise Goal Brief)
Keep it short and high-signal. Omit lines that do not apply:

```text
Goal: <concrete outcome & acceptance criteria>
Scope: <owned files/dirs to edit, OR "READ-ONLY">
Boundaries: <off-limits files/services, compatibility invariants, non-obvious constraints>
Verification: <exact test/lint/build command(s) to run>
Return: <concise format: verdict, file:line findings, diff summary, test exit code>
```

**What to leave out for strong models:**
- Do **not** paste file contents the worker can read directly in `-C <repo>`.
- Do **not** micromanage line-by-line steps unless an exact API/wire format is mandated.
- Do **not** add vague superlatives or filler (*"you are the world's best architect"*, *"be careful"*, *"write clean code"*).

### Template B — Weak / Small / Fast / Local Models (Structured Step-by-Step Brief)
Give explicit working memory and shrink the blast radius:

```text
Single Task: <one narrow, atomic change or read-only extraction>
Target Files & Symbols:
- <path/to/file.py>: <exact function/class or line range>
- <tests/test_x.py>: <exact test class to extend>

Ordered Steps:
1. Read ONLY the target files above and inspect <specific edge case>.
2. Add a failing regression test in <tests/test_x.py> covering <exact input -> expected output>.
3. Make the minimal edit in <path/to/file.py> without changing unrelated functions or public signatures.
4. Run `<exact command>` and report the raw exit code and test count.

Hard Rules:
- Do NOT edit files outside Target Files.
- Do NOT add dependencies or refactor unrelated code.
- If anything is unclear or fails twice, stop and report the exact command output instead of guessing.

Output Format:
- Changed files + 1-line reason each
- Exact command run + pass/fail count
```

---

## 4. Cost- & Time-Aware Model Selection (With Strict User Consent)

Always inspect the user's real setup first via `claude-subagent doctor --json` and `claude-subagent models` (do not assume every user has paid Claude, Ollama, or OpenRouter).

### How to Reason About Model Tiers (Cost vs. Latency vs. Depth)
| Tier | Typical Examples | Best Fit (Saves Cost & Time) |
|---|---|---|
| **Fast / Cheap / Local / Free** | `haiku`, local Ollama (`--provider ollama`), free OpenRouter tiers, fast web routes | Read-only repo search (`Grep`/`Glob`), log compression, mechanical batch edits, doc link audits, tightly scaffolded unit tests |
| **Balanced / Standard** | `sonnet` or mid-tier coding models | Everyday multi-file features, bug-fix + test loops, standard PR reviews |
| **Strong / Frontier** | `opus` or flagship reasoning models | Tricky concurrency/race bugs, subtle security/architecture audits, tangled merge conflicts, final high-stakes review |

Other cost/latency levers when supported by the active route: `--effort low|medium|high|xhigh|max` (match reasoning depth to task difficulty) and `--budget <usd>` (hard spend ceiling).

### Strict Non-Override Consent Policy (Mandatory)
Having model-tiering knowledge does **not** authorize silently changing the user's model:
1. **Default is sacred**: Always execute on the user's persisted `defaultRoute` (and any rules/overrides already explicitly approved in `policies.usagePolicy` or `policies.scenarioOverrides`).
2. **Never silently switch models or spend money**: Do **not** pass `-m <other>` or `--provider <other>` to switch to a different/paid model, and never mutate `~/.config/claude-subagent/config.json` defaults, unless the user explicitly requested or approved it.
3. **Propose transparently when a switch genuinely helps**: If the task would materially benefit from a different tier (e.g., offloading 15 read-only scans to a free/fast model to save time & quota, or escalating a stubborn concurrency bug or tool-calling failure to a stronger model), briefly present:
   - **Target**: which worker/subtask would use it;
   - **Proposed override**: exact one-shot flag (e.g., `-m haiku` or `-m sonnet` or `--provider ollama`);
   - **Why**: expected cost, latency, or reliability gain;
   - **Guarantee**: one-shot only—saved default route stays untouched (unless the user chooses to save a `scenarioOverride`).
   Wait for the user's confirmation before running with the override.

---

## 5. Integration & Closeout Checklist

- **Shared working tree**: Edits made without `-w` are already on disk—inspect `git diff` directly; never re-apply prose snippets.
- **Worktree workers (`-w`)**: Passing tests on a worktree branch do **not** update the main branch. Inspect the worktree diff, merge or cherry-pick into the target branch, run integrated verification, and remove temporary worktrees. Resuming a worktree session (`send <id>`) preserves its `worktree_path` for git reporting.
- **Dirty repos**: `claude-subagent` snapshots pre-existing dirty files before non-worktree runs (resolved from git repo root) and reports run-delta changes. Still double-check `git status --short` and `git diff` before final delivery.
