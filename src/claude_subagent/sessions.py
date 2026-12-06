"""Workspace-scoped session registry, lifecycle transitions and display."""
from __future__ import annotations

import contextlib
import datetime
import hashlib
import os
import re
import uuid

from .file_storage import (
    _file_lock,
    _read_json_dict,
    _write_json_atomic,
    normalize_workspace,
    resolve_xdg_path,
)
from .process_control import (
    _is_pid_alive,
    _is_valid_pid,
    _pgid_alive,
    _terminate_pid_group,
)

TAG_STRIP = re.compile(r"<[^>]+>")


class SessionBusyError(RuntimeError):
    """An execution round still owns the requested session."""


def _utc_iso_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _local_minute_now() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M")


def get_state_dir() -> str:
    """Resolve portable session state directory (env override or XDG state dir)."""
    return resolve_xdg_path("CLAUDE_SUBAGENT_STATE_DIR", "XDG_STATE_HOME", "~/.local/state", "claude-subagent", "sessions")


def _registry_filename(path_key: str) -> str:
    return f"registry_{hashlib.md5(path_key.encode('utf-8')).hexdigest()[:12]}.json"


def get_registry_path(cwd: str) -> str:
    state_dir = get_state_dir()
    os.makedirs(state_dir, exist_ok=True)
    real_cwd = normalize_workspace(cwd)
    real_path = os.path.join(state_dir, _registry_filename(real_cwd))
    if os.path.exists(real_path):
        return real_path

    abs_cwd = os.path.abspath(cwd)
    if abs_cwd != real_cwd:
        legacy_path = os.path.join(state_dir, _registry_filename(abs_cwd))
        if os.path.exists(legacy_path):
            return legacy_path
    return real_path


def _read_registry_unlocked(reg_path: str, cwd: str) -> dict:
    real_cwd = normalize_workspace(cwd)
    data = _read_json_dict(reg_path)
    if data is not None:
        data.setdefault("cwd", real_cwd)
        if not isinstance(data.get("sessions"), list):
            data["sessions"] = []
        return data
    return {"cwd": real_cwd, "sessions": []}


def _stamp_registry_meta(reg: dict):
    reg["updated_at"] = _utc_iso_now()


def _mutate_registry(cwd: str, mutator):
    """Run `mutator(reg)` under an exclusive workspace registry lock, persisting iff mutated."""
    reg_path = get_registry_path(cwd)
    with _file_lock(reg_path + ".lock", exclusive=True):
        reg = _read_registry_unlocked(reg_path, cwd)
        mutated, result = mutator(reg)
        if mutated:
            _stamp_registry_meta(reg)
            _write_json_atomic(reg_path, reg)
        return result


def load_registry(cwd: str) -> dict:
    reg_path = get_registry_path(cwd)
    with _file_lock(reg_path + ".lock", exclusive=False):
        return _read_registry_unlocked(reg_path, cwd)


def save_registry(cwd: str, data: dict):
    reg_path = get_registry_path(cwd)
    _stamp_registry_meta(data)
    with _file_lock(reg_path + ".lock", exclusive=True):
        _write_json_atomic(reg_path, data)


def make_title(prompt: str, custom_title: str | None = None) -> str:
    """Extract a clean, human-readable title from custom_title or prompt text."""
    if custom_title and custom_title.strip():
        cleaned = re.sub(r"\s+", " ", custom_title.strip())
        return cleaned[:60] if len(cleaned) <= 60 else cleaned[:57].rstrip() + "..."

    lines = [line.strip() for line in (prompt or "").splitlines() if line.strip()]
    first_line = lines[0] if lines else "Untitled Task"
    first_line = re.sub(r"^(Goal:|Task:|Prompt:|Instructions?:|#+)\s*", "", first_line, flags=re.IGNORECASE).strip()
    first_line = TAG_STRIP.sub("", first_line).strip()
    first_line = re.sub(r"[`*~]+", "", first_line).strip()
    first_line = re.sub(r"\s+", " ", first_line).strip() or "Task"
    return first_line if len(first_line) <= 50 else first_line[:47].rstrip() + "..."


def _is_round_still_active(pid, *, is_pid_alive_fn=None, pgid_alive_fn=None) -> bool:
    pid_check = _is_pid_alive if is_pid_alive_fn is None else is_pid_alive_fn
    pgid_check = _pgid_alive if pgid_alive_fn is None else pgid_alive_fn
    return bool(pid_check(pid) or pgid_check(pid))


def _enrich_session_entry(s: dict, workspace_cwd: str | None = None) -> dict:
    entry = dict(s)
    raw_status = entry.get("status") or "completed"
    pid = entry.get("pid")
    if raw_status == "running" and _is_valid_pid(pid) and not _is_round_still_active(pid):
        entry["effective_status"] = "interrupted"
        entry["stale_pid"] = True
    else:
        entry["effective_status"] = "running" if raw_status == "running" else raw_status
        entry["stale_pid"] = False
    if workspace_cwd:
        entry["cwd"] = workspace_cwd
    return entry


def get_sessions_data(cwd: str) -> list:
    """Return session dicts enriched with effective live/stale-PID status for target workspace."""
    reg = load_registry(cwd)
    ws_cwd = reg.get("cwd") or normalize_workspace(cwd)
    return [_enrich_session_entry(s, workspace_cwd=ws_cwd) for s in reg.get("sessions", [])]


def list_all_sessions() -> list:
    """List sessions across all tracked target workspaces."""
    state_dir = get_state_dir()
    if not os.path.isdir(state_dir):
        return []
    results = []
    for fname in sorted(os.listdir(state_dir)):
        if not (fname.startswith("registry_") and fname.endswith(".json")):
            continue
        fpath = os.path.join(state_dir, fname)
        data = _read_json_dict(fpath)
        if not data or not isinstance(data.get("sessions"), list):
            continue
        ws_cwd = data.get("cwd") or ""
        for s in data["sessions"]:
            item = _enrich_session_entry(s, workspace_cwd=ws_cwd)
            item["registryPath"] = fpath
            results.append(item)
    return results


def _format_sessions_lines(sessions: list, header: str, show_cwd: bool = False) -> str:
    out = [header]
    for s in sessions:
        status = s.get("effective_status", "completed")
        if s.get("stale_pid"):
            status_label = "interrupted (stale pid)"
        elif status == "running" and s.get("pid"):
            status_label = f"running pid={s['pid']}"
        else:
            status_label = status
        wt = s.get("worktree_path")
        wt_suffix = f" | Worktree: `{wt}`" if wt else ""
        cwd_prefix = f"[`{s.get('cwd')}`] " if (show_cwd and s.get("cwd")) else ""
        updated = s.get("updated_at", s.get("created_at", "N/A"))
        out.append(
            f"- {cwd_prefix}**#{s.get('id')}** [{updated}] {s.get('title', 'Untitled')} "
            f"({status_label} | Turns: {s.get('turns', 1)} | Model: `{s.get('model', 'default')}`{wt_suffix})"
        )
    return "\n".join(out)


def get_sessions_text(cwd: str, show_all: bool = False) -> str:
    """Return human/agent-readable string listing numbered sessions."""
    real_cwd = normalize_workspace(cwd)
    if show_all:
        sessions = list_all_sessions()
        return (
            _format_sessions_lines(sessions, "### All Subagent Sessions Across Workspaces:", show_cwd=True)
            if sessions
            else "No subagent sessions recorded across any workspace."
        )
    sessions = get_sessions_data(real_cwd)
    return (
        _format_sessions_lines(sessions, f"### Subagent Sessions for `{real_cwd}`:", show_cwd=False)
        if sessions
        else f"No subagent sessions recorded for workspace: {real_cwd}"
    )


def list_sessions(cwd: str, show_all: bool = False):
    print(get_sessions_text(cwd, show_all=show_all))


def clear_sessions(cwd: str) -> int:
    """Terminate any live running session process groups and clear recorded sessions for `cwd`."""
    for entry in get_sessions_data(cwd):
        pid = entry.get("pid")
        if entry.get("status") == "running" and _is_valid_pid(pid) and _is_round_still_active(pid):
            _terminate_pid_group(pid, grace_sec=2.0)

    def _clear(reg: dict):
        count = len(reg.get("sessions", []))
        reg["sessions"] = []
        return True, count

    return _mutate_registry(cwd, _clear)


def _same_round(current: dict, observed: dict) -> bool:
    return (
        current.get("session_id") == observed.get("session_id")
        and current.get("run_token") == observed.get("run_token")
        and (current.get("status") != "running" or current.get("pid") == observed.get("pid"))
    )


def _matches_session_ref(entry: dict, ref: str, clean_ref: str | None = None) -> bool:
    norm = str(ref).lstrip("#").strip() if clean_ref is None else clean_ref
    return (norm.isdigit() and entry.get("id") == int(norm)) or entry.get("session_id") == ref


def delete_session(cwd: str, ref: str, *, expected_entry: dict | None = None) -> bool:
    """Delete a single numbered session (or UUID) from the registry for target workspace `cwd`."""
    clean_ref = str(ref).lstrip("#").strip()

    def _delete(reg: dict):
        kept, removed = [], False
        for s in reg.get("sessions", []):
            if _matches_session_ref(s, ref, clean_ref):
                if expected_entry is not None and not _same_round(s, expected_entry):
                    return False, False
                removed = True
            else:
                kept.append(s)
        if removed:
            reg["sessions"] = kept
        return removed, removed

    return _mutate_registry(cwd, _delete)


def resolve_session_entry(cwd: str, ref: str):
    """Resolve user reference (int, '#int', 'latest', or UUID) to full session dict or None."""
    sessions = load_registry(cwd).get("sessions", [])
    if not sessions:
        return {"session_id": ref, "id": None, "title": "External Session"} if (ref and len(str(ref)) > 20) else None
    if ref in (None, "latest", "AUTO"):
        return dict(sessions[-1])

    clean_ref = str(ref).lstrip("#").strip()
    matched = next((dict(s) for s in sessions if _matches_session_ref(s, ref, clean_ref)), None)
    if matched is not None:
        return matched
    return {"session_id": ref, "id": None, "title": "Custom UUID"} if len(str(ref)) > 20 else None


def resolve_session(cwd: str, ref: str) -> tuple:
    """Resolve user reference (int, '#int', 'latest', or UUID) to (session_id, numeric_id, title)."""
    entry = resolve_session_entry(cwd, ref)
    return (entry["session_id"], entry.get("id"), entry.get("title", "")) if entry else (None, None, None)


def _write_session(
    cwd, session_id, prompt, model, existing_id, custom_title, worktree_path,
    *, status, pid=None, start_turn=False, turns_override=None, last_activity=None, run_token=None,
) -> tuple:
    """Apply one registry transition under the workspace lock and publish it atomically."""
    if not session_id or session_id == "N/A":
        return None, make_title(prompt, custom_title) if custom_title else "N/A"

    now = _local_minute_now()

    def _apply(registry: dict):
        sessions = registry.setdefault("sessions", [])
        entry = (
            next((row for row in sessions if row.get("id") == existing_id), None)
            if existing_id is not None
            else None
        ) or next((row for row in sessions if row.get("session_id") == session_id), None)

        if start_turn and entry is not None and entry.get("status") == "running":
            active_pid = entry.get("pid")
            if not _is_valid_pid(active_pid) or _is_round_still_active(active_pid):
                raise SessionBusyError(
                    f"Session #{entry['id']} has an active or unconfirmed round; resume refused"
                )

        if not start_turn and run_token is not None and (entry is None or entry.get("run_token") != run_token):
            return False, ((entry.get("id"), entry.get("title", "")) if entry else (None, ""))

        if entry is None:
            entry = {
                "id": max((row.get("id", 0) for row in sessions), default=0) + 1,
                "title": make_title(prompt, custom_title),
                "created_at": now,
                "turns": 1,
            }
            sessions.append(entry)
        else:
            if start_turn:
                entry["turns"] = entry.get("turns", 1) + 1
            if custom_title and custom_title.strip():
                entry["title"] = make_title(prompt, custom_title)

        if start_turn:
            entry["stop_requested"] = False
            entry["run_token"] = run_token or uuid.uuid4().hex
        eff_status = (
            "stopped"
            if (entry.get("stop_requested") and status in ("failed", "interrupted", "stopped"))
            else status
        )
        entry.update(session_id=session_id, updated_at=now, model=model, status=eff_status, pid=pid)
        if turns_override is not None:
            entry["turns"] = turns_override
        if worktree_path:
            entry["worktree_path"] = worktree_path
        if last_activity:
            entry["last_activity"] = last_activity[:240]
        return True, (entry["id"], entry.get("title", ""))

    return _mutate_registry(cwd, _apply)


def register_running_session(
    cwd: str, session_id: str, prompt: str, model: str,
    existing_id: int | None = None, custom_title: str | None = None, worktree_path: str | None = None,
    pid: int | None = None, run_token: str | None = None,
) -> tuple:
    """Atomically pre-register or mark an active session as `running` before execution."""
    return _write_session(
        cwd, session_id, prompt, model, existing_id, custom_title, worktree_path,
        status="running", pid=pid, start_turn=True, run_token=run_token,
    )


def update_session_pid(cwd: str, numeric_id: int, pid: int, run_token: str | None = None):
    """Attach live subprocess PID to an active running session entry."""
    if numeric_id is None or not _is_valid_pid(pid):
        return

    def _attach(reg: dict):
        for s in reg.get("sessions", []):
            if s.get("id") == numeric_id:
                if s.get("status") != "running" or (run_token is not None and s.get("run_token") != run_token):
                    return False, None
                s["pid"] = pid
                return True, None
        return False, None

    with contextlib.suppress(OSError, ValueError):
        _mutate_registry(cwd, _attach)


def finalize_session(
    cwd: str, session_id: str, prompt: str, model: str, status: str = "completed",
    existing_id: int | None = None, custom_title: str | None = None, worktree_path: str | None = None,
    last_activity: str | None = None, turns_override: int | None = None, run_token: str | None = None,
) -> tuple:
    """Finalize a pre-registered (or unrecorded) session entry with final status and metadata."""
    return _write_session(
        cwd, session_id, prompt, model, existing_id, custom_title, worktree_path,
        status=status, turns_override=turns_override, last_activity=last_activity, run_token=run_token,
    )


def record_session(
    cwd: str, session_id: str, prompt: str, model: str,
    existing_id: int | None = None, custom_title: str | None = None, worktree_path: str | None = None,
) -> tuple:
    """Atomically record or update a session in the registry, returning (numeric_id, title)."""
    return _write_session(
        cwd, session_id, prompt, model, existing_id, custom_title, worktree_path,
        status="completed", start_turn=True,
    )


def _teardown_running_entry(
    entry: dict,
    *,
    invalid_pid_suffix: str,
    failed_term_suffix: str,
    is_pid_alive_fn=None,
    pgid_alive_fn=None,
    terminate_fn=None,
    grace_sec: float = 2.0,
) -> tuple:
    """Verify/terminate a running session's process group outside the registry lock."""
    if entry.get("status") != "running":
        return True, False, True, None

    pid = entry.get("pid")
    if not _is_valid_pid(pid):
        return False, False, False, f"Session #{entry['id']} has no registered valid PID; {invalid_pid_suffix}"

    was_running = _is_round_still_active(pid, is_pid_alive_fn=is_pid_alive_fn, pgid_alive_fn=pgid_alive_fn)
    if not was_running:
        return True, False, True, None

    kill_group = _terminate_pid_group if terminate_fn is None else terminate_fn
    if not kill_group(pid, grace_sec=grace_sec):
        err = f"Session #{entry['id']} process group did not terminate"
        return False, True, False, (f"{err}; {failed_term_suffix}" if failed_term_suffix else err)
    return True, True, True, None


def stop_session(cwd: str, ref: str) -> dict:
    """Stop a running subagent session by terminating its process group, preserving session entry."""
    real_cwd = normalize_workspace(cwd)
    entry = resolve_session_entry(real_cwd, ref)
    if not entry or entry.get("id") is None:
        return {"ok": False, "found": False, "error": f"Session '{ref}' not found in {real_cwd}"}

    ok_stop, was_running, terminated, err_msg = _teardown_running_entry(
        entry, invalid_pid_suffix="stop not confirmed", failed_term_suffix=""
    )
    if not ok_stop:
        return {
            "ok": False, "found": True, "id": entry["id"],
            "wasRunning": was_running, "terminated": False, "status": entry["status"], "error": err_msg,
        }

    def _mark_stopped(reg: dict):
        for s in reg.get("sessions", []):
            if s.get("id") == entry.get("id"):
                if not _same_round(s, entry):
                    return False, {
                        "ok": False, "found": True, "id": s["id"],
                        "wasRunning": was_running, "terminated": terminated, "status": s["status"],
                        "error": f"Session #{s['id']} changed while stopping; current round left unchanged",
                    }
                if was_running or s.get("status") == "running":
                    s["stop_requested"] = True
                    s["status"] = "stopped"
                    s["last_activity"] = "Stopped via `claude-subagent stop`"
                s["pid"] = None
                s["updated_at"] = _local_minute_now()
                return True, {
                    "ok": True, "found": True, "id": s["id"],
                    "wasRunning": was_running, "terminated": terminated, "status": s["status"],
                }
        return False, {"ok": False, "found": False, "error": f"Session '{ref}' not found"}

    return _mutate_registry(real_cwd, _mark_stopped)
