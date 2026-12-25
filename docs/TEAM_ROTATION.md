# Team Rotation & Direct Management Protocol

A lightweight **4-role rotation** for ongoing development, QA, release operations, and community distribution of `claude-subagent`. Designed to work identically for human maintainers, external agent orchestrators, and `claude-subagent` worker pools—with zero third-party tracker dependencies.

## 1. Roles & Ownership Boundaries

Each sprint assigns four distinct roles with disjoint write boundaries. Two writers never edit the same file concurrently.

| Role | Primary Focus | Exclusive Write Scope | Must Not Do |
| :--- | :--- | :--- | :--- |
| `dev-core` | Features, bug fixes, offline tests | `src/claude_subagent/*.py`, `tests/*.py` | Self-approve diffs, edit release/promo assets, commit/push unreviewed |
| `qa-verifier` | Independent code, doc & claim audit | **Read-only** (no file edits) | Patch files directly, rubber-stamp summaries without reading `git diff` |
| `ops-lead` | CI, packaging, releases, repo hygiene | `docs/`, `.github/`, release metadata (`pyproject.toml`, `CHANGELOG.md`) when scoped | Edit `src/` or `tests/`, run destructive git/remote mutations unapproved |
| `promo-growth` | Launch copy, registries, community replies | Release announcements & external channel tracker (outside `src/`/`tests/`) | Edit repo code, post to unapproved platforms, bypass auth/2FA/CAPTCHAs |

- **Coordinator / Maintainer**: Sets sprint goals, enforces boundaries, authorizes external mutations (merges, pushes, branch pruning, releases, external posts), and owns final integration.

## 2. Rotation Cadence & Anti-Silo Rules

Rotate roles at every sprint or release boundary (`v0.x.y -> v0.x.(y+1)`) using a fixed cyclic shift:

```text
dev-core  -->  qa-verifier  -->  ops-lead  -->  promo-growth  -->  dev-core
```

| Sprint | `dev-core` | `qa-verifier` | `ops-lead` | `promo-growth` |
| :--- | :--- | :--- | :--- | :--- |
| Sprint N | Member A | Member B | Member C | Member D |
| Sprint N+1 | Member D | Member A | Member B | Member C |
| Sprint N+2 | Member C | Member D | Member A | Member B |
| Sprint N+3 | Member B | Member C | Member D | Member A |

### Non-Negotiable Rules
1. **No self-approval**: The author of any code, doc, or release change never serves as `qa-verifier` for that sprint.
2. **Fresh-eye verification**: `qa-verifier` inspects actual `git diff`, files on disk, and command output—never trusting self-reported status.
3. **Full-lifecycle fluency**: Rotating across all four roles over four sprints prevents single-role silos and ensures engineers feel ops/packaging friction and ops/promo owners stay close to real CLI behavior.
4. **Bounded holdover**: A role may stay with the same owner for at most **2 consecutive sprints** only to finish an active critical fix; independent `qa-verifier` review still applies.

## 3. Direct Management Protocol

### One-Screen Sprint Board
Keep a single compact status table in the sprint thread or coordinator brief so any contributor can read full state in under 30 seconds:

```markdown
| Role | Owner | Scope / Exclusive Paths | Deliverable | Gate |
| :--- | :--- | :--- | :--- | :--- |
| `dev-core` | Member A | `src/`, `tests/` | Fix + offline regressions | Pending QA |
| `ops-lead` | Member C | `docs/`, read-only CI/repo audit | Ops audit + release check | Pending QA |
| `promo-growth` | Member D | Approved release channels | Live links + reply log | Pending QA |
| `qa-verifier` | Member B | Read-only (all tracks) | Independent sign-off | Waiting |
```

### Isolation & Peer-to-Peer Execution
- **Path isolation**: Assign non-overlapping paths on a shared working tree, or isolate parallel code tracks in separate git worktrees via `claude-subagent -w <slice>` and merge only after QA passes.
- **Read-only audit runs**: Use `--readonly` or `--role review` (`Read,Grep,Glob` only, no `Bash`) for static file and doc reviews; for shell-backed read-only audits (`git diff`, `unittest`, `gh`, `pip wheel`), pass `--allowed-tools Read,Grep,Glob,Bash --disallowed-tools Edit,Write`.
- **Direct peer loop**: Authors (`dev-core`, `ops-lead`, `promo-growth`) hand off directly to `qa-verifier`. On defects, `qa-verifier` returns exact `file:line` findings to the owning role and re-verifies after the fix. Escalate to the Coordinator only for blockers, policy/auth approvals, or final sprint sign-off.

```bash
# Example: isolated Dev writer + static/shell-backed read-only audits
claude-subagent -C /path/to/repo -w dev-sprint "Goal: <fix>. Scope: src/, tests/. Run unittest."
claude-subagent -C /path/to/repo --role review "Review docs/TEAM_ROTATION.md for hygiene and scope accuracy."
claude-subagent -C /path/to/repo --allowed-tools Read,Grep,Glob,Bash --disallowed-tools Edit,Write \
  "Audit git diff, unittest, CI runs, wheel build, and stale branches; report file:line defects."
claude-subagent -C /path/to/repo ps
```

### Lean Exit Gates
Every sprint deliverable touching the repository must pass all applicable gates before merge or release:

```bash
python3 -m py_compile src/claude_subagent/*.py tests/*.py
python3 -m unittest discover -s tests -v
./bin/claude-subagent --version
./bin/claude-subagent --dry-run -p "smoke test"
```

- **Zero runtime bloat**: `src/claude_subagent/` stays Python 3.9+ stdlib-only (`from __future__ import annotations` for PEP 604 unions) with zero third-party runtime dependencies or usage-tracker coupling.
- **Native persistence intact**: Default execution preserves Claude Code `--session-id` transcript persistence (skipped only with `--ephemeral` / `--no-session-persistence`).
- **Public-repo hygiene**: No personal filesystem paths, secrets, tokens, or private repository names in tracked files or diffs.
- **Packaging & Skill parity** (when `pyproject.toml`, `src/`, or `skills/` change):
  - Isolated wheel build succeeds (`python3 -m pip wheel --no-deps --wheel-dir <tmp> .`) and wheel installs cleanly (avoid `--no-build-isolation` on older system `setuptools`).
  - Official AgentSkills validation passes (`skills-ref validate skills/claude-subagent`).
  - Version string matches across `pyproject.toml`, `src/claude_subagent/__init__.py`, `CHANGELOG.md`, `README.md`, and `README.zh-CN.md`.

### Ops & Promo Cadence Checks
- **Ops (`ops-lead`)**: Before each release or sprint close, inspect CI matrix health, wheel/sdist build readiness, tag/release alignment, open issues/PRs, and stale remote branches (flag merged branches for authorized cleanup; triage unmerged branches before pruning).
- **Promo (`promo-growth`)**: Publish only to Coordinator-approved channels using verified repo facts, confirm live URLs after posting, monitor initial replies, and log exact URLs/blockers (e.g., pending 2FA) without bypassing auth gates.
- **Anti-Spam & Channel Cadence Guardrails**:
  - **X**: Max **1 post per day** (`>= 24h`) across the account; prefer a punchy release/feature post with a visual or terminal recording over repetitive filler threads.
  - **Reddit**: Max **1 post per subreddit per day** (`>= 24h` per subreddit); tailor copy to each community rather than spraying identical text across unrelated subs. Check post status 2–15 min after submit and immediately delete any AutoMod-removed post instead of leaving clutter.
  - **Channel priority**: Combine daily X / per-subreddit Reddit updates with durable search/directory channels (ClawHub, `skills.sh`, PyPI, Awesome lists, Hacker News / V2EX / Linux.do / Dev.to when logged in, and helpful comment replies).

## 4. Sprint Handoff Checklist (Outgoing -> Incoming)

At rotation time, each outgoing owner leaves a concise handoff note (10 lines max) covering:

- [ ] **Baseline**: Current `main` SHA, latest tag/release, and latest CI run status.
- [ ] **Shipped & Verified**: Merged diffs, exact unit test count, and verified external URLs/artifacts.
- [ ] **Carryover & Risks**: Unmerged branches, deferred P2 items, or pending manual gates (e.g., 2FA, publish approval, branch deletion).
- [ ] **Top Next Action**: 1–2 concrete priorities for the incoming owner so Sprint N+1 starts without discovery lag.
- [ ] **Clean Workspace**: `git status --short` is clean, temporary `-w` worktrees are removed, and no stray local scratch artifacts remain in the repo.

### Sprint 2 Rotation Log (`v0.4.1`)
- **Rotation (`v0.4.0` -> `v0.4.1`)**: `dev-core` <- Sprint 1 `qa-verifier` | `qa-verifier` <- Sprint 1 `dev-core` | `ops-lead` <- Sprint 1 `promo-growth` | `promo-growth` <- Sprint 1 `ops-lead`.
- **Scope**: Port `clear` concurrency guard (`03ef554`), clean `skills.sh` discovery (`--list` -> `claude-subagent` only), add `docs/assets/demo.svg`, bump `v0.4.1`, PyPI OIDC/token readiness audit, and high-intent distribution (Reddit reply, Awesome-list PRs, Show HN draft).
- **Exit Gate**: Sprint 2 QA passed (`65/65` offline tests, `skills add --list` = 1 skill, `demo.svg` visual/XML audit, PyPI wheel/sdist `twine check` pass, superseded remote branches pruned post-`v0.4.1`).

### Sprint 3 Rotation Log (`v0.4.2`)
- **Rotation (`v0.4.1` -> `v0.4.2`)**: `dev-core` <- Sprint 2 `promo-growth` | `qa-verifier` <- Sprint 2 `ops-lead` | `ops-lead` <- Sprint 2 `qa-verifier` | `promo-growth` <- Sprint 2 `dev-core`.
- **Scope**: Adversarial bug hunt & fixes (`rm latest`, UTF-8 subprocess decode resilience, git subdir/rename delta stat, `send`/`fork` trailing `-r`/`-c`, `show <unknown-uuid>`, relative `CLAUDE_SUBAGENT_CONFIG`, idle `stop` noop, `--json` error parity, `install.sh` `CLAUDE_CONFIG_DIR`), PEP 639 packaging + Node 24 Actions pins, absolute PyPI README links, and `SKILL.md` PyPI install sync.
- **Exit Gate**: `68/68` offline tests, `py_compile`, zero-warning `uv build` + `twine check`, `skills add --list` = 1 skill, pending Sprint 3 independent QA sign-off.

### Community Feedback Backlog (`v0.6.4` -> Next Sprint)
- **Headless startup & OAuth diagnostics (`r/ClaudeCode` `1yphekz`, `u/Excellent-Issue-5956`)**: Surface startup context overhead from `SessionStart` hooks / enabled plugin skill descriptions and flag OAuth-gated connectors that silently skip in headless `-p` runs inside `claude-subagent doctor` (while keeping native Claude Code as default and `--claude-args` as the opt-in escape hatch).
- **Parallel worktree integration contract (`r/codex` `1yph33l`, `u/xianfengmofanzhangfu`)**: Consider an optional lightweight integration manifest / pre-merge check enforcing base commit, per-worker file ownership, single-writer shared surfaces (lockfiles, routers, generated clients), exact test command evidence, and serial rebase + verify merges.
