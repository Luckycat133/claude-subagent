"""CLI argument parser and shared option constants for claude-subagent."""

import argparse
import math
import os

from . import __version__
from .configuration import EFFORT_LEVELS

TOOL_PRESETS = {
    "coding": "Bash,Edit,Read,Write,Grep,Glob",
    "readonly": "Read,Grep,Glob",
}

PERMISSION_MODES = ["bypassPermissions", "acceptEdits", "default", "plan", "dontAsk", "auto"]
DELEGATION_MODES = ["proactive", "ask-first", "explicit-only"]
FOLLOWUP_VERBS = ("send", "reply", "followup", "resume", "fork")


def _non_negative_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected non-negative integer, got {value!r}") from exc
    if parsed < 0:
        raise argparse.ArgumentTypeError(f"expected non-negative integer, got {value!r}")
    return parsed


def _finite_non_negative_float(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected finite non-negative number, got {value!r}") from exc
    if not math.isfinite(parsed) or parsed < 0:
        raise argparse.ArgumentTypeError(f"expected finite non-negative number, got {value!r}")
    return parsed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="claude-subagent",
        description=(
            "Native-grade Claude Code subagent runner with target-workspace session binding, "
            "flexible model selection, live progress streaming, and git worktree isolation.\n\n"
            "Quick commands:\n"
            "  claude-subagent \"<task>\"                        Spawn in current dir (or pass -C <dir>)\n"
            "  claude-subagent -C <dir> \"<task>\"               Spawn bound to target workspace <dir>\n"
            "  claude-subagent -m <model> \"<task>\"             One-shot model override (keeps default otherwise)\n"
            "  claude-subagent -w \"<task>\"                     Spawn in an isolated git worktree\n"
            "  claude-subagent --readonly \"<task>\"             Spawn a read-only scout/reviewer\n"
            "  claude-subagent --agents <json-or-file> \"<goal>\" Run a native Claude Code Lead with typed subagents\n"
            "  claude-subagent team init|spawn|status|board|wait|check|close  Coordinate multi-session teams\n"
            "  claude-subagent tui [team] [-C dir]              Interactive terminal UI (TUI) for live teams\n"
            "  claude-subagent webui [team] [-C dir] [--port N] Local browser Web UI (alias: dashboard)\n"
            "  claude-subagent send <id> \"<message>\"           Continue session #id in target workspace\n"
            "  claude-subagent fork <id> \"<message>\"           Branch session #id into a new #id\n"
            "  claude-subagent ps [--all] [--native] [--prune] List or prune workspace sessions\n"
            "  claude-subagent show|stop|rm <id>                Inspect, stop, or remove session #id\n"
            "  claude-subagent models [--json]                  List saved default, native aliases & crouter models\n"
            "  claude-subagent doctor [--json]                  Check config, binaries & workspace sessions\n"
            "  claude-subagent setup | config | sessions"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("positionals", nargs="*", help="Task prompt (positional shorthand for -p/--prompt)")
    parser.add_argument("-V", "--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("-p", "--prompt", default=None, help="Task prompt, file path, or '-' to read from stdin")
    parser.add_argument("-l", "--list", "--list-sessions", dest="list_sessions", action="store_true", help="List numbered subagent sessions for the target workspace")
    parser.add_argument("--delete-session", default=None, help="Remove a session entry by number (e.g. 1 or #1) or UUID")
    parser.add_argument("--clear-sessions", action="store_true", help="Clear all recorded session entries for the target workspace")
    parser.add_argument("--provider", default=None, help="One-shot provider override (bypasses persisted default; use 'claude' for native Anthropic)")
    parser.add_argument("-m", "--model", default=None, help="One-shot model override (auto-routes native sonnet/opus/haiku/fable/claude-*, else inherits default provider)")
    parser.add_argument("--fallback-model", default=None, help="Comma-separated fallback model(s) passed to Claude --fallback-model")
    parser.add_argument("--allow-unconfigured", action="store_true", help="Bypass the first-run setup gate for a one-off invocation")
    parser.add_argument("-C", "--cwd", "--workspace", dest="cwd", default=os.getcwd(), help="Target workspace directory (sessions #1, #2 bind to this folder)")
    parser.add_argument("-r", "--resume", default=None, help="Resume session by number (e.g. -r 1 or -r #2), or UUID")
    parser.add_argument("-c", "--continue-session", action="store_true", help="Continue the most recent session in the target workspace")
    parser.add_argument("--fork", "--fork-session", dest="fork_session", action="store_true", help="When used with -r, -c, or fork verb, branch into a new numbered session (--fork-session)")
    parser.add_argument("--ephemeral", "--no-session-persistence", dest="ephemeral", action="store_true", help="Skip saving session transcript and registry entry (--no-session-persistence)")
    parser.add_argument("-w", "--worktree", nargs="?", const=True, default=None, help="Create or use a git worktree for isolated execution (optional branch/worktree name)")
    parser.add_argument("-n", "--name", "--title", dest="title", default=None, help="Custom display title for this session (auto-derived from prompt if omitted)")
    parser.add_argument("--agent", default=None, help="Invoke a specific Claude Code agent definition (from ~/.claude/agents/ or .claude/agents/)")
    parser.add_argument("--agents", default=None, help="JSON object string or path to a JSON file defining custom Claude Code subagents (--agents)")
    parser.add_argument("--forward-subagent-text", action="store_true", help="Forward nested subagent text/activity in stream-json output (auto-enabled with --agents)")
    parser.add_argument("--role", choices=["research", "review", "implement"], default=None, help="Quick role preset (maps to workflow-researcher/reviewer/implementer or readonly fallback)")
    parser.add_argument("-R", "--readonly", action="store_true", help="Read-only shorthand (equivalent to --allowed-tools readonly)")
    parser.add_argument("--effort", default=None, choices=list(EFFORT_LEVELS), help="Reasoning effort level for this session")
    parser.add_argument("--permission-mode", default=None, choices=PERMISSION_MODES, help="Claude Code permission mode override (default from config or bypassPermissions)")
    parser.add_argument("--budget", type=_finite_non_negative_float, default=None, help="Max budget in USD (e.g. 0.50)")
    parser.add_argument("--timeout", type=_non_negative_int, default=None, help="Optional command timeout in seconds (default: none / unlimited; pass 0 to disable)")
    parser.add_argument("--max-output-chars", type=_non_negative_int, default=None, help="Optional cap on delivery report length in chars (default: unlimited)")
    parser.add_argument("--allowed-tools", default=None, help="Optional comma-separated tool whitelist or preset ('coding', 'readonly')")
    parser.add_argument("--tools", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--disallowed-tools", default=None, help="Optional comma-separated tools to deny (passed to --disallowedTools)")
    parser.add_argument("--add-dir", action="append", default=None, help="Additional directory to grant tool access to (repeatable)")
    parser.add_argument("--append-system-prompt", default=None, help="Append instructions to the default Claude Code system prompt")
    parser.add_argument("--json-schema", default=None, help="JSON Schema string or path to a schema file for structured output (--json-schema)")
    parser.add_argument("--bare", action="store_true", help="Minimal mode: pass native --bare (skips hooks, plugins, and settings)")
    parser.add_argument("--strict-mcp", "--strict-mcp-config", dest="strict_mcp", action="store_true", help="Opt in to --strict-mcp-config (native Claude Code MCPs load by default)")
    parser.add_argument("--with-mcp", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--mcp-config", action="append", default=None, help="Load specific MCP config JSON file or string (repeatable, implies --strict-mcp-config)")
    parser.add_argument("--chrome", dest="chrome", action="store_true", default=None, help="Optional one-shot override: enable Claude in Chrome (native setting inherited by default)")
    parser.add_argument("--no-chrome", dest="chrome", action="store_false", help="Optional one-shot override: disable Claude in Chrome (native setting inherited by default)")
    parser.add_argument("-q", "--quiet", action="store_true", help="Suppress live progress lines emitted to stderr")
    parser.add_argument("--json", dest="json_output", action="store_true", help="Emit structured machine-readable JSON delivery envelope to stdout")
    parser.add_argument("--raw-json", action="store_true", help="Print raw Claude JSON result payload instead of formatted report")
    parser.add_argument("--dry-run", action="store_true", help="Print resolved route & command as JSON without invoking Claude")
    return parser
