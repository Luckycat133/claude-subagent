"""Shell completion script generator for claude-subagent."""
from __future__ import annotations

import argparse
import sys

SUPPORTED_SHELLS = ("bash", "zsh", "fish")

TOP_LEVEL_COMMANDS = (
    "run",
    "team",
    "send",
    "reply",
    "followup",
    "resume",
    "fork",
    "ps",
    "list",
    "show",
    "stop",
    "rm",
    "close",
    "clear",
    "sessions",
    "models",
    "doctor",
    "setup",
    "config",
    "completion",
    "tui",
    "webui",
    "dashboard",
)

TEAM_SUBCOMMANDS = (
    "init",
    "up",
    "spawn",
    "send",
    "watch",
    "status",
    "logs",
    "board",
    "post",
    "wait",
    "check",
    "diff",
    "merge",
    "stop",
    "close",
    "list",
)

KEY_FLAGS = (
    "-C",
    "--cwd",
    "--workspace",
    "-p",
    "--prompt",
    "-m",
    "--model",
    "--provider",
    "--effort",
    "-w",
    "--worktree",
    "-R",
    "--readonly",
    "--bg",
    "--background",
    "--dry-run",
    "--json",
    "-q",
    "--quiet",
    "--all",
    "--stat",
    "--strategy",
    "--auto-commit",
    "--cleanup",
    "--cleanup-worktrees",
    "--force",
    "--skip-check",
    "--once",
    "--keep-open",
    "--interval",
    "--timeout",
    "--since",
    "--limit",
    "--any",
    "--member",
    "--tail",
    "--raw",
    "--protect",
    "--owns",
    "--goal",
    "--replace",
    "--port",
    "--no-open",
    "-h",
    "--help",
    "--version",
)


def _generate_bash() -> str:
    top_cmds = " ".join(TOP_LEVEL_COMMANDS)
    team_cmds = " ".join(TEAM_SUBCOMMANDS)
    flags = " ".join(KEY_FLAGS)
    return f"""# bash completion for claude-subagent
_claude_subagent_completions() {{
    local cur prev commands team_cmds flags
    COMPREPLY=()
    cur="${{COMP_WORDS[COMP_CWORD]}}"
    prev="${{COMP_WORDS[COMP_CWORD-1]}}"
    commands="{top_cmds}"
    team_cmds="{team_cmds}"
    flags="{flags}"

    if [[ "${{COMP_WORDS[1]}}" == "team" ]]; then
        if [[ "${{COMP_CWORD}}" -eq 2 ]]; then
            COMPREPLY=( $(compgen -W "${{team_cmds}} ${{flags}}" -- "${{cur}}") )
            return 0
        fi
        COMPREPLY=( $(compgen -W "${{team_cmds}} ${{flags}}" -- "${{cur}}") )
        return 0
    fi

    if [[ "${{COMP_CWORD}}" -eq 1 ]]; then
        COMPREPLY=( $(compgen -W "${{commands}} ${{flags}}" -- "${{cur}}") )
        return 0
    fi

    if [[ "${{cur}}" == -* ]]; then
        COMPREPLY=( $(compgen -W "${{flags}}" -- "${{cur}}") )
        return 0
    fi

    case "${{prev}}" in
        completion)
            COMPREPLY=( $(compgen -W "bash zsh fish" -- "${{cur}}") )
            return 0
            ;;
        --strategy)
            COMPREPLY=( $(compgen -W "merge squash ff-only" -- "${{cur}}") )
            return 0
            ;;
    esac
}}

complete -F _claude_subagent_completions claude-subagent
"""


def _generate_zsh() -> str:
    top_cmds = " ".join(TOP_LEVEL_COMMANDS)
    team_cmds = " ".join(TEAM_SUBCOMMANDS)
    flags = " ".join(KEY_FLAGS)
    return f"""#compdef claude-subagent

_claude_subagent() {{
    local -a commands team_cmds flags
    commands=({top_cmds})
    team_cmds=({team_cmds})
    flags=({flags})

    if (( CURRENT == 2 )); then
        _describe 'command' commands
        _describe 'flag' flags
        return 0
    fi

    if [[ "${{words[2]}}" == "team" ]]; then
        if (( CURRENT == 3 )); then
            _describe 'team subcommand' team_cmds
            return 0
        fi
        _describe 'flag' flags
        return 0
    fi

    if [[ "${{words[2]}}" == "completion" && CURRENT -eq 3 ]]; then
        compadd bash zsh fish
        return 0
    fi

    _describe 'flag' flags
}}

compdef _claude_subagent claude-subagent
"""


def _generate_fish() -> str:
    lines = [
        "# fish completion for claude-subagent",
        "complete -c claude-subagent -f",
        "complete -c claude-subagent -n '__fish_use_subcommand' -a '" + " ".join(TOP_LEVEL_COMMANDS) + "'",
        "complete -c claude-subagent -n '__fish_seen_subcommand_from team' -a '" + " ".join(TEAM_SUBCOMMANDS) + "'",
        "complete -c claude-subagent -n '__fish_seen_subcommand_from completion' -a 'bash zsh fish'",
    ]
    for flag in KEY_FLAGS:
        clean = flag.lstrip("-")
        if flag.startswith("--"):
            lines.append(f"complete -c claude-subagent -l '{clean}'")
        else:
            lines.append(f"complete -c claude-subagent -s '{clean}'")
    return "\n".join(lines) + "\n"


def generate_completion(shell: str) -> str:
    """Generate a shell completion script for bash, zsh, or fish."""
    if not isinstance(shell, str):
        raise ValueError(f"Unsupported shell: {shell!r}. Expected one of: {', '.join(SUPPORTED_SHELLS)}")
    name = shell.strip().lower()
    if name == "bash":
        return _generate_bash()
    if name == "zsh":
        return _generate_zsh()
    if name == "fish":
        return _generate_fish()
    raise ValueError(f"Unsupported shell '{shell}'. Expected one of: {', '.join(SUPPORTED_SHELLS)}")


def handle_completion(argv: list[str]) -> int:
    """CLI entry point for `claude-subagent completion <bash|zsh|fish>`."""
    parser = argparse.ArgumentParser(
        prog="claude-subagent completion",
        description="Generate shell completion scripts.",
    )
    parser.add_argument("shell", choices=list(SUPPORTED_SHELLS), help="Target shell (bash, zsh, fish)")
    args = parser.parse_args(argv)
    script = generate_completion(args.shell)
    sys.stdout.write(script)
    sys.stdout.flush()
    return 0
