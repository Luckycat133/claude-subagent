"""CLI handlers and router for the multi-session Team Control Plane.

Storage/board locking lives in `team_store.py`, git/contract auditing in `team_audit.py`,
and worker execution/lifecycle in `team_worker.py`.
"""
from __future__ import annotations

import argparse
import contextlib
import os
import re
import sys
import time

from . import terminal_ui as tui
from .file_storage import (
    normalize_workspace,
)
from .team_audit import (
    _expand_git_change_paths,  # noqa: F401
    _git_committed_files_since,  # noqa: F401
    _git_uncommitted_files,  # noqa: F401
    _is_ephemeral_worktree_artifact,  # noqa: F401
    _match_path_rule,  # noqa: F401
    _resolve_member_changed_files,  # noqa: F401
    audit_team_contracts,
)
from .team_cmds_lifecycle import _resolve_team_request
from .team_merge import collect_team_diffs, merge_team_members
from .team_store import (
    _board_path,  # noqa: F401
    _parse_csv_list,
    _teams_root_dir,  # noqa: F401
    _workspace_teams_dir,
    extract_mentions,  # noqa: F401
    post_board_message,
    read_board_messages,
    reconcile_team_state,
    validate_team_identifier,
)
from .team_ui import run_team_ui
from .team_up import load_team_spec, run_team_up
from .team_watch import run_team_watch
from .team_worker import (
    _preview_report,
)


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
