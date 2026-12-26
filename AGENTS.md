# claude-subagent
- Keep src/claude_subagent/ on Python 3.9+ standard library only. Optional agent templates live in agents/.
- Resolve executables and state via environment, PATH and XDG. Never commit personal paths, API keys or private repository names.
- With crouter --provider or --model, use --once and put -- before Claude Code flags to preserve defaults.
- Keep skills/claude-subagent/SKILL.md concise and client-neutral. Put recipes and templates in its references/ directory.
- Keep the Team Control Plane modular (`team_store.py`, `team_audit.py`, `team_merge.py`, `team_up.py`, `team_watch.py`, `team_ui.py`, `team_worker.py`, `terminal_ui.py`, `completion.py`, `teams.py`).
- Unit tests mocking `execute_subagent(..., json_output=True)` must match real `telemetry.py` envelope keys (e.g., `"report"`), and worktree checks/merges must handle locked, auto-pruned, and `.claude/worktrees/` layouts.

Before committing, run the offline suite and CLI checks.

```bash
uvx ruff check src tests scripts
python3 -m unittest discover -s tests -v
./bin/claude-subagent --version
./bin/claude-subagent --dry-run -p "smoke test"
```
