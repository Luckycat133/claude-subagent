"""Zero-dependency multi-session Team Control Plane for claude-subagent.

Coordinates named teammates backed by independent numbered `claude-subagent` sessions:
- Atomic workspace-bound team state (`team.json`) and sequence-numbered shared board (`board.jsonl`).
- Parallel `--bg` or blocking `spawn`/`send` with peer-level team context injection.
- Event/completion `wait`, live PID reconciliation `status`, safe `stop`/`close`.
- Integration Contract Audit (`check`): protected shared paths, per-member ownership, and file overlaps.
"""
from __future__ import annotations

import argparse
import contextlib
import fnmatch
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone

from .configuration import EFFORT_LEVELS, get_config_path
from .file_storage import (
    _file_lock,
    _read_json_dict,
    _write_json_atomic,
    normalize_workspace,
)
from .git_inspection import get_git_changes, get_git_head
from .process_control import (
    _is_pid_alive,
    _is_valid_pid,
    _pgid_alive,
    _terminate_pid_group,
)

_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,47}$")
_MENTION_RE = re.compile(r"(?<![A-Za-z0-9_])@([A-Za-z0-9][A-Za-z0-9._-]{0,47})")


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def validate_team_identifier(value: str, *, label: str = "name") -> str:
    """Validate a team or member slug, rejecting traversal or empty values."""
    text = (value or "").strip()
    if not text or ".." in text or "/" in text or "\\" in text or not _NAME_RE.match(text):
        raise ValueError(
            f"Invalid {label} '{value}'. Use 1-48 chars matching [a-zA-Z0-9][a-zA-Z0-9._-]* without '..'."
        )
    return text


def _parse_csv_list(items: list[str] | None) -> list[str]:
    out: list[str] = []
    for raw in items or []:
        for part in str(raw).split(","):
            cleaned = part.strip()
            if cleaned and cleaned not in out:
                out.append(cleaned)
    return out


def _workspace_teams_dir(cwd: str) -> str:
    norm = normalize_workspace(cwd)
    ws_hash = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]
    base_dir = os.path.dirname(os.path.abspath(get_config_path()))
    return os.path.join(base_dir, "teams", ws_hash)


def get_team_dir(cwd: str, team_name: str) -> str:
    slug = validate_team_identifier(team_name, label="team name")
    return os.path.join(_workspace_teams_dir(cwd), slug)


def _team_json_path(team_dir: str) -> str:
    return os.path.join(team_dir, "team.json")


def _team_lock_path(team_dir: str) -> str:
    return os.path.join(team_dir, ".team.lock")


def _board_path(team_dir: str) -> str:
    return os.path.join(team_dir, "board.jsonl")


def _board_lock_path(team_dir: str) -> str:
    return os.path.join(team_dir, ".board.lock")


def _load_team(cwd: str, team_name: str) -> tuple[str, dict | None]:
    team_dir = get_team_dir(cwd, team_name)
    return team_dir, _read_json_dict(_team_json_path(team_dir))


def _update_team(team_dir: str, mutator):
    with _file_lock(_team_lock_path(team_dir), exclusive=True):
        data = _read_json_dict(_team_json_path(team_dir))
        if data is None:
            return None
        updated = mutator(data)
        data["updatedAt"] = _utc_now()
        _write_json_atomic(_team_json_path(team_dir), data)
        return updated if updated is not None else data


def extract_mentions(text: str) -> list[str]:
    seen: list[str] = []
    for match in _MENTION_RE.findall(text or ""):
        if match not in seen:
            seen.append(match)
    return seen


def post_board_message(team_dir: str, sender: str, text: str) -> dict:
    """Append a sequence-numbered message to `board.jsonl` under an exclusive lock."""
    body = (text or "").strip()
    if not body:
        raise ValueError("Board message cannot be empty.")
    os.makedirs(team_dir, exist_ok=True)
    bpath = _board_path(team_dir)
    with _file_lock(_board_lock_path(team_dir), exclusive=True):
        last_seq = 0
        if os.path.isfile(bpath):
            with open(bpath, "r", encoding="utf-8", errors="replace") as stream:
                for line in stream:
                    line = line.strip()
                    if not line:
                        continue
                    with contextlib.suppress(ValueError, TypeError):
                        obj = json.loads(line)
                        if isinstance(obj, dict) and isinstance(obj.get("seq"), int):
                            last_seq = max(last_seq, obj["seq"])
        entry = {
            "seq": last_seq + 1,
            "ts": _utc_now(),
            "sender": (sender or "coordinator").strip() or "coordinator",
            "mentions": extract_mentions(body),
            "text": body,
        }
        with open(bpath, "a", encoding="utf-8") as stream:
            stream.write(json.dumps(entry, ensure_ascii=False) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        return entry


def read_board_messages(team_dir: str, *, since: int | None = None, limit: int = 20) -> tuple[list[dict], int]:
    """Read messages from `board.jsonl`; returns `(messages, head_seq)`."""
    bpath = _board_path(team_dir)
    if not os.path.isfile(bpath):
        return [], 0
    items: list[dict] = []
    head_seq = 0
    with _file_lock(_board_lock_path(team_dir), exclusive=False), open(
        bpath, "r", encoding="utf-8", errors="replace"
    ) as stream:
        for line in stream:
            line = line.strip()
            if not line:
                continue
            with contextlib.suppress(ValueError, TypeError):
                obj = json.loads(line)
                if isinstance(obj, dict) and isinstance(obj.get("seq"), int):
                    head_seq = max(head_seq, obj["seq"])
                    items.append(obj)
    items.sort(key=lambda m: m["seq"])
    if since is not None:
        filtered = [m for m in items if m["seq"] > since]
        return (filtered[:limit] if limit and limit > 0 else filtered), head_seq
    if limit and limit > 0 and len(items) > limit:
        return items[-limit:], head_seq
    return items, head_seq


def _is_member_pid_live(member: dict) -> bool:
    pid = member.get("workerPid")
    if not _is_valid_pid(pid):
        return False
    return _is_pid_alive(pid) or _pgid_alive(pid)


def reconcile_team_state(team_dir: str) -> dict | None:
    """Refresh any `running` members whose background worker process has died."""
    def _mut(data: dict):
        members = data.get("members") or {}
        changed = False
        for member in members.values():
            if not isinstance(member, dict):
                continue
            if member.get("status") == "running" and not _is_member_pid_live(member):
                member["status"] = "failed"
                member["note"] = member.get("note") or "background worker exited unexpectedly"
                member["workerPid"] = None
                member["updatedAt"] = _utc_now()
                changed = True
        return changed

    with _file_lock(_team_lock_path(team_dir), exclusive=True):
        data = _read_json_dict(_team_json_path(team_dir))
        if data is None:
            return None
        if _mut(data):
            data["updatedAt"] = _utc_now()
            _write_json_atomic(_team_json_path(team_dir), data)
        return data


def _build_team_system_context(
    team_name: str,
    cwd: str,
    member_name: str,
    role: str | None,
    owns: list[str],
    protected: list[str],
    goal: str | None,
) -> str:
    lines = [
        f"Team context: you are `{member_name}`" + (f" ({role})" if role else "") + f" in team `{team_name}`.",
    ]
    if goal:
        lines.append(f"Team goal: {goal}")
    if owns:
        lines.append(f"Owned write scope: {', '.join(owns)}. Stay inside your owned paths; report needed edits outside them instead of modifying them directly.")
    if protected:
        lines.append(f"Protected shared files (coordinator-only): {', '.join(protected)}. Do not edit these directly; post requested changes to the board.")
    quoted_cwd = shlex.quote(cwd)
    lines.append(
        f"Shared board (optional, use when coordination helps): "
        f"`claude-subagent team board {team_name} -C {quoted_cwd}` | "
        f"`claude-subagent team post {team_name} \"<msg>\" --as {member_name} -C {quoted_cwd}`"
    )
    return "\n".join(lines)


def _match_path_rule(rel_path: str, pattern: str) -> bool:
    """Match a repo-relative POSIX path against a glob, exact file, or directory prefix."""
    norm_path = rel_path.replace("\\", "/").lstrip("./")
    norm_pat = pattern.replace("\\", "/").lstrip("./")
    if not norm_pat:
        return False
    if norm_pat.endswith("/"):
        return norm_path.startswith(norm_pat)
    if any(ch in norm_pat for ch in ("*", "?", "[")):
        if "/" in norm_pat:
            return fnmatch.fnmatch(norm_path, norm_pat)
        return fnmatch.fnmatch(norm_path, norm_pat) or fnmatch.fnmatch(os.path.basename(norm_path), norm_pat)
    return norm_path == norm_pat or norm_path.startswith(norm_pat + "/")


def _expand_git_change_paths(raw_path: str) -> list[str]:
    """Expand git path strings (including staged renames `old -> new`) into clean paths."""
    text = str(raw_path or "").strip()
    if not text:
        return []
    parts = text.split(" -> ", 1) if " -> " in text else [text]
    out: list[str] = []
    for part in parts:
        cleaned = part.strip()
        if len(cleaned) >= 2 and cleaned[0] == '"' and cleaned[-1] == '"':
            cleaned = cleaned[1:-1]
        if cleaned and cleaned not in out:
            out.append(cleaned)
    return out


def _extract_outcome_fields(raw_json_str: str) -> dict:
    try:
        env = json.loads(raw_json_str)
    except ValueError:
        return {}
    if not isinstance(env, dict):
        return {}
    sess = env.get("session") if isinstance(env.get("session"), dict) else {}
    route = env.get("route") if isinstance(env.get("route"), dict) else {}
    git_info = env.get("git") if isinstance(env.get("git"), dict) else {}
    raw_files = git_info.get("files") if isinstance(git_info.get("files"), list) else []
    changed_files: list[str] = []
    for item in raw_files:
        if isinstance(item, dict) and item.get("path"):
            for expanded in _expand_git_change_paths(str(item["path"])):
                if expanded not in changed_files:
                    changed_files.append(expanded)
    return {
        "ok": bool(env.get("ok")),
        "status": env.get("status"),
        "sessionId": sess.get("id"),
        "sessionUuid": sess.get("uuid"),
        "worktreePath": sess.get("worktreePath"),
        "worktreeBranch": sess.get("worktreeBranch"),
        "model": route.get("model"),
        "provider": route.get("provider"),
        "changedFiles": changed_files,
        "result": env.get("report") or env.get("result") or "",
        "error": env.get("error") or "",
    }


def _persist_member_completion(
    team_dir: str,
    member_name: str,
    *,
    exit_code: int,
    fields: dict,
    error_note: str | None = None,
    run_token: str | None = None,
) -> dict | None:
    final_status = "done" if (exit_code == 0 and fields.get("ok", True)) else "failed"
    if fields.get("status") == "stopped":
        final_status = "stopped"

    def _mut(data: dict):
        members = data.setdefault("members", {})
        cur = members.get(member_name) or {"name": member_name}
        if run_token and cur.get("runToken") and cur.get("runToken") != run_token:
            return None
        cur["status"] = final_status
        cur["workerPid"] = None
        cur["exitCode"] = exit_code
        if fields.get("sessionId") is not None:
            cur["sessionId"] = fields["sessionId"]
        if fields.get("sessionUuid"):
            cur["sessionUuid"] = fields["sessionUuid"]
        if fields.get("worktreePath"):
            cur["worktreePath"] = fields["worktreePath"]
        if fields.get("worktreeBranch"):
            cur["worktreeBranch"] = fields["worktreeBranch"]
        if fields.get("model"):
            cur["model"] = fields["model"]
        if fields.get("provider"):
            cur["provider"] = fields["provider"]
        if fields.get("changedFiles") is not None:
            prior = [p for raw in (cur.get("changedFiles") or []) for p in _expand_git_change_paths(str(raw))]
            current = [p for raw in fields["changedFiles"] for p in _expand_git_change_paths(str(raw))]
            cur["changedFiles"] = sorted(set(prior) | set(current))
        report_text = str(fields.get("result") or "").strip()
        cur["lastReport"] = report_text[:8000] if report_text else None
        if error_note:
            cur["note"] = error_note
        elif fields.get("error"):
            cur["note"] = str(fields["error"]).splitlines()[0][:200]
        else:
            cur["note"] = None
        cur["updatedAt"] = _utc_now()
        members[member_name] = cur
        return dict(cur)

    updated_member = _update_team(team_dir, _mut)
    if updated_member is not None:
        sess_label = f"#{updated_member['sessionId']}" if updated_member.get("sessionId") is not None else "-"
        changed_n = len(updated_member.get("changedFiles") or [])
        summary = f"Finished ({final_status}, session {sess_label}, {changed_n} file(s) changed)."
        if updated_member.get("note"):
            summary += f" Note: {updated_member['note']}"
        with contextlib.suppress(OSError, ValueError):
            post_board_message(team_dir, member_name, summary)
    return updated_member


def _spawn_detached_worker(team_dir: str, member_name: str, spec: dict) -> tuple[int, str]:
    runs_dir = os.path.join(team_dir, "runs")
    logs_dir = os.path.join(team_dir, "logs")
    os.makedirs(runs_dir, exist_ok=True)
    os.makedirs(logs_dir, exist_ok=True)

    fd, spec_path = tempfile.mkstemp(prefix=f"{member_name}-", suffix=".json", dir=runs_dir)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(spec, stream, ensure_ascii=False)
    log_path = os.path.join(logs_dir, f"{member_name}.log")
    cmd = [sys.executable, "-m", "claude_subagent", "team", "_worker", spec_path]
    env = os.environ.copy()
    pkg_src = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    existing_pp = env.get("PYTHONPATH", "")
    if pkg_src not in existing_pp.split(os.pathsep):
        env["PYTHONPATH"] = f"{pkg_src}{os.pathsep}{existing_pp}" if existing_pp else pkg_src

    with open(log_path, "ab") as log_f:
        proc = subprocess.Popen(
            cmd,
            cwd=spec["cwd"],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log_f,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    return proc.pid, log_path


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
        if args.replace:
            with contextlib.suppress(OSError):
                os.unlink(_board_path(team_dir))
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

    msg = f"Team `{slug}` initialized." + (f" Goal: {payload['goal']}" if payload["goal"] else "")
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
    teams: list[dict] = []
    if os.path.isdir(root):
        for entry in sorted(os.listdir(root)):
            tdir = os.path.join(root, entry)
            if not os.path.isdir(tdir):
                continue
            data = reconcile_team_state(tdir)
            if not data:
                continue
            if not args.show_all and data.get("status") != "active":
                continue
            _, head_seq = read_board_messages(tdir, limit=1)
            members = data.get("members") or {}
            running_n = sum(1 for m in members.values() if isinstance(m, dict) and m.get("status") == "running")
            teams.append({
                "name": data.get("name"),
                "status": data.get("status"),
                "goal": data.get("goal") or "",
                "memberCount": len(members),
                "runningCount": running_n,
                "boardHead": head_seq,
                "updatedAt": data.get("updatedAt"),
            })

    if args.as_json:
        print(cli._dump_json({"ok": True, "cwd": target_cwd, "teams": teams}))
        return 0
    if not teams:
        print(f"No {'recorded' if args.show_all else 'active'} teams found for: {target_cwd}")
        return 0
    print(f"Teams for {target_cwd}:")
    for t in teams:
        goal_part = f" — {t['goal']}" if t["goal"] else ""
        print(f"  - {t['name']} [{t['status']}] members={t['memberCount']} (running={t['runningCount']}) board=#{t['boardHead']}{goal_part}")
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

    target_cwd = normalize_workspace(args.cwd)
    try:
        team_slug = validate_team_identifier(args.team, label="team name")
        member_slug = validate_team_identifier(args.member, label="member name")
    except ValueError as exc:
        return cli._print_cli_error(f"Error: {exc}", as_json=args.as_json)

    team_dir, team = _load_team(target_cwd, team_slug)
    if not team:
        return cli._print_cli_error(f"Error: Team '{team_slug}' not found in {target_cwd}. Run `claude-subagent team init {team_slug}` first.", as_json=args.as_json)
    if team.get("status") != "active":
        return cli._print_cli_error(f"Error: Team '{team_slug}' is closed.", as_json=args.as_json)

    brief = args.prompt or (" ".join(args.prompt_parts) if args.prompt_parts else None)
    eff_worktree = args.worktree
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
            plan = json.loads(out)
            print(cli._dump_json({
                "ok": True,
                "team": team_slug,
                "member": member_slug,
                "role": args.role,
                "owns": owns,
                "background": args.background,
                "plan": plan,
            }))
        else:
            print(out)
        return rc

    reconcile_team_state(team_dir)
    conflict_err = None
    run_token = uuid.uuid4().hex

    def _reserve(data: dict):
        nonlocal conflict_err
        existing = (data.get("members") or {}).get(member_slug)
        if existing and existing.get("status") == "running" and _is_member_pid_live(existing):
            conflict_err = f"Error: Member '{member_slug}' is already running (pid={existing.get('workerPid')})."
            return None
        now = _utc_now()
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
            "updatedAt": now,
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
        pid, log_path = _spawn_detached_worker(team_dir, member_slug, spec)

        def _set_pid(data: dict):
            m = data["members"][member_slug]
            if m.get("status") == "running" and m.get("runToken") == run_token:
                m["workerPid"] = pid
            m["logPath"] = log_path
            return dict(m)

        member_rec = _update_team(team_dir, _set_pid)
        post_board_message(team_dir, "coordinator", f"Spawned @{member_slug} in background (pid={pid}).")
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

    target_cwd = normalize_workspace(args.cwd)
    try:
        team_slug = validate_team_identifier(args.team, label="team name")
        member_slug = validate_team_identifier(args.member, label="member name")
    except ValueError as exc:
        return cli._print_cli_error(f"Error: {exc}", as_json=args.as_json)

    team_dir = get_team_dir(target_cwd, team_slug)
    team = reconcile_team_state(team_dir)
    if not team:
        return cli._print_cli_error(f"Error: Team '{team_slug}' not found in {target_cwd}.", as_json=args.as_json)
    if team.get("status") != "active":
        return cli._print_cli_error(f"Error: Team '{team_slug}' is closed.", as_json=args.as_json)
    member = (team.get("members") or {}).get(member_slug)
    if not member:
        return cli._print_cli_error(f"Error: Member '{member_slug}' not found in team '{team_slug}'.", as_json=args.as_json)
    if member.get("status") == "running" and _is_member_pid_live(member):
        return cli._print_cli_error(f"Error: Member '{member_slug}' is currently running (pid={member.get('workerPid')}).", as_json=args.as_json)
    session_ref = member.get("sessionId") or member.get("sessionUuid")
    if session_ref is None:
        return cli._print_cli_error(f"Error: Member '{member_slug}' has no persisted session to resume.", as_json=args.as_json)

    message = args.prompt or (" ".join(args.message_parts) if args.message_parts else None)
    if not message and sys.stdin is not None and not sys.stdin.isatty():
        message = sys.stdin.read()
    if not message or not message.strip():
        return cli._print_cli_error("Error: Missing message for `team send`.", as_json=args.as_json)
    message = cli.resolve_prompt_input(message)

    exec_kwargs = {
        "prompt": message,
        "cwd": target_cwd,
        "resume": str(session_ref),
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
        pid, log_path = _spawn_detached_worker(team_dir, member_slug, spec)

        def _set_pid(data: dict):
            m = data["members"][member_slug]
            if m.get("status") == "running" and m.get("runToken") == run_token:
                m["workerPid"] = pid
            m["logPath"] = log_path
            return dict(m)

        member_rec = _update_team(team_dir, _set_pid)
        post_board_message(team_dir, "coordinator", f"Resumed @{member_slug} (session #{session_ref}) in background (pid={pid}).")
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
    from . import cli

    if not argv:
        return 2
    spec_path = argv[0]
    spec = _read_json_dict(spec_path)
    with contextlib.suppress(OSError):
        os.unlink(spec_path)
    if not spec:
        return 2
    team_dir = spec["teamDir"]
    member_slug = spec["member"]
    run_token = spec.get("runToken")
    exec_kwargs = dict(spec.get("execKwargs") or {})
    try:
        rc, out_json = cli.execute_subagent(**exec_kwargs, json_output=True)
        fields = _extract_outcome_fields(out_json)
        _persist_member_completion(team_dir, member_slug, exit_code=rc, fields=fields, run_token=run_token)
        final_text = fields.get("result") or fields.get("error")
        if final_text:
            print(f"\n--- [{member_slug}] final output (exit={rc}) ---\n{final_text}", flush=True)
        return rc
    except (OSError, RuntimeError, ValueError, TypeError) as exc:  # pragma: no cover - defensive crash guard
        _persist_member_completion(team_dir, member_slug, exit_code=1, fields={}, error_note=f"worker error: {exc}", run_token=run_token)
        return 1


def _cmd_status(argv: list) -> int:
    from . import cli

    parser = argparse.ArgumentParser(prog="claude-subagent team status", description="Inspect team roster and member states.")
    parser.add_argument("team", help="Team name")
    parser.add_argument("-C", "--cwd", "--workspace", dest="cwd", default=os.getcwd(), help="Target workspace directory")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")
    args = parser.parse_args(argv)

    target_cwd = normalize_workspace(args.cwd)
    try:
        team_slug = validate_team_identifier(args.team, label="team name")
    except ValueError as exc:
        return cli._print_cli_error(f"Error: {exc}", as_json=args.as_json)

    team_dir = get_team_dir(target_cwd, team_slug)
    team = reconcile_team_state(team_dir)
    if not team:
        return cli._print_cli_error(f"Error: Team '{team_slug}' not found in {target_cwd}.", as_json=args.as_json)
    recent_msgs, head_seq = read_board_messages(team_dir, limit=3)

    if args.as_json:
        print(cli._dump_json({"ok": True, "team": team, "boardHead": head_seq, "recentBoard": recent_msgs}))
        return 0

    lines = [
        f"### Team `{team['name']}` [{team['status']}]",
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
            wt = m.get("worktreeBranch") or m.get("worktreePath") or "shared"
            changed_n = len(m.get("changedFiles") or [])
            model = m.get("model") or "default"
            lines.append(
                f"  - `{m['name']}` ({m.get('role', 'worker')}) | state=`{m.get('status')}` | "
                f"session={sid} | model=`{model}` | owns=`{owns}` | wt=`{wt}` | changed={changed_n}"
            )
    print("\n".join(lines))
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

    target_cwd = normalize_workspace(args.cwd)
    try:
        team_slug = validate_team_identifier(args.team, label="team name")
    except ValueError as exc:
        return cli._print_cli_error(f"Error: {exc}", as_json=args.as_json)

    team_dir, team = _load_team(target_cwd, team_slug)
    if not team:
        return cli._print_cli_error(f"Error: Team '{team_slug}' not found in {target_cwd}.", as_json=args.as_json)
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

    target_cwd = normalize_workspace(args.cwd)
    try:
        team_slug = validate_team_identifier(args.team, label="team name")
    except ValueError as exc:
        return cli._print_cli_error(f"Error: {exc}", as_json=args.as_json)

    team_dir, team = _load_team(target_cwd, team_slug)
    if not team:
        return cli._print_cli_error(f"Error: Team '{team_slug}' not found in {target_cwd}.", as_json=args.as_json)
    if team.get("status") != "active":
        return cli._print_cli_error(f"Error: Team '{team_slug}' is closed.", as_json=args.as_json)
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

    target_cwd = normalize_workspace(args.cwd)
    try:
        team_slug = validate_team_identifier(args.team, label="team name")
    except ValueError as exc:
        return cli._print_cli_error(f"Error: {exc}", as_json=args.as_json)

    team_dir = get_team_dir(target_cwd, team_slug)
    team = reconcile_team_state(team_dir)
    if not team:
        return cli._print_cli_error(f"Error: Team '{team_slug}' not found in {target_cwd}.", as_json=args.as_json)
    if team.get("status") != "active":
        return cli._print_cli_error(f"Error: Team '{team_slug}' is closed.", as_json=args.as_json)

    targets = _parse_csv_list(args.member)
    members_map = team.get("members") or {}
    for t in targets:
        if t not in members_map:
            return cli._print_cli_error(f"Error: Member '{t}' not found in team '{team_slug}'.", as_json=args.as_json)

    initial_running = {
        name for name, m in members_map.items()
        if (not targets or name in targets) and m.get("status") == "running"
    }
    deadline = (time.monotonic() + args.timeout) if (args.timeout is not None and args.timeout >= 0) else None
    poll = max(0.05, min(float(args.poll_interval), 5.0))
    reason = "idle"

    while True:
        team = reconcile_team_state(team_dir)
        members_map = (team or {}).get("members") or {}
        new_msgs, head_seq = read_board_messages(team_dir, since=args.since, limit=50) if args.since is not None else ([], read_board_messages(team_dir, limit=1)[1])
        if args.since is not None and new_msgs:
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
        print(f"Team `{team_slug}` wait finished: {reason} (board=#{head_seq})")
        for m in members_map.values():
            print(f"  - {m['name']}: {m.get('status')} (exit={m.get('exitCode')}, changed={len(m.get('changedFiles') or [])})")
        for msg in new_msgs:
            print(f"  board #{msg['seq']} {msg['sender']}: {msg['text']}")
    return 0 if reason != "timeout" else 1


def _git_committed_files_since(worktree_dir: str, base_head: str | None) -> set[str]:
    if not base_head:
        return set()
    try:
        proc = subprocess.run(
            ["git", "-c", "core.quotepath=false", "diff", "--name-only", "--no-renames", "-z", f"{base_head}..HEAD"],
            cwd=worktree_dir,
            check=False,
            capture_output=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return set()
    if proc.returncode != 0 or not proc.stdout:
        return set()
    raw = proc.stdout.decode("utf-8", errors="replace")
    return {item for item in raw.split("\0") if item}


def _resolve_member_changed_files(member: dict, base_head: str | None = None) -> list[str]:
    wt = member.get("worktreePath")
    if wt and os.path.isdir(wt):
        found: set[str] = set()
        found.update(_git_committed_files_since(wt, base_head))
        _, live_files = get_git_changes(wt)
        for _, path in live_files:
            if path:
                found.update(_expand_git_change_paths(path))
        if found:
            return sorted(found)
    return sorted({p for raw in (member.get("changedFiles") or []) for p in _expand_git_change_paths(str(raw))})


def _cmd_check(argv: list) -> int:
    from . import cli

    parser = argparse.ArgumentParser(prog="claude-subagent team check", description="Audit file ownership, protected paths, and cross-member overlaps.")
    parser.add_argument("team", help="Team name")
    parser.add_argument("-C", "--cwd", "--workspace", dest="cwd", default=os.getcwd(), help="Target workspace directory")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")
    args = parser.parse_args(argv)

    target_cwd = normalize_workspace(args.cwd)
    try:
        team_slug = validate_team_identifier(args.team, label="team name")
    except ValueError as exc:
        return cli._print_cli_error(f"Error: {exc}", as_json=args.as_json)

    team_dir = get_team_dir(target_cwd, team_slug)
    team = reconcile_team_state(team_dir)
    if not team:
        return cli._print_cli_error(f"Error: Team '{team_slug}' not found in {target_cwd}.", as_json=args.as_json)

    protected = list(team.get("protectedPaths") or [])
    base_head = team.get("baseHead")
    members_report: dict[str, dict] = {}
    protected_violations: list[dict] = []
    ownership_violations: list[dict] = []
    file_writers: dict[str, list[str]] = {}

    for name, m in (team.get("members") or {}).items():
        if not isinstance(m, dict):
            continue
        files = _resolve_member_changed_files(m, base_head=base_head)
        owns = list(m.get("owns") or [])
        members_report[name] = {
            "status": m.get("status"),
            "owns": owns,
            "worktreePath": m.get("worktreePath"),
            "changedFiles": files,
        }
        for path in files:
            file_writers.setdefault(path, []).append(name)
            for pat in protected:
                if _match_path_rule(path, pat):
                    protected_violations.append({"member": name, "path": path, "rule": pat})
                    break
            if owns and not any(_match_path_rule(path, pat) for pat in owns):
                ownership_violations.append({"member": name, "path": path, "owns": owns})

    overlaps = [
        {"path": path, "members": sorted(writers)}
        for path, writers in sorted(file_writers.items())
        if len(writers) > 1
    ]
    ok = not (protected_violations or ownership_violations or overlaps)

    if args.as_json:
        print(cli._dump_json({
            "ok": ok,
            "team": team_slug,
            "protectedPaths": protected,
            "members": members_report,
            "protectedViolations": protected_violations,
            "ownershipViolations": ownership_violations,
            "overlaps": overlaps,
        }))
        return 0 if ok else 1

    status_word = "CLEAN" if ok else "VIOLATIONS FOUND"
    lines = [f"### Integration Check: `{team_slug}` — {status_word}"]
    for name, info in members_report.items():
        lines.append(f"- `{name}` ({info['status']}): {len(info['changedFiles'])} file(s) changed")
    if protected_violations:
        lines.append("- **Protected path violations**:")
        for v in protected_violations:
            lines.append(f"  - `{v['member']}` modified protected `{v['path']}` (rule `{v['rule']}`)")
    if ownership_violations:
        lines.append("- **Ownership boundary violations**:")
        for v in ownership_violations:
            lines.append(f"  - `{v['member']}` modified `{v['path']}` outside owns `{', '.join(v['owns'])}`")
    if overlaps:
        lines.append("- **Cross-member overlaps**:")
        for o in overlaps:
            lines.append(f"  - `{o['path']}` touched by {', '.join(o['members'])}")
    print("\n".join(lines))
    return 0 if ok else 1


def _stop_member(target_cwd: str, team_dir: str, member_name: str, member: dict) -> dict:
    from . import cli

    stopped_pid = False
    pid = member.get("workerPid")
    if _is_valid_pid(pid) and (_is_pid_alive(pid) or _pgid_alive(pid)):
        stopped_pid = _terminate_pid_group(pid)
    sid = member.get("sessionId")
    if sid is not None:
        with contextlib.suppress(Exception):
            cli.stop_session(target_cwd, str(sid))

    def _mut(data: dict):
        m = data.get("members", {}).get(member_name)
        if m:
            if m.get("status") == "running" or stopped_pid:
                m["status"] = "stopped"
            m["workerPid"] = None
            m["updatedAt"] = _utc_now()
            return dict(m)
        return None

    updated = _update_team(team_dir, _mut)
    return {"member": member_name, "wasRunning": stopped_pid, "status": (updated or member).get("status")}


def _cmd_stop(argv: list) -> int:
    from . import cli

    parser = argparse.ArgumentParser(prog="claude-subagent team stop", description="Stop one or all running teammates.")
    parser.add_argument("team", help="Team name")
    parser.add_argument("member", nargs="?", default=None, help="Optional member name (omit to stop all running members)")
    parser.add_argument("-C", "--cwd", "--workspace", dest="cwd", default=os.getcwd(), help="Target workspace directory")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")
    args = parser.parse_args(argv)

    target_cwd = normalize_workspace(args.cwd)
    try:
        team_slug = validate_team_identifier(args.team, label="team name")
        member_slug = validate_team_identifier(args.member, label="member name") if args.member else None
    except ValueError as exc:
        return cli._print_cli_error(f"Error: {exc}", as_json=args.as_json)

    team_dir = get_team_dir(target_cwd, team_slug)
    team = reconcile_team_state(team_dir)
    if not team:
        return cli._print_cli_error(f"Error: Team '{team_slug}' not found in {target_cwd}.", as_json=args.as_json)
    if team.get("status") != "active":
        return cli._print_cli_error(f"Error: Team '{team_slug}' is closed.", as_json=args.as_json)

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
    parser.add_argument("--force", action="store_true", help="Close even if member worktrees still have uncommitted changes")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")
    args = parser.parse_args(argv)

    target_cwd = normalize_workspace(args.cwd)
    try:
        team_slug = validate_team_identifier(args.team, label="team name")
    except ValueError as exc:
        return cli._print_cli_error(f"Error: {exc}", as_json=args.as_json)

    team_dir = get_team_dir(target_cwd, team_slug)
    team = reconcile_team_state(team_dir)
    if not team:
        return cli._print_cli_error(f"Error: Team '{team_slug}' not found in {target_cwd}.", as_json=args.as_json)
    if team.get("status") != "active":
        return cli._print_cli_error(f"Error: Team '{team_slug}' is closed.", as_json=args.as_json)

    members = team.get("members") or {}
    stopped = [
        _stop_member(target_cwd, team_dir, name, m)
        for name, m in members.items()
        if isinstance(m, dict) and m.get("status") == "running"
    ]

    dirty_worktrees: list[dict] = []
    for name, m in members.items():
        if not isinstance(m, dict):
            continue
        wt = m.get("worktreePath")
        if wt and os.path.isdir(wt) and normalize_workspace(wt) != target_cwd:
            _, files = get_git_changes(wt)
            if files:
                dirty_worktrees.append({"member": name, "worktreePath": wt, "dirtyFiles": len(files)})

    if dirty_worktrees and not args.force:
        msg = (
            "Refusing to close team with uncommitted changes in member worktree(s): "
            + ", ".join(f"{d['member']} ({d['dirtyFiles']} file(s) in {d['worktreePath']})" for d in dirty_worktrees)
            + ". Integrate/clean them first or pass --force."
        )
        return cli._print_cli_error(msg, as_json=args.as_json, extra={"team": team_slug, "dirtyWorktrees": dirty_worktrees})

    def _close(data: dict):
        data["status"] = "closed"
        return data

    _update_team(team_dir, _close)
    post_board_message(team_dir, "system", f"Team `{team_slug}` closed.")
    if args.as_json:
        print(cli._dump_json({"ok": True, "team": team_slug, "status": "closed", "stopped": stopped, "dirtyWorktrees": dirty_worktrees}))
    else:
        print(f"Closed team `{team_slug}` (stopped {len(stopped)} running member(s)).")
    return 0


def handle_team(argv: list) -> int:
    from . import cli

    subcommands = {
        "init": _cmd_init,
        "list": _cmd_list,
        "spawn": _cmd_spawn,
        "send": _cmd_send,
        "status": _cmd_status,
        "board": _cmd_board,
        "post": _cmd_post,
        "wait": _cmd_wait,
        "check": _cmd_check,
        "stop": _cmd_stop,
        "close": _cmd_close,
        "_worker": _cmd_worker,
    }
    if not argv or argv[0] in ("-h", "--help"):
        print(
            "Usage: claude-subagent team <subcommand> [options]\n\n"
            "Subcommands:\n"
            "  init <team> [-C dir] [--goal ...] [--protect a,b]     Initialize a workspace team\n"
            "  spawn <team> <member> \"<brief>\" [-w] [--owns ...] [--bg]  Spawn a named teammate\n"
            "  send <team> <member> \"<message>\" [--bg]               Resume a teammate's session\n"
            "  status <team> [-C dir] [--json]                        Show live roster & diff counts\n"
            "  board <team> [--since N] [--limit N]                   Read shared message board\n"
            "  post <team> \"<message>\" [--as sender]                  Post to shared board\n"
            "  wait <team> [--member M] [--since N] [--any]           Wait for members or board posts\n"
            "  check <team> [-C dir] [--json]                         Audit ownership, protected paths & overlaps\n"
            "  stop <team> [member]                                   Stop one or all running teammates\n"
            "  close <team> [--force]                                 Close team (guards dirty worktrees)\n"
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
