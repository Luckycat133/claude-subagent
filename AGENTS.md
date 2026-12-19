# claude-subagent
- Keep src/claude_subagent/ on Python 3.9+ standard library only. Optional agent templates live in agents/.
- Resolve executables and state via environment, PATH and XDG. Never commit personal paths, API keys or private repository names.
- With crouter --provider or --model, use --once and put -- before Claude Code flags to preserve defaults.
- Keep skills/claude-subagent/SKILL.md concise and client-neutral. Put recipes and templates in its references/ directory.

Before committing, run the offline suite and CLI checks.

```bash
python3 -m unittest discover -s tests -v
./bin/claude-subagent --version
./bin/claude-subagent --dry-run -p "smoke test"
```
