# Team & Swarm Planning, Adaptive Prompting, and Model Tiering

Grounded in Anthropic's multi-agent engineering guidance (*Building Effective Agents*, *How we built our multi-agent research system*, Claude Code subagents) and production coding-agent workflows.

---

## 1. Single Loop vs. Subagent vs. Swarm

Subagents trade **5–15× higher token spend** and extra coordination latency for clean context windows, parallel wall-clock speed, and independent verification. Choose the lightest pattern that solves the task cleanly:

| Pattern | Best Fit | Avoid When |
|---|---|---|
| **Single Loop (handle directly)** | Quick lookups, 1–3 file edits, strictly sequential steps, tight interactive iteration | Reading 15+ files, noisy test/build logs, or 2+ independent tracks |
| **1 Subagent (Context Compressor / Worker)** | Broad repo exploration (`--readonly`), noisy test-fix loops, or 1 isolated feature (`-w`) | Trivial 2-minute edits where briefing costs more than doing the edit |
| **Parallel Team (2–4 Workers)** | 2–4 disjoint modules/repos, parallel research + implementation, or writer → fresh reviewer | Overlapping mutable files without `-w` isolation, or tight sequential dependencies |
| **Multi-Role Swarm (3–4 Roles + Rotation)** | Ongoing multi-sprint projects needing continuous dev, QA, ops/CI, and docs/release discipline | One-off fixes where coordination overhead outweighs parallelism |

### Core Division-of-Labor Principles (and Why They Matter)
1. **Zero parent-conversation inheritance**: Each subagent starts in a fresh context window with no access to your parent chat history (even though native Claude Code loads project `CLAUDE.md` and workspace auto-memory). Writing *"do what we discussed earlier"* leaves the worker guessing; include exact file paths, contracts, raw error output, and acceptance commands directly in the brief.
2. **Single writer per file or shared runtime**: Two concurrent workers editing the same files—or driving the same live server or desktop window—overwrite each other's changes and produce broken git state. Keep write scopes strictly disjoint, or isolate parallel writers in separate `-w <branch>` git worktrees.
3. **Least-privilege tool scoping for read-only roles only**: Exploration and review workers produce cleaner, safer output when restricted with `--readonly` (`Read,Grep,Glob`) or `--role review`, because they cannot accidentally mutate files while investigating. Do **not** cripple implementation workers with `--bare`, `--ephemeral`, `--strict-mcp`, `--no-chrome`, artificial `--timeout`/read-line caps, unrequested `--effort` overrides, or restrictive `--agent` stubs—let implementers run full native Claude Code with persistent numbered sessions (`send <id>`) and native recursive `Agent` delegation so they can work deeply across the subsystem until verification passes.
4. **Summary-only compression**: Subagents earn their token cost by absorbing noisy logs and wide directory scans in disposable context, returning only structured findings, exact `file:line` pointers, diff stats, and test results.
5. **Workspace binding**: Sessions `#1`, `#2`, and `-c` bind strictly to the canonicalized `-C` (`--cwd` / `--workspace`) path, keeping multi-repo runs cleanly separated regardless of where the host orchestrator started.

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
2. Dispatch a **fresh** read-only reviewer (`claude-subagent -C <repo> --role review "..."`) given only the requirement, exact diff/paths, and 1–3 concrete risk questions—omit the implementer's self-evaluation so the reviewer forms an unanchored judgment.
3. Send actionable `file:line` findings back to the owning implementer via `claude-subagent send <id> -C <repo> "..."` and re-verify until clean.

### 3. Persistent Implementer Loop (+ Forking)
Best for deep single-module features or iterative test-fix work.
1. Start session `#1` with a clear goal and verification command.
2. Inspect real `git diff` and test output yourself after each turn.
3. Send targeted deltas via `send 1 -C <repo> "..."` so `#1` retains working context—or branch a risky alternative with `fork 1 -C <repo> "..."` without polluting `#1`.

### 4. Multi-Repo Fan-Out
Best when an audit or coordinated update spans multiple repositories.
1. Preflight `git remote -v` to separate user-owned repos from read-only third-party clones.
2. Launch 1 plain native `claude-subagent -C <repo> "..."` per repository concurrently (zero `--bare`/`--ephemeral`/artificial `--timeout`/unrequested `--effort` flags, relying on the default unlimited timeout and persistent `#1`, `#2` sessions). Let each full native Claude Code agent read the repo deeply, spawn its own internal `Agent` workers when helpful, and iterate until checks pass.

### 5. Multi-Role Swarm & Sprint Rotation (Continuous Projects)
Best for ongoing repositories managed across multiple cycles:
- **Coordinator (you)**: Owns task decomposition, single-writer boundaries, integration, git commits/pushes, and user approvals so workers stay focused and avoid colliding on files or external actions.
- **4 Distinct Roles**:
  - **Dev Core** *(sole repo writer during a sprint)*: Implements scoped changes + regression tests.
  - **QA / Adversarial Reviewer** *(read-only)*: Audits diff, runs tests/builds/hygiene checks, and bounces concrete `file:line` issues back to Dev until zero blockers remain.
  - **Ops / Packaging** *(read-only during Dev)*: Audits CI health, build warnings, dependencies, branches, and release readiness.
  - **Docs / Growth** *(read-only on code)*: Keeps docs, changelogs, and user-approved external channels accurate.
- **Rotation & Handoff**: Rotate role ownership across sprints (e.g., previous QA takes Dev; previous Dev takes QA) so fresh eyes catch recurring blind spots. Keep handoff notes brief (`baseline SHA`, `verified diff & test count`, `open risks`, `next priority`) and park idle workers between cycles.

---

## 3. Adaptive Prompting: Strong Models vs. Weak / Small / Local Models

Tailor prompt density and task granularity to the worker model's capability. Frontier reasoning models perform best when given clear outcomes and constraints and left to plan; smaller or local models have shorter effective attention and need explicit step-by-step scaffolding to stay on track.

| Dimension | Strong / Frontier / Reasoning Models *(e.g. Opus, Sonnet, flagship reasoning)* | Weak / Small / Fast / Local Models *(e.g. Haiku, 7B–35B local Ollama, cheap/free tiers)* |
|---|---|---|
| **Prompt Style** | **Concise, goal- & constraint-driven**: state outcome, boundaries, and verification, then get out of the way | **Detailed, structured scaffolding**: narrow atomic scope, explicit file/symbol pointers, ordered step checklist |
| **Task Size** | Multi-file feature, root-cause debugging, architectural review | One narrow, concrete sub-task per call (1–3 files or one mechanical transform) |
| **Examples / Few-Shot** | Omit unless a strict wire/output schema is needed (extra examples can override native reasoning) | Include 1 concrete input/output example or enforce `--json-schema` |
| **Common Failure Mode** | Wasted reasoning tokens if instructions are bloated or contradictory; deep errors if the premise is wrong | Scope drift, missed edge cases, or plausible-looking code that silently fails tests |
| **Verification** | Verification command + fresh independent review on risky diffs | Deterministic test/lint command + strict coordinator `git diff` audit |

### Template A — Strong / Frontier / Reasoning Models (Concise Goal Brief)
Keep it high-signal and omit lines that do not apply:

```text
Goal: <concrete outcome & acceptance criteria>
Scope: <owned files/dirs to edit, OR "READ-ONLY">
Boundaries: <off-limits files/services, compatibility invariants, non-obvious constraints>
Verification: <exact test/lint/build command(s) to run>
Return: <concise format: verdict, file:line findings, diff summary, test exit code>
```

**What slows strong models down (leave out):**
- Pasting full file contents the worker can read directly in `-C <repo>`.
- Micromanaging line-by-line steps unless a specific API or wire format is required.
- Vague superlatives or generic filler (*"you are the world's best architect"*, *"be careful"*, *"write clean code"*).

### Template B — Weak / Small / Fast / Local Models (Structured Step-by-Step Brief)
Act as external working memory and shrink the blast radius:

```text
Single Task: <one narrow, atomic change or read-only extraction>
Target Files & Symbols:
- <path/to/file.py>: <exact function/class or line range>
- <tests/test_x.py>: <exact test class to extend>

Ordered Steps:
1. Read only the target files above and inspect <specific edge case>.
2. Add a failing regression test in <tests/test_x.py> covering <exact input -> expected output>.
3. Make the minimal edit in <path/to/file.py> without changing unrelated functions or public signatures.
4. Run `<exact command>` and report the raw exit code and test count.

Guardrails:
- Stay strictly inside Target Files; avoid adding dependencies or refactoring unrelated code.
- If anything is unclear or fails twice, stop and report the exact command output rather than guessing.

Output Format:
- Changed files + 1-line reason each
- Exact command run + pass/fail count
```

---

## 4. Cost- & Time-Aware Model Selection (With User Consent)

Inspect the user's actual environment first via `claude-subagent doctor --json` and `claude-subagent models` rather than assuming every user has paid Claude, Ollama, or OpenRouter configured.

### Matching Model Tiers to Cost, Latency, and Task Difficulty
| Tier | Typical Examples | Where It Saves Cost or Time |
|---|---|---|
| **Fast / Cheap / Local / Free** | `haiku`, local Ollama (`--provider ollama`), free OpenRouter tiers, fast web routes | Read-only repo search (`Grep`/`Glob`), log compression, mechanical batch edits, doc link audits, tightly scaffolded unit tests |
| **Balanced / Standard** | `sonnet` or mid-tier coding models | Everyday multi-file features, bug-fix + test loops, standard PR reviews |
| **Strong / Frontier** | `opus` or flagship reasoning models | Tricky concurrency/race bugs, subtle security/architecture audits, tangled merge conflicts, final high-stakes review |

When supported by the active route, `--effort low|medium|high|xhigh|max` and `--budget <usd>` offer finer latency and spend control without changing models.

### Why User Consent Comes Before Model Overrides
Knowing how to tier models lets you give smart cost/speed advice, **not** silently switch the user's route—an unapproved switch can incur unexpected API charges, burn scarce paid quota, or move local work onto a cloud endpoint the user didn't approve:
1. **Follow saved configuration by default**: Run on the persisted `defaultRoute` and honor any rules or routes already pre-approved in `policies.usagePolicy` or `policies.scenarioOverrides`.
2. **Keep defaults untouched**: Avoid passing `-m <other>` / `--provider <other>` to switch to a different or paid model—and avoid modifying `~/.config/claude-subagent/config.json`—unless the user explicitly requested or approved it.
3. **Propose switches transparently when they genuinely help**: If a different tier would save meaningful money/time (e.g., running 15 read-only scans on a fast/free model) or resolve a stubborn concurrency bug or tool-calling failure, briefly state:
   - **Target**: which worker or subtask would use the override;
   - **Proposed flag**: exact one-shot option (e.g., `-m haiku`, `-m sonnet`, or `--provider ollama`);
   - **Rationale**: concrete cost, speed, or reliability benefit;
   - **Scope**: one-shot only—saved defaults remain unchanged unless the user asks to persist a `scenarioOverride`.
   Proceed with the override only after the user agrees.

---

## 5. Integration & Closeout Checklist

- **Shared working tree**: Edits made without `-w` are already on disk—inspect `git diff` directly rather than re-applying prose snippets.
- **Worktree workers (`-w`)**: Passing tests on a worktree branch do not update the main branch. Inspect the worktree diff, merge or cherry-pick into the target branch, run integrated verification, and clean up temporary worktrees. Resuming a worktree session (`send <id>`) preserves its `worktree_path` for git reporting.
- **Dirty repos**: `claude-subagent` snapshots pre-existing dirty files before non-worktree runs (resolved from the git repo root) and reports run-delta changes. Still double-check `git status --short` and `git diff` before final delivery.
