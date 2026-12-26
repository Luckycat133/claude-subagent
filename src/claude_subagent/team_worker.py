"""Team worker context, detached runner, completion persistence, and teardown."""
from __future__ import annotations

import contextlib
import json
import os
import shlex
import subprocess
import sys
import tempfile

from .file_storage import _read_json_dict
from .process_control import (
    _is_pid_alive,
    _is_valid_pid,
    _pgid_alive,
    _terminate_pid_group,
)
from .team_audit import (
    _expand_git_change_paths,
    _is_ephemeral_worktree_artifact,
    _resolve_member_changed_files,
)
from .team_store import _teams_root_dir, _update_team, _utc_now, post_board_message

_MAX_PERSISTED_REPORT_CHARS = 8000


def _preview_report(text: str | None, max_len: int = 120) -> str:
    """Return the first non-empty stripped line of `text`, truncated cleanly to `max_len`."""
    for raw_line in str(text or "").splitlines():
        line = " ".join(raw_line.split()).strip()
        if line:
            if len(line) <= max_len:
                return line
            return line[: max(1, max_len - 3)].rstrip() + "..."
    return ""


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
        lines.append(
            f"Owned write scope: {', '.join(owns)}. Stay inside your owned paths; "
            "report needed edits outside them instead of modifying them directly."
        )
    if protected:
        lines.append(
            f"Protected shared files (coordinator-only): {', '.join(protected)}. "
            "Do not edit these directly; post requested changes to the board."
        )
    quoted_cwd = shlex.quote(cwd)
    lines.append(
        "Shared board (optional, use when coordination helps): "
        f"`claude-subagent team board {team_name} -C {quoted_cwd}` | "
        f"`claude-subagent team post {team_name} \"<msg>\" --as {member_name} -C {quoted_cwd}`"
    )
    return "\n".join(lines)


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

    applied = False

    def _mut(data: dict):
        nonlocal applied
        members = data.setdefault("members", {})
        cur = members.get(member_name)
        if cur is None:
            if run_token:
                return None
            cur = {"name": member_name}
        elif run_token and cur.get("runToken") != run_token:
            return None
        applied = True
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
        repo_cwd = data.get("cwd")
        if fields.get("changedFiles") is not None:
            prior = [
                p
                for raw in (cur.get("changedFiles") or [])
                for p in _expand_git_change_paths(str(raw))
                if not _is_ephemeral_worktree_artifact(p, repo_cwd)
            ]
            current = [
                p
                for raw in fields["changedFiles"]
                for p in _expand_git_change_paths(str(raw))
                if not _is_ephemeral_worktree_artifact(p, repo_cwd)
            ]
            cur["changedFiles"] = sorted(set(prior) | set(current))
        if cur.get("worktreePath") or cur.get("worktreeBranch"):
            cur["changedFiles"] = _resolve_member_changed_files(
                cur, base_head=data.get("baseHead"), repo_cwd=repo_cwd
            )
        report_text = str(fields.get("result") or "").strip()
        cur["lastReport"] = report_text[:_MAX_PERSISTED_REPORT_CHARS] if report_text else None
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
    if applied and isinstance(updated_member, dict):
        sess_label = f"#{updated_member['sessionId']}" if updated_member.get("sessionId") is not None else "-"
        changed_n = len(updated_member.get("changedFiles") or [])
        summary = f"Finished ({final_status}, session {sess_label}, {changed_n} file(s) changed)."
        preview = _preview_report(updated_member.get("lastReport"), max_len=120)
        if preview:
            summary += f" — {preview}"
        if updated_member.get("note"):
            summary += f" Note: {updated_member['note']}"
        with contextlib.suppress(OSError, ValueError):
            post_board_message(team_dir, member_name, summary)
        return updated_member
    return None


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


def _launch_detached_member(
    team_dir: str,
    member_slug: str,
    run_token: str,
    spec: dict,
    board_message: str,
    spawn_fn=None,
) -> tuple[dict | None, int, str]:
    spawn = _spawn_detached_worker if spawn_fn is None else spawn_fn
    pid, log_path = spawn(team_dir, member_slug, spec)

    def _set_pid(data: dict):
        m = data["members"][member_slug]
        if m.get("status") == "running" and m.get("runToken") == run_token:
            m["workerPid"] = pid
        m["logPath"] = log_path
        return dict(m)

    member_rec = _update_team(team_dir, _set_pid)
    post_board_message(team_dir, "coordinator", board_message.format(pid=pid, log_path=log_path))
    return member_rec, pid, log_path


def _is_trusted_worker_spec_path(spec_path: str) -> bool:
    """Ensure `team _worker` only consumes/unlinks regular `.json` files inside `<teams_root>/.../runs/`."""
    if not spec_path or not spec_path.endswith(".json"):
        return False
    if os.path.islink(spec_path) or not os.path.isfile(spec_path):
        return False
    real_spec = os.path.realpath(spec_path)
    real_root = os.path.realpath(_teams_root_dir())
    try:
        if os.path.commonpath([real_root, real_spec]) != real_root:
            return False
    except ValueError:
        return False
    return os.path.basename(os.path.dirname(real_spec)) == "runs"


def _run_detached_worker_spec(spec_path: str) -> int:
    """Validate, consume, and execute a single detached worker spec file."""
    from . import cli

    if not _is_trusted_worker_spec_path(spec_path):
        return 2
    spec = _read_json_dict(spec_path)
    if not (
        isinstance(spec, dict)
        and isinstance(spec.get("teamDir"), str)
        and isinstance(spec.get("member"), str)
        and isinstance(spec.get("execKwargs"), dict)
    ):
        return 2
    with contextlib.suppress(OSError):
        os.unlink(spec_path)

    team_dir = spec["teamDir"]
    member_slug = spec["member"]
    run_token = spec.get("runToken")
    exec_kwargs = dict(spec["execKwargs"])
    try:
        rc, out_json = cli.execute_subagent(**exec_kwargs, json_output=True)
        fields = _extract_outcome_fields(out_json)
        _persist_member_completion(team_dir, member_slug, exit_code=rc, fields=fields, run_token=run_token)
        final_text = fields.get("result") or fields.get("error")
        if final_text:
            print(f"\n--- [{member_slug}] final output (exit={rc}) ---\n{final_text}", flush=True)
        return rc
    except (OSError, RuntimeError, ValueError, TypeError) as exc:  # pragma: no cover - defensive crash guard
        _persist_member_completion(
            team_dir,
            member_slug,
            exit_code=1,
            fields={},
            error_note=f"worker error: {exc}",
            run_token=run_token,
        )
        return 1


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
