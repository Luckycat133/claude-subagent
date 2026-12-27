"""CLI handlers and router for the multi-session Team Control Plane.

Storage/board locking lives in `team_store.py`, git/contract auditing in `team_audit.py`,
and worker execution/lifecycle in `team_worker.py`.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import sys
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
    cleanup_clean_worktrees,
    find_dirty_worktrees,
)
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
    from . import cli, teams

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
            spawn_fn=teams._spawn_detached_worker,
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
            spawn_fn=lambda td, mn, sp: _spawn_detached_worker(td, mn, sp),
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
