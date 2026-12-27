"""CLI handlers and router for the multi-session Team Control Plane.

Storage/board locking lives in `team_store.py`, git/contract auditing in `team_audit.py`,
and worker execution/lifecycle in `team_worker.py`.
"""
from __future__ import annotations

from .team_audit import (  # noqa: F401
    _expand_git_change_paths,
    _git_committed_files_since,
    _git_uncommitted_files,
    _is_ephemeral_worktree_artifact,
    _match_path_rule,
    _resolve_member_changed_files,
    audit_team_contracts,
    cleanup_clean_worktrees,
    find_dirty_worktrees,
)
from .team_cmds_lifecycle import (
    _cmd_close,
    _cmd_init,
    _cmd_list,
    _cmd_send,
    _cmd_spawn,
    _cmd_status,
    _cmd_stop,
    _cmd_worker,
)
from .team_cmds_ops import (
    _cmd_board,
    _cmd_check,
    _cmd_diff,
    _cmd_logs,
    _cmd_merge,
    _cmd_post,
    _cmd_up,
    _cmd_wait,
    _cmd_watch,
    _cmd_webui,  # noqa: F401
)
from .team_merge import collect_team_diffs, merge_team_members  # noqa: F401
from .team_store import (  # noqa: F401
    _board_path,
    _is_member_pid_live,
    _load_team,
    _parse_csv_list,
    _team_json_path,
    _team_lock_path,
    _teams_root_dir,
    _update_team,
    _utc_now,
    _workspace_teams_dir,
    extract_mentions,
    get_team_dir,
    post_board_message,
    read_board_messages,
    reconcile_team_state,
    reset_board_file,
    validate_team_identifier,
)
from .team_ui import run_team_ui  # noqa: F401
from .team_up import load_team_spec, run_team_up  # noqa: F401
from .team_watch import run_team_watch  # noqa: F401
from .team_worker import (  # noqa: F401
    _build_team_system_context,
    _extract_outcome_fields,
    _launch_detached_member,
    _persist_member_completion,
    _preview_report,
    _run_detached_worker_spec,
    _spawn_detached_worker,
    _stop_member,
)


def handle_team(argv: list) -> int:
    from . import cli

    subcommands = {
        "init": _cmd_init,
        "up": _cmd_up,
        "list": _cmd_list,
        "spawn": _cmd_spawn,
        "send": _cmd_send,
        "watch": _cmd_watch,
        "status": _cmd_status,
        "logs": _cmd_logs,
        "board": _cmd_board,
        "post": _cmd_post,
        "wait": _cmd_wait,
        "check": _cmd_check,
        "diff": _cmd_diff,
        "merge": _cmd_merge,
        "stop": _cmd_stop,
        "close": _cmd_close,
        "_worker": _cmd_worker,
    }
    if not argv or argv[0] in ("-h", "--help"):
        print(
            "Usage: claude-subagent team <subcommand> [options]\n\n"
            "Subcommands:\n"
            "  init <team> [-C dir] [--goal ...] [--protect a,b]     Initialize a workspace team\n"
            "  up <spec.json|-> [-C dir] [--wait|--watch] [--dry-run] Launch a full team from a JSON spec\n"
            "  spawn <team> <member> \"<brief>\" [-w] [--owns ...] [--bg]  Spawn a named teammate\n"
            "  send <team> <member> \"<message>\" [--bg]               Resume a teammate's session\n"
            "  watch <team> [-C dir] [--once] [--interval 0.5]        Live terminal dashboard for a team\n"
            "  status <team> [-C dir] [--json]                        Show live roster, diff counts & report preview\n"
            "  logs <team> <member> [--raw] [--tail N] [--json]       Inspect a teammate's report & background log\n"
            "  board <team> [--since N] [--limit N]                   Read shared message board\n"
            "  post <team> \"<message>\" [--as sender]                  Post to shared board\n"
            "  wait <team> [--member M] [--since N] [--any]           Wait for members or board posts\n"
            "  check <team> [-C dir] [--json]                         Audit ownership, protected paths & overlaps\n"
            "  diff <team> [member] [--stat] [--json]                 Inspect member worktree/branch diffs\n"
            "  merge <team> [member] [--auto-commit] [--cleanup]      Merge member worktree branches into HEAD\n"
            "  stop <team> [member]                                   Stop one or all running teammates\n"
            "  close <team> [--cleanup-worktrees] [--force]           Close team (guards dirty worktrees)\n"
            "  list [-C dir] [--all]                                  List workspace teams"
        )
        return 0

    sub_idx = None
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok in subcommands:
            sub_idx = i
            break
        if tok in ("-C", "--cwd", "--workspace"):
            i += 2
            continue
        if tok.startswith(("--cwd=", "--workspace=")) or tok in ("--json", "--all", "-q", "--quiet"):
            i += 1
            continue
        break

    if sub_idx is None:
        as_json = "--json" in argv
        return cli._print_cli_error(f"Error: Unknown team subcommand '{argv[0]}'. Run `claude-subagent team --help`.", as_json=as_json)
    sub = argv[sub_idx]
    rest = list(argv[:sub_idx]) + list(argv[sub_idx + 1:])
    return subcommands[sub](rest)
