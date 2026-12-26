"""CLI handlers and router for the multi-session Team Control Plane.

Storage/board locking lives in `team_store.py`, git/contract auditing in `team_audit.py`,
and worker execution/lifecycle in `team_worker.py`.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import sys
import time
import uuid

from . import terminal_ui as tui
from .configuration import EFFORT_LEVELS
from .file_storage import (
    _file_lock,
    _read_json_dict,
    _write_json_atomic,
    normalize_workspace,
)
from .git_inspection import get_git_head
from .team_audit import (
    _expand_git_change_paths,  # noqa: F401
    _git_committed_files_since,  # noqa: F401
    _git_uncommitted_files,  # noqa: F401
    _is_ephemeral_worktree_artifact,  # noqa: F401
    _match_path_rule,  # noqa: F401
    _resolve_member_changed_files,  # noqa: F401
    audit_team_contracts,
    cleanup_clean_worktrees,
    find_dirty_worktrees,
)
from .team_merge import collect_team_diffs, merge_team_members
from .team_store import (
    _board_path,  # noqa: F401
    _is_member_pid_live,
    _load_team,
    _parse_csv_list,
    _team_json_path,
    _team_lock_path,
    _teams_root_dir,  # noqa: F401
    _update_team,
    _utc_now,
    _workspace_teams_dir,
    extract_mentions,  # noqa: F401
    get_team_dir,
    post_board_message,
    read_board_messages,
    reconcile_team_state,
    reset_board_file,
    validate_team_identifier,
)
from .team_ui import run_team_ui
from .team_up import load_team_spec, run_team_up
from .team_watch import run_team_watch
from .team_worker import (
    _build_team_system_context,
    _extract_outcome_fields,
    _launch_detached_member,
    _persist_member_completion,
    _preview_report,
    _run_detached_worker_spec,
    _spawn_detached_worker,
    _stop_member,
)


def _resolve_team_request(
    cwd: str,
    team_name: str,
    *,
    as_json: bool,
    reconcile: bool = True,
    require_active: bool = True,
    member_name: str | None = None,
) -> tuple[str | None, str | None, str | None, str | None, dict | None, int | None]:
    """Validate team/member slugs, load (optionally reconcile) team state, and enforce active guard."""
    from . import cli

    target_cwd = normalize_workspace(cwd)
    try:
        team_slug = validate_team_identifier(team_name, label="team name")
        member_slug = validate_team_identifier(member_name, label="member name") if member_name else None
    except ValueError as exc:
        return None, None, None, None, None, cli._print_cli_error(f"Error: {exc}", as_json=as_json)

    team_dir = get_team_dir(target_cwd, team_slug)
    team = reconcile_team_state(team_dir) if reconcile else _load_team(target_cwd, team_slug)[1]
    if not team:
        hint = f" Run `claude-subagent team init {team_slug}` first." if require_active else ""
        return None, None, None, None, None, cli._print_cli_error(
            f"Error: Team '{team_slug}' not found in {target_cwd}.{hint}", as_json=as_json
        )
    if require_active and team.get("status") != "active":
        return None, None, None, None, None, cli._print_cli_error(
            f"Error: Team '{team_slug}' is closed.", as_json=as_json
        )
    return target_cwd, team_slug, member_slug, team_dir, team, None


def _cmd_init(argv: list) -> int:
    from . import cli

    parser = argparse.ArgumentParser(prog="claude-subagent team init", description="Initialize a workspace-scoped team.")
    parser.add_argument("name", help="Team name (alphanumeric, '.', '_', '-')")
    parser.add_argument("-C", "--cwd", "--workspace", dest="cwd", default=os.getcwd(), help="Target workspace directory")
    parser.add_argument("--goal", default="", help="High-level team goal")
    parser.add_argument("--protect", action="append", default=None, help="Shared files/globs only coordinator may edit (repeatable or comma-separated)")
    parser.add_argument("--replace", action="store_true", help="Replace an existing team of the same name")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")
    args = parser.parse_args(argv)

    target_cwd = normalize_workspace(args.cwd)
    if not os.path.isdir(target_cwd):
        return cli._print_cli_error(f"Error: Target directory does not exist: {target_cwd}", as_json=args.as_json)
    try:
        slug = validate_team_identifier(args.name, label="team name")
    except ValueError as exc:
        return cli._print_cli_error(f"Error: {exc}", as_json=args.as_json)

    team_dir = get_team_dir(target_cwd, slug)
    os.makedirs(team_dir, exist_ok=True)
    protected = _parse_csv_list(args.protect)
    now = _utc_now()
    with _file_lock(_team_lock_path(team_dir), exclusive=True):
        existing = _read_json_dict(_team_json_path(team_dir))
        if existing and existing.get("status") == "active" and not args.replace:
            return cli._print_cli_error(
                f"Error: Active team '{slug}' already exists in {target_cwd}. Use --replace or close it first.",
                as_json=args.as_json,
            )
        if existing and args.replace:
            live_members = [
                name
                for name, m in (existing.get("members") or {}).items()
                if isinstance(m, dict) and m.get("status") == "running" and _is_member_pid_live(m)
            ]
            if live_members:
                return cli._print_cli_error(
                    f"Error: Cannot replace team '{slug}' while member(s) are still running: {', '.join(sorted(live_members))}. "
                    f"Run `claude-subagent team stop {slug}` first.",
                    as_json=args.as_json,
                )
            reset_board_file(team_dir)
            with contextlib.suppress(OSError):
                shutil.rmtree(os.path.join(team_dir, "runs"), ignore_errors=True)
        payload = {
            "name": slug,
            "slug": slug,
            "cwd": target_cwd,
            "goal": (args.goal or "").strip(),
            "baseHead": get_git_head(target_cwd),
            "protectedPaths": protected,
            "status": "active",
            "createdAt": now,
            "updatedAt": now,
            "members": {},
        }
        _write_json_atomic(_team_json_path(team_dir), payload)

    msg = f"Team `{slug}` initialized."
    if payload["goal"]:
        goal_txt = payload["goal"].rstrip(".")
        msg += f" Goal: {goal_txt}."
    if protected:
        msg += f" Protected shared paths: {', '.join(protected)}."
    first_post = post_board_message(team_dir, "system", msg)

    if args.as_json:
        print(cli._dump_json({"ok": True, "team": payload, "boardHead": first_post["seq"]}))
    else:
        print(f"Initialized team `{slug}` in {target_cwd}")
        if payload["goal"]:
            print(f"  Goal: {payload['goal']}")
        if payload["baseHead"]:
            print(f"  Base HEAD: {payload['baseHead'][:12]}")
        if protected:
            print(f"  Protected: {', '.join(protected)}")
    return 0


def _cmd_list(argv: list) -> int:
    from . import cli

    parser = argparse.ArgumentParser(prog="claude-subagent team list", description="List teams for a workspace.")
    parser.add_argument("-C", "--cwd", "--workspace", dest="cwd", default=os.getcwd(), help="Target workspace directory")
    parser.add_argument("--all", dest="show_all", action="store_true", help="Include closed teams")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")
    args = parser.parse_args(argv)

    target_cwd = normalize_workspace(args.cwd)
    root = _workspace_teams_dir(target_cwd)
    teams_list: list[dict] = []
    if os.path.isdir(root):
        for entry in sorted(os.listdir(root)):
            tdir = os.path.join(root, entry)
            if not os.path.isdir(tdir):
                continue
            data = reconcile_team_state(tdir)
            if not data or (not args.show_all and data.get("status") != "active"):
                continue
            _, head_seq = read_board_messages(tdir, limit=1)
            members = data.get("members") or {}
            running_n = sum(1 for m in members.values() if isinstance(m, dict) and m.get("status") == "running")
            teams_list.append({
                "name": data.get("name"),
                "status": data.get("status"),
                "goal": data.get("goal") or "",
                "memberCount": len(members),
                "runningCount": running_n,
                "boardHead": head_seq,
                "updatedAt": data.get("updatedAt"),
            })

    if args.as_json:
        print(cli._dump_json({"ok": True, "cwd": target_cwd, "teams": teams_list}))
        return 0
    if not teams_list:
        print(f"No {'recorded' if args.show_all else 'active'} teams found for: {target_cwd}")
        return 0
    print(f"Teams for {target_cwd}:")
    color_on = tui.use_color()
    for item in teams_list:
        goal_part = f" — {item['goal']}" if item["goal"] else ""
        status_txt = tui.ok(item["status"], enabled=color_on) if item["status"] == "active" else tui.dim(item["status"], enabled=color_on)
        print(f"  - {tui.bold(item['name'], enabled=color_on)} [{status_txt}] members={item['memberCount']} (running={item['runningCount']}) board=#{item['boardHead']}{goal_part}")
    return 0


def _cmd_spawn(argv: list) -> int:
    from . import cli

    parser = argparse.ArgumentParser(prog="claude-subagent team spawn", description="Spawn a named teammate in a team.")
    parser.add_argument("team", help="Team name")
    parser.add_argument("member", help="Member name (e.g. scout, backend, reviewer)")
    parser.add_argument("prompt_parts", nargs="*", help="Task brief (or pass -p / stdin)")
    parser.add_argument("-p", "--prompt", default=None, help="Task brief, file path, or '-' for stdin")
    parser.add_argument("-C", "--cwd", "--workspace", dest="cwd", default=os.getcwd(), help="Target workspace directory")
    parser.add_argument("--role", default=None, help="Role label (also maps research/review/implement presets)")
    parser.add_argument("--owns", action="append", default=None, help="Owned file/dir paths or globs for integration checks (repeatable/CSV)")
    parser.add_argument("-w", "--worktree", nargs="?", const=True, default=None, help="Isolate teammate in a git worktree")
    parser.add_argument("-R", "--readonly", action="store_true", help="Restrict teammate to read-only tools")
    parser.add_argument("-m", "--model", default=None, help="One-shot model override")
    parser.add_argument("--provider", default=None, help="One-shot provider override")
    parser.add_argument("--effort", default=None, choices=list(EFFORT_LEVELS), help="Reasoning effort level")
    parser.add_argument("--agent", default=None, help="Specific Claude Code agent definition")
    parser.add_argument("--agents", default=None, help="JSON object or file defining nested Claude Code subagents")
    parser.add_argument("--json-schema", default=None, help="JSON Schema string or path to a schema file for structured output")
    parser.add_argument("--bg", "--background", dest="background", action="store_true", help="Spawn asynchronously in background and return immediately")
    parser.add_argument("--dry-run", action="store_true", help="Print resolved spawn plan without executing")
    parser.add_argument("-q", "--quiet", action="store_true", help="Suppress stderr progress lines")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")
    args = parser.parse_args(argv)

    target_cwd, team_slug, member_slug, team_dir, team, err_rc = _resolve_team_request(
        args.cwd, args.team, as_json=args.as_json, reconcile=not args.dry_run, require_active=True, member_name=args.member
    )
    if err_rc is not None:
        return err_rc

    brief = args.prompt or (" ".join(args.prompt_parts) if args.prompt_parts else None)
    eff_worktree = args.worktree
    if eff_worktree is True:
        eff_worktree = f"{team_slug}-{member_slug}"
    if not brief and isinstance(eff_worktree, str) and (" " in eff_worktree or "\n" in eff_worktree or len(eff_worktree) > 40):
        brief, eff_worktree = eff_worktree, True
    if not brief and sys.stdin is not None and not sys.stdin.isatty():
        stdin_data = sys.stdin.read()
        if stdin_data and stdin_data.strip():
            brief = stdin_data
    if not brief or not brief.strip():
        return cli._print_cli_error("Error: Missing task brief for `team spawn`.", as_json=args.as_json)
    brief = cli.resolve_prompt_input(brief)

    owns = _parse_csv_list(args.owns)
    protected = list(team.get("protectedPaths") or [])
    preset_role = args.role if args.role in ("research", "review", "implement") else None
    sys_ctx = _build_team_system_context(team_slug, target_cwd, member_slug, args.role, owns, protected, team.get("goal"))

    exec_kwargs = {
        "prompt": brief,
        "cwd": target_cwd,
        "worktree": eff_worktree,
        "model": args.model,
        "provider": args.provider,
        "effort": args.effort,
        "agent": args.agent,
        "agents": args.agents,
        "json_schema": args.json_schema,
        "role": preset_role,
        "readonly": args.readonly,
        "title": f"{team_slug}/{member_slug}",
        "append_system_prompt": sys_ctx,
        "quiet": args.quiet,
    }

    if args.dry_run:
        rc, out = cli.execute_subagent(**exec_kwargs, dry_run=True, json_output=args.as_json)
        if args.as_json and rc == 0:
            print(cli._dump_json({
                "ok": True,
                "team": team_slug,
                "member": member_slug,
                "role": args.role,
                "owns": owns,
                "background": args.background,
                "plan": json.loads(out),
            }))
        else:
            print(out)
        return rc

    conflict_err = None
    run_token = uuid.uuid4().hex

    def _reserve(data: dict):
        nonlocal conflict_err
        existing = (data.get("members") or {}).get(member_slug)
        if existing and existing.get("status") == "running" and _is_member_pid_live(existing):
            conflict_err = f"Error: Member '{member_slug}' is already running (pid={existing.get('workerPid')})."
            return None
        data.setdefault("members", {})[member_slug] = {
            "name": member_slug,
            "role": args.role or ("readonly" if args.readonly else "worker"),
            "owns": owns,
            "worktree": eff_worktree if isinstance(eff_worktree, str) else (bool(eff_worktree) if eff_worktree else False),
            "worktreePath": None,
            "worktreeBranch": None,
            "readonly": bool(args.readonly),
            "model": args.model,
            "provider": args.provider,
            "pinnedModel": args.model,
            "pinnedProvider": args.provider,
            "status": "running",
            "runToken": run_token,
            "workerPid": os.getpid() if not args.background else None,
            "sessionId": None,
            "sessionUuid": None,
            "changedFiles": [],
            "lastReport": None,
            "exitCode": None,
            "logPath": None,
            "note": None,
            "updatedAt": _utc_now(),
        }
        return data["members"][member_slug]

    _update_team(team_dir, _reserve)
    if conflict_err:
        return cli._print_cli_error(conflict_err, as_json=args.as_json)

    if args.background:
        spec = {
            "mode": "spawn",
            "teamDir": team_dir,
            "team": team_slug,
            "member": member_slug,
            "cwd": target_cwd,
            "runToken": run_token,
            "execKwargs": exec_kwargs,
        }
        member_rec, pid, log_path = _launch_detached_member(
            team_dir,
            member_slug,
            run_token,
            spec,
            f"Spawned @{member_slug} in background (pid={{pid}}).",
            spawn_fn=_spawn_detached_worker,
        )
        if args.as_json:
            print(cli._dump_json({"ok": True, "team": team_slug, "member": member_rec}))
        else:
            print(f"Spawned `{member_slug}` in team `{team_slug}` (background pid={pid}, log={log_path})")
        return 0

    rc, out_json = cli.execute_subagent(**exec_kwargs, json_output=True)
    fields = _extract_outcome_fields(out_json)
    member_rec = _persist_member_completion(team_dir, member_slug, exit_code=rc, fields=fields, run_token=run_token)
    if args.as_json:
        print(cli._dump_json({"ok": rc == 0, "team": team_slug, "member": member_rec, "result": fields.get("result") or fields.get("error")}))
    else:
        print(fields.get("result") or fields.get("error") or out_json)
    return rc


def _cmd_send(argv: list) -> int:
    from . import cli

    parser = argparse.ArgumentParser(prog="claude-subagent team send", description="Send a follow-up message to a teammate's bound session.")
    parser.add_argument("team", help="Team name")
    parser.add_argument("member", help="Member name")
    parser.add_argument("message_parts", nargs="*", help="Follow-up message")
    parser.add_argument("-p", "--prompt", default=None, help="Message string, file path, or '-' for stdin")
    parser.add_argument("-C", "--cwd", "--workspace", dest="cwd", default=os.getcwd(), help="Target workspace directory")
    parser.add_argument("--bg", "--background", dest="background", action="store_true", help="Resume asynchronously in background")
    parser.add_argument("-q", "--quiet", action="store_true", help="Suppress stderr progress lines")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")
    args = parser.parse_args(argv)

    target_cwd, team_slug, member_slug, team_dir, team, err_rc = _resolve_team_request(
        args.cwd, args.team, as_json=args.as_json, reconcile=True, require_active=True, member_name=args.member
    )
    if err_rc is not None:
        return err_rc

    member = (team.get("members") or {}).get(member_slug)
    if not member:
        return cli._print_cli_error(f"Error: Member '{member_slug}' not found in team '{team_slug}'.", as_json=args.as_json)
    session_ref = member.get("sessionId") or member.get("sessionUuid")
    if session_ref is None:
        return cli._print_cli_error(f"Error: Member '{member_slug}' has no persisted session to resume.", as_json=args.as_json)

    message = args.prompt or (" ".join(args.message_parts) if args.message_parts else None)
    if not message and sys.stdin is not None and not sys.stdin.isatty():
        message = sys.stdin.read()
    if not message or not message.strip():
        return cli._print_cli_error("Error: Missing message for `team send`.", as_json=args.as_json)
    message = cli.resolve_prompt_input(message)

    sys_ctx = _build_team_system_context(
        team_slug,
        target_cwd,
        member_slug,
        member.get("role"),
        list(member.get("owns") or []),
        list(team.get("protectedPaths") or []),
        team.get("goal"),
    )
    exec_kwargs = {
        "prompt": message,
        "cwd": target_cwd,
        "resume": str(session_ref),
        "append_system_prompt": sys_ctx,
        "readonly": bool(member.get("readonly")),
        "model": member.get("pinnedModel"),
        "provider": member.get("pinnedProvider"),
        "quiet": args.quiet,
    }

    run_token = uuid.uuid4().hex
    conflict_err = None

    def _mark_running(data: dict):
        nonlocal conflict_err
        m = (data.get("members") or {}).get(member_slug)
        if not m:
            conflict_err = f"Error: Member '{member_slug}' not found in team '{team_slug}'."
            return None
        if m.get("status") == "running" and _is_member_pid_live(m):
            conflict_err = f"Error: Member '{member_slug}' is currently running (pid={m.get('workerPid')})."
            return None
        m["status"] = "running"
        m["runToken"] = run_token
        m["workerPid"] = os.getpid() if not args.background else None
        m["note"] = None
        m["updatedAt"] = _utc_now()
        return dict(m)

    _update_team(team_dir, _mark_running)
    if conflict_err:
        return cli._print_cli_error(conflict_err, as_json=args.as_json)

    if args.background:
        spec = {
            "mode": "send",
            "teamDir": team_dir,
            "team": team_slug,
            "member": member_slug,
            "cwd": target_cwd,
            "runToken": run_token,
            "execKwargs": exec_kwargs,
        }
        member_rec, pid, _ = _launch_detached_member(
            team_dir,
            member_slug,
            run_token,
            spec,
            f"Resumed @{member_slug} (session #{session_ref}) in background (pid={{pid}}).",
            spawn_fn=_spawn_detached_worker,
        )
        if args.as_json:
            print(cli._dump_json({"ok": True, "team": team_slug, "member": member_rec}))
        else:
            print(f"Resumed `{member_slug}` (session #{session_ref}) in background (pid={pid})")
        return 0

    rc, out_json = cli.execute_subagent(**exec_kwargs, json_output=True)
    fields = _extract_outcome_fields(out_json)
    member_rec = _persist_member_completion(team_dir, member_slug, exit_code=rc, fields=fields, run_token=run_token)
    if args.as_json:
        print(cli._dump_json({"ok": rc == 0, "team": team_slug, "member": member_rec, "result": fields.get("result") or fields.get("error")}))
    else:
        print(fields.get("result") or fields.get("error") or out_json)
    return rc


def _cmd_worker(argv: list) -> int:
    """Internal background worker runner invoked by `team spawn --bg` / `team send --bg`."""
    if not argv:
        return 2
    return _run_detached_worker_spec(argv[0])


def _cmd_status(argv: list) -> int:
    from . import cli

    parser = argparse.ArgumentParser(prog="claude-subagent team status", description="Inspect team roster and member states.")
    parser.add_argument("team", help="Team name")
    parser.add_argument("-C", "--cwd", "--workspace", dest="cwd", default=os.getcwd(), help="Target workspace directory")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")
    args = parser.parse_args(argv)

    _, _, _, team_dir, team, err_rc = _resolve_team_request(
        args.cwd, args.team, as_json=args.as_json, reconcile=True, require_active=False
    )
    if err_rc is not None:
        return err_rc

    recent_msgs, head_seq = read_board_messages(team_dir, limit=3)
    if args.as_json:
        print(cli._dump_json({"ok": True, "team": team, "boardHead": head_seq, "recentBoard": recent_msgs}))
        return 0

    color_on = tui.use_color()
    status_str = str(team.get("status") or "")
    status_fmt = tui.ok(status_str, enabled=color_on) if status_str == "active" else tui.dim(status_str, enabled=color_on)
    lines = [
        f"### Team `{tui.bold(team['name'], enabled=color_on)}` [{status_fmt}]",
        f"- **Workspace**: `{team['cwd']}` | **Base HEAD**: `{(team.get('baseHead') or '-')[:12]}` | **Board**: #{head_seq}",
    ]
    if team.get("goal"):
        lines.append(f"- **Goal**: {team['goal']}")
    if team.get("protectedPaths"):
        lines.append(f"- **Protected**: {', '.join(team['protectedPaths'])}")
    members = team.get("members") or {}
    if not members:
        lines.append("- **Members**: none spawned yet")
    else:
        lines.append("- **Members**:")
        for m in members.values():
            sid = f"#{m['sessionId']}" if m.get("sessionId") is not None else "-"
            owns = ", ".join(m.get("owns") or []) or "*"
            wt = m.get("worktreeBranch") or m.get("worktreePath") or (
                f"worktree-{m['worktree']}"
                if isinstance(m.get("worktree"), str) and m.get("worktree")
                else ("worktree" if m.get("worktree") else "shared")
            )
            changed_n = len(m.get("changedFiles") or [])
            model = m.get("model") or "default"
            preview = _preview_report(m.get("lastReport"), max_len=100)
            preview_part = f' | report="{preview}"' if preview else ""
            m_status = str(m.get("status") or "")
            if m_status in ("done", "completed"):
                m_fmt = tui.ok(m_status, enabled=color_on)
            elif m_status == "failed":
                m_fmt = tui.err(m_status, enabled=color_on)
            elif m_status == "running":
                m_fmt = tui.info(m_status, enabled=color_on)
            else:
                m_fmt = tui.warn(m_status, enabled=color_on)
            merged_tag = f" | {tui.ok('merged', enabled=color_on)}" if m.get("merged") else ""
            lines.append(
                f"  - `{m['name']}` ({m.get('role', 'worker')}) | state=`{m_fmt}` | "
                f"session={sid} | model=`{model}` | owns=`{owns}` | wt=`{wt}` | changed={changed_n}{merged_tag}{preview_part}"
            )
    print("\n".join(lines))
    return 0


def _read_log_tail(log_path: str | None, tail_lines: int) -> str | None:
    if not log_path or not os.path.isfile(log_path):
        return None
    try:
        with open(log_path, encoding="utf-8", errors="replace") as stream:
            lines = stream.readlines()
    except OSError:
        return None
    if tail_lines > 0 and len(lines) > tail_lines:
        lines = lines[-tail_lines:]
    return "".join(lines).rstrip("\n")


def _cmd_logs(argv: list) -> int:
    from . import cli

    parser = argparse.ArgumentParser(prog="claude-subagent team logs", description="Inspect a teammate's last report and background log.")
    parser.add_argument("team", help="Team name")
    parser.add_argument("member", help="Member name")
    parser.add_argument("-C", "--cwd", "--workspace", dest="cwd", default=os.getcwd(), help="Target workspace directory")
    parser.add_argument("--raw", action="store_true", help="Print raw background log output instead of summary report")
    parser.add_argument("--tail", type=int, default=None, help="Include last N lines of background log (default: 40 when log is shown)")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")
    args = parser.parse_args(argv)

    _, team_slug, member_slug, _, team, err_rc = _resolve_team_request(
        args.cwd, args.team, as_json=args.as_json, reconcile=True, require_active=False, member_name=args.member
    )
    if err_rc is not None:
        return err_rc

    member = (team.get("members") or {}).get(member_slug)
    if not member:
        return cli._print_cli_error(f"Error: Member '{member_slug}' not found in team '{team_slug}'.", as_json=args.as_json)

    tail_n = 40 if args.tail is None else max(0, int(args.tail))
    log_path = member.get("logPath")
    log_tail = _read_log_tail(log_path, tail_n)
    last_report = member.get("lastReport")

    if args.as_json:
        print(cli._dump_json({
            "ok": True,
            "team": team_slug,
            "member": member_slug,
            "status": member.get("status"),
            "sessionId": member.get("sessionId"),
            "changedFiles": member.get("changedFiles") or [],
            "note": member.get("note"),
            "lastReport": last_report,
            "logPath": log_path,
            "logTail": log_tail,
        }))
        return 0

    sid = f"#{member['sessionId']}" if member.get("sessionId") is not None else "-"
    changed_n = len(member.get("changedFiles") or [])
    print(f"### Team `{team_slug}` / `{member_slug}` | state=`{member.get('status')}` | session={sid} | changed={changed_n}")
    if member.get("note"):
        print(f"- **Note**: {member['note']}")
    if log_path:
        print(f"- **Log**: `{log_path}`")
    if not args.raw and last_report:
        print("\n**Last Report:**")
        print(last_report)
    if args.raw or args.tail is not None or not last_report:
        if log_tail:
            print(f"\n**Log Tail (last {tail_n} lines):**")
            print(log_tail)
        elif not last_report:
            print("\n(No report or background log recorded yet.)")
    return 0


def _cmd_board(argv: list) -> int:
    from . import cli

    parser = argparse.ArgumentParser(prog="claude-subagent team board", description="Read shared team message board.")
    parser.add_argument("team", help="Team name")
    parser.add_argument("-C", "--cwd", "--workspace", dest="cwd", default=os.getcwd(), help="Target workspace directory")
    parser.add_argument("--since", type=int, default=None, help="Return oldest messages with seq > N")
    parser.add_argument("--limit", type=int, default=20, help="Maximum messages to return (default: 20)")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")
    args = parser.parse_args(argv)

    _, team_slug, _, team_dir, _, err_rc = _resolve_team_request(
        args.cwd, args.team, as_json=args.as_json, reconcile=False, require_active=False
    )
    if err_rc is not None:
        return err_rc

    msgs, head_seq = read_board_messages(team_dir, since=args.since, limit=args.limit)
    if args.as_json:
        print(cli._dump_json({"ok": True, "team": team_slug, "boardHead": head_seq, "messages": msgs}))
        return 0
    if not msgs:
        print(f"No board messages for `{team_slug}` (head=#{head_seq}).")
        return 0
    for m in msgs:
        print(f"#{m['seq']} [{m['ts']}] {m['sender']}: {m['text']}")
    return 0


def _cmd_post(argv: list) -> int:
    from . import cli

    parser = argparse.ArgumentParser(prog="claude-subagent team post", description="Post a message to the shared team board.")
    parser.add_argument("team", help="Team name")
    parser.add_argument("message_parts", nargs="*", help="Message text")
    parser.add_argument("--as", dest="sender", default="coordinator", help="Sender label (default: coordinator)")
    parser.add_argument("-C", "--cwd", "--workspace", dest="cwd", default=os.getcwd(), help="Target workspace directory")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")
    args = parser.parse_args(argv)

    _, team_slug, _, team_dir, _, err_rc = _resolve_team_request(
        args.cwd, args.team, as_json=args.as_json, reconcile=False, require_active=True
    )
    if err_rc is not None:
        return err_rc

    text = " ".join(args.message_parts).strip()
    if not text and sys.stdin is not None and not sys.stdin.isatty():
        text = sys.stdin.read().strip()
    if not text:
        return cli._print_cli_error("Error: Board message cannot be empty.", as_json=args.as_json)

    entry = post_board_message(team_dir, args.sender, text)
    if args.as_json:
        print(cli._dump_json({"ok": True, "team": team_slug, "message": entry}))
    else:
        print(f"Posted #{entry['seq']} as {entry['sender']}: {entry['text']}")
    return 0


def _cmd_wait(argv: list) -> int:
    from . import cli

    parser = argparse.ArgumentParser(prog="claude-subagent team wait", description="Wait for running teammates or new board posts.")
    parser.add_argument("team", help="Team name")
    parser.add_argument("-C", "--cwd", "--workspace", dest="cwd", default=os.getcwd(), help="Target workspace directory")
    parser.add_argument("--member", action="append", default=None, help="Wait for specific member(s) (repeatable)")
    parser.add_argument("--since", type=int, default=None, help="Also wake when a board message with seq > N arrives")
    parser.add_argument("--any", dest="wait_any", action="store_true", help="Wake as soon as any targeted running member finishes")
    parser.add_argument("--timeout", type=float, default=None, help="Optional timeout in seconds")
    parser.add_argument("--poll-interval", type=float, default=0.5, help="Poll interval in seconds (default: 0.5)")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")
    args = parser.parse_args(argv)

    _, team_slug, _, team_dir, team, err_rc = _resolve_team_request(
        args.cwd, args.team, as_json=args.as_json, reconcile=True, require_active=True
    )
    if err_rc is not None:
        return err_rc

    targets = _parse_csv_list(args.member)
    members_map = team.get("members") or {}
    for target in targets:
        if target not in members_map:
            return cli._print_cli_error(f"Error: Member '{target}' not found in team '{team_slug}'.", as_json=args.as_json)

    initial_running = {
        name for name, m in members_map.items()
        if (not targets or name in targets) and m.get("status") == "running"
    }
    deadline = (time.monotonic() + args.timeout) if (args.timeout is not None and args.timeout >= 0) else None
    poll = max(0.05, min(float(args.poll_interval), 5.0))
    reason = "idle"
    new_msgs: list[dict] = []
    head_seq = 0

    while True:
        team = reconcile_team_state(team_dir)
        members_map = (team or {}).get("members") or {}
        if args.since is not None:
            new_msgs, head_seq = read_board_messages(team_dir, since=args.since, limit=50)
            if new_msgs:
                reason = "board_message"
                break
        still_running = {
            name for name, m in members_map.items()
            if (not targets or name in targets) and m.get("status") == "running"
        }
        if not initial_running and args.since is None:
            reason = "idle"
            break
        if initial_running:
            if args.wait_any and len(still_running) < len(initial_running):
                reason = "member_finished"
                break
            if not still_running:
                reason = "all_finished"
                break
        if deadline is not None and time.monotonic() >= deadline:
            reason = "timeout"
            break
        time.sleep(poll)

    if args.since is None:
        _, head_seq = read_board_messages(team_dir, limit=1)

    if args.as_json:
        print(cli._dump_json({
            "ok": reason != "timeout",
            "team": team_slug,
            "reason": reason,
            "boardHead": head_seq,
            "newMessages": new_msgs,
            "members": members_map,
        }))
    else:
        color_on = tui.use_color()
        reason_fmt = tui.ok(reason, enabled=color_on) if reason in ("idle", "all_finished", "member_finished", "board_message") else tui.warn(reason, enabled=color_on)
        print(f"Team `{tui.bold(team_slug, enabled=color_on)}` wait finished: {reason_fmt} (board=#{head_seq})")
        for m in members_map.values():
            changed_n = len(m.get("changedFiles") or [])
            preview = _preview_report(m.get("lastReport"), max_len=100)
            preview_part = f" — {preview}" if preview else ""
            print(f"  - {m['name']}: {m.get('status')} (exit={m.get('exitCode')}, changed={changed_n}){preview_part}")
        for msg in new_msgs:
            print(f"  board #{msg['seq']} {msg['sender']}: {msg['text']}")
    return 0 if reason != "timeout" else 1


def _cmd_check(argv: list) -> int:
    from . import cli

    parser = argparse.ArgumentParser(prog="claude-subagent team check", description="Audit file ownership, protected paths, and cross-member overlaps.")
    parser.add_argument("team", help="Team name")
    parser.add_argument("-C", "--cwd", "--workspace", dest="cwd", default=os.getcwd(), help="Target workspace directory")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")
    args = parser.parse_args(argv)

    _, team_slug, _, _, team, err_rc = _resolve_team_request(
        args.cwd, args.team, as_json=args.as_json, reconcile=True, require_active=False
    )
    if err_rc is not None:
        return err_rc

    report = audit_team_contracts(team)
    is_ok = report["ok"]
    if args.as_json:
        print(cli._dump_json({"team": team_slug, **report}))
        return 0 if is_ok else 1

    color_on = tui.use_color()
    status_word = tui.ok("CLEAN", enabled=color_on) if is_ok else tui.err("VIOLATIONS FOUND", enabled=color_on)
    lines = [f"### Integration Check: `{team_slug}` — {status_word}"]
    for name, member_info in report["members"].items():
        lines.append(f"- `{name}` ({member_info['status']}): {len(member_info['changedFiles'])} file(s) changed")
    if report["protectedViolations"]:
        lines.append("- **Protected path violations**:")
        for v in report["protectedViolations"]:
            lines.append(f"  - `{v['member']}` modified protected `{v['path']}` (rule `{v['rule']}`)")
    if report["ownershipViolations"]:
        lines.append("- **Ownership boundary violations**:")
        for v in report["ownershipViolations"]:
            lines.append(f"  - `{v['member']}` modified `{v['path']}` outside owns `{', '.join(v['owns'])}`")
    if report["overlaps"]:
        lines.append("- **Cross-member overlaps**:")
        for o in report["overlaps"]:
            lines.append(f"  - `{o['path']}` touched by {', '.join(o['members'])}")
    print("\n".join(lines))
    return 0 if is_ok else 1


def _cmd_stop(argv: list) -> int:
    from . import cli

    parser = argparse.ArgumentParser(prog="claude-subagent team stop", description="Stop one or all running teammates.")
    parser.add_argument("team", help="Team name")
    parser.add_argument("member", nargs="?", default=None, help="Optional member name (omit to stop all running members)")
    parser.add_argument("-C", "--cwd", "--workspace", dest="cwd", default=os.getcwd(), help="Target workspace directory")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")
    args = parser.parse_args(argv)

    target_cwd, team_slug, member_slug, team_dir, team, err_rc = _resolve_team_request(
        args.cwd, args.team, as_json=args.as_json, reconcile=True, require_active=True, member_name=args.member
    )
    if err_rc is not None:
        return err_rc

    members = team.get("members") or {}
    if member_slug:
        if member_slug not in members:
            return cli._print_cli_error(f"Error: Member '{member_slug}' not found in team '{team_slug}'.", as_json=args.as_json)
        targets = [(member_slug, members[member_slug])]
    else:
        targets = [(k, v) for k, v in members.items() if isinstance(v, dict)]

    results = [_stop_member(target_cwd, team_dir, k, v) for k, v in targets]
    if args.as_json:
        print(cli._dump_json({"ok": True, "team": team_slug, "stopped": results}))
    else:
        if not results:
            print(f"No members in team `{team_slug}`.")
        for r in results:
            print(f"Member `{r['member']}`: status={r['status']} (terminated={r['wasRunning']})")
    return 0


def _cmd_close(argv: list) -> int:
    from . import cli

    parser = argparse.ArgumentParser(prog="claude-subagent team close", description="Stop running members and close a team.")
    parser.add_argument("team", help="Team name")
    parser.add_argument("-C", "--cwd", "--workspace", dest="cwd", default=os.getcwd(), help="Target workspace directory")
    parser.add_argument("--cleanup-worktrees", action="store_true", help="Unlock and remove clean member git worktrees after closing")
    parser.add_argument("--force", action="store_true", help="Close even if member worktrees still have uncommitted changes")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")
    args = parser.parse_args(argv)

    target_cwd, team_slug, _, team_dir, team, err_rc = _resolve_team_request(
        args.cwd, args.team, as_json=args.as_json, reconcile=True, require_active=True
    )
    if err_rc is not None:
        return err_rc

    members = team.get("members") or {}
    stopped = [
        _stop_member(target_cwd, team_dir, name, m)
        for name, m in members.items()
        if isinstance(m, dict) and m.get("status") == "running"
    ]
    dirty_worktrees = find_dirty_worktrees(members, target_cwd)
    if dirty_worktrees and not args.force:
        msg = (
            "Refusing to close team with uncommitted changes in member worktree(s): "
            + ", ".join(f"{d['member']} ({d['dirtyFiles']} file(s) in {d['worktreePath']})" for d in dirty_worktrees)
            + ". Integrate/clean them first or pass --force."
        )
        return cli._print_cli_error(msg, as_json=args.as_json, extra={"team": team_slug, "dirtyWorktrees": dirty_worktrees})

    cleaned_worktrees = cleanup_clean_worktrees(members, target_cwd, force=args.force) if args.cleanup_worktrees else []

    def _close(data: dict):
        data["status"] = "closed"
        return data

    _update_team(team_dir, _close)
    post_board_message(team_dir, "system", f"Team `{team_slug}` closed.")
    if args.as_json:
        print(cli._dump_json({
            "ok": True,
            "team": team_slug,
            "status": "closed",
            "stopped": stopped,
            "dirtyWorktrees": dirty_worktrees,
            "cleanedWorktrees": cleaned_worktrees,
        }))
    else:
        removed_n = sum(1 for item in cleaned_worktrees if item.get("removed"))
        extra = f", cleaned {removed_n} worktree(s)" if args.cleanup_worktrees else ""
        print(f"Closed team `{team_slug}` (stopped {len(stopped)} running member(s){extra}).")
    return 0


def _cmd_diff(argv: list) -> int:
    from . import cli

    parser = argparse.ArgumentParser(prog="claude-subagent team diff", description="Inspect worktree/branch diffs for team members.")
    parser.add_argument("team", help="Team name")
    parser.add_argument("member", nargs="?", default=None, help="Optional member name")
    parser.add_argument("-C", "--cwd", "--workspace", dest="cwd", default=os.getcwd(), help="Target workspace directory")
    parser.add_argument("--stat", action="store_true", help="Show diffstat only")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")
    args = parser.parse_args(argv)

    _, team_slug, member_slug, _, team, err_rc = _resolve_team_request(
        args.cwd, args.team, as_json=args.as_json, reconcile=True, require_active=False, member_name=args.member
    )
    if err_rc is not None:
        return err_rc

    try:
        payload = collect_team_diffs(team, member_slug, stat_only=args.stat)
    except KeyError as exc:
        return cli._print_cli_error(f"Error: {exc}", as_json=args.as_json)

    if args.as_json:
        print(cli._dump_json({"team": team_slug, **payload}))
        return 0

    color_on = tui.use_color()
    print(f"### Diff: `{tui.bold(team_slug, enabled=color_on)}` (base={(payload.get('baseHead') or '-')[:12]})")
    for entry in payload.get("members") or []:
        header = f"- `{entry['member']}` [{entry['status']}] branch={entry.get('worktreeBranch') or '-'} changed={len(entry.get('changedFiles') or [])}"
        print(tui.info(header, enabled=color_on))
        if entry.get("stat"):
            print(entry["stat"])
        untracked = entry.get("untrackedFiles") or []
        if untracked and (args.stat or not entry.get("diff")):
            print(f"  untracked: {', '.join(untracked)}")
        if not args.stat and entry.get("diff"):
            print(entry["diff"].rstrip("\n"))
    return 0


def _cmd_merge(argv: list) -> int:
    from . import cli

    parser = argparse.ArgumentParser(prog="claude-subagent team merge", description="Merge member worktree branches into coordinator HEAD.")
    parser.add_argument("team", help="Team name")
    parser.add_argument("member", nargs="?", default=None, help="Optional member name")
    parser.add_argument("-C", "--cwd", "--workspace", dest="cwd", default=os.getcwd(), help="Target workspace directory")
    parser.add_argument("--strategy", choices=("merge", "squash", "ff-only"), default="merge", help="Merge strategy")
    parser.add_argument("--dry-run", action="store_true", help="Check mergeability without modifying HEAD")
    parser.add_argument("--auto-commit", action="store_true", help="Auto-commit dirty member worktrees after contract check passes")
    parser.add_argument("--cleanup", action="store_true", help="Remove clean merged worktrees and delete merged branches")
    parser.add_argument("--skip-check", action="store_true", help="Skip contract audit gate")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")
    args = parser.parse_args(argv)

    _, team_slug, member_slug, team_dir, team, err_rc = _resolve_team_request(
        args.cwd, args.team, as_json=args.as_json, reconcile=True, require_active=not args.dry_run, member_name=args.member
    )
    if err_rc is not None:
        return err_rc

    ok_merge, payload = merge_team_members(
        team,
        team_dir,
        member_slug,
        strategy=args.strategy,
        dry_run=args.dry_run,
        cleanup=args.cleanup,
        skip_check=args.skip_check,
        auto_commit=args.auto_commit,
    )
    if args.as_json:
        print(cli._dump_json({"team": team_slug, **payload}))
        return 0 if ok_merge else 1

    color_on = tui.use_color()
    if not ok_merge:
        print(tui.err(payload.get("error") or "Merge failed.", enabled=color_on))
        return 1
    if args.dry_run:
        print(tui.info(f"Dry-run merge ({args.strategy}) for `{team_slug}`:", enabled=color_on))
        for r in payload.get("results") or []:
            state = "already-merged" if r.get("alreadyMerged") else ("clean" if r.get("canMerge") else "conflict")
            ac_tag = " [would auto-commit]" if r.get("wouldAutoCommit") else ""
            print(f"  - {r['member']} ({r['branch']}): {state}{ac_tag}")
        return 0
    print(tui.ok(f"Merged `{team_slug}` ({args.strategy}):", enabled=color_on))
    for r in payload.get("results") or []:
        ac_tag = " [auto-committed]" if r.get("autoCommitted") else ""
        print(f"  - {r['member']} ({r['branch']}): {r.get('action')} -> {(r.get('mergeCommit') or '')[:12]}{ac_tag}")
    if args.cleanup and payload.get("cleanup"):
        wts = payload["cleanup"].get("worktrees") or []
        brs = payload["cleanup"].get("branches") or []
        wt_n = sum(1 for item in wts if item.get("removed"))
        br_n = sum(1 for item in brs if item.get("deleted"))
        print(tui.dim(f"  cleanup: removed {wt_n} worktree(s), deleted {br_n} branch(es)", enabled=color_on))
    return 0


def _cmd_watch(argv: list) -> int:
    parser = argparse.ArgumentParser(prog="claude-subagent team watch", description="Live terminal dashboard for a team.")
    parser.add_argument("team", nargs="?", default=None, help="Optional team name (auto-selects active/most recent team if omitted)")
    parser.add_argument("-C", "--cwd", "--workspace", dest="cwd", default=os.getcwd(), help="Target workspace directory")
    parser.add_argument("--interval", type=float, default=0.5, help="Refresh interval in seconds (default: 0.5)")
    parser.add_argument("--once", action="store_true", help="Render a single frame and exit")
    parser.add_argument("--keep-open", action="store_true", help="Keep watching even after all members settle")
    parser.add_argument("--timeout", type=float, default=None, help="Optional max watch duration in seconds")
    args = parser.parse_args(argv)

    target_cwd = normalize_workspace(args.cwd)
    team_name = args.team
    resolved_tdir: str | None = None
    if not team_name:
        ws_dir = _workspace_teams_dir(target_cwd)
        candidates: list[tuple[int, str, str, str]] = []
        if os.path.isdir(ws_dir):
            with contextlib.suppress(OSError):
                for entry in os.listdir(ws_dir):
                    tdir = os.path.join(ws_dir, entry)
                    if not os.path.isdir(tdir):
                        continue
                    try:
                        slug = validate_team_identifier(entry, label="team name")
                    except ValueError:
                        continue
                    data = reconcile_team_state(tdir)
                    if not data:
                        continue
                    active_rank = 0 if data.get("status") == "active" else 1
                    updated_at = str(data.get("updatedAt") or "")
                    candidates.append((active_rank, updated_at, slug, tdir))
        if not candidates:
            root = _teams_root_dir()
            cross_ws: list[tuple[str, str, str]] = []
            if os.path.isdir(root):
                root_real = os.path.realpath(root)
                with contextlib.suppress(OSError):
                    for ws_entry in os.listdir(root):
                        if not re.fullmatch(r"[0-9a-f]{16}", ws_entry):
                            continue
                        ws_path = os.path.join(root, ws_entry)
                        if not os.path.isdir(ws_path):
                            continue
                        for entry in os.listdir(ws_path):
                            tdir = os.path.join(ws_path, entry)
                            if not os.path.isdir(tdir):
                                continue
                            tdir_real = os.path.realpath(tdir)
                            if os.path.commonpath([root_real, tdir_real]) != root_real:
                                continue
                            try:
                                slug = validate_team_identifier(entry, label="team name")
                            except ValueError:
                                continue
                            data = reconcile_team_state(tdir)
                            if not data or data.get("status") != "active":
                                continue
                            updated_at = str(data.get("updatedAt") or "")
                            cross_ws.append((updated_at, slug, tdir))
            if not cross_ws:
                sys.stderr.write(
                    "No active teams found. Run `claude-subagent webui` to view all recent workers, or `claude-subagent ps --all`.\n"
                )
                return 1
            cross_ws.sort(key=lambda item: (item[0], item[1]), reverse=True)
            team_name, resolved_tdir = cross_ws[0][1], cross_ws[0][2]
        else:
            active_cands = [c for c in candidates if c[0] == 0]
            pool = active_cands if active_cands else candidates
            pool.sort(key=lambda item: (item[1], item[2]), reverse=True)
            team_name, resolved_tdir = pool[0][2], pool[0][3]

    if resolved_tdir is not None:
        team_dir = resolved_tdir
    else:
        assert team_name is not None
        _, _, _, team_dir, _, err_rc = _resolve_team_request(
            target_cwd, team_name, as_json=False, reconcile=False, require_active=False
        )
        if err_rc is not None:
            return err_rc
        assert team_dir is not None
    return run_team_watch(
        team_dir,
        interval=args.interval,
        once=args.once,
        keep_open=args.keep_open,
        timeout=args.timeout,
    )


def _cmd_webui(argv: list) -> int:
    parser = argparse.ArgumentParser(prog="claude-subagent webui", description="Launch local Web UI Kanban board for workspace teams & live workers.")
    parser.add_argument("team", nargs="?", default=None, help="Optional default team name to open")
    parser.add_argument("-C", "--cwd", "--workspace", dest="cwd", default=os.getcwd(), help="Target workspace directory")
    parser.add_argument("--port", type=int, default=0, help="Localhost port (default: 0 for auto)")
    parser.add_argument("--no-open", action="store_true", help="Do not auto-open browser")
    args = parser.parse_args(argv)
    if args.port < 0 or args.port > 65535:
        from . import cli
        return cli._print_cli_error("Error: --port must be between 0 and 65535.", as_json=False)
    if args.team:
        try:
            args.team = validate_team_identifier(args.team, label="team name")
        except ValueError as exc:
            from . import cli
            return cli._print_cli_error(f"Error: {exc}", as_json=False)
    return run_team_ui(args.cwd, team_name=args.team, port=args.port, open_browser=not args.no_open)


def _cmd_up(argv: list) -> int:
    from . import cli

    parser = argparse.ArgumentParser(prog="claude-subagent team up", description="Initialize a team and fan out members from a JSON spec.")
    parser.add_argument("spec", help="Path to JSON spec file, inline JSON object, or '-' for stdin")
    parser.add_argument("-C", "--cwd", "--workspace", dest="cwd", default=os.getcwd(), help="Target workspace directory")
    parser.add_argument("--replace", action="store_true", help="Replace an existing team of the same name")
    parser.add_argument("--wait", action="store_true", help="Wait for all spawned members to finish")
    parser.add_argument("--watch", action="store_true", help="Open live terminal dashboard after spawning")
    parser.add_argument("--timeout", type=float, default=None, help="Optional timeout in seconds for --wait / --watch")
    parser.add_argument("--dry-run", action="store_true", help="Validate and print resolved launch plan without executing")
    parser.add_argument("-q", "--quiet", action="store_true", help="Suppress stderr progress lines")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")
    args = parser.parse_args(argv)

    try:
        spec = load_team_spec(args.spec)
    except ValueError as exc:
        return cli._print_cli_error(f"Error: {exc}", as_json=args.as_json)
    return run_team_up(
        spec,
        args.cwd,
        replace=args.replace,
        dry_run=args.dry_run,
        wait=args.wait,
        watch=args.watch,
        timeout=args.timeout,
        quiet=args.quiet,
        as_json=args.as_json,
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
