"""Workspace-scoped session registry, lifecycle transitions and display."""
import datetime
import hashlib
import json
import os
import re
import uuid

from .file_storage import _file_lock, _write_json_atomic
from .process_control import _is_pid_alive, _pgid_alive, _terminate_pid_group

TAG_STRIP = re.compile(r"<[^>]+>")


class SessionBusyError(RuntimeError):
    """An execution round still owns the requested session."""


def get_state_dir() -> str:
    """Resolve portable session state directory (env override or XDG state dir)."""
    override = os.environ.get("CLAUDE_SUBAGENT_STATE_DIR", "").strip()
    if override:
        return os.path.expanduser(override)
    xdg_state = os.environ.get("XDG_STATE_HOME", "").strip()
    base = os.path.expanduser(xdg_state) if xdg_state else os.path.expanduser("~/.local/state")
    return os.path.join(base, "claude-subagent", "sessions")


def get_registry_path(cwd: str) -> str:
    state_dir = get_state_dir()
    os.makedirs(state_dir, exist_ok=True)
    real_cwd = os.path.realpath(cwd)
    real_hash = hashlib.md5(real_cwd.encode("utf-8")).hexdigest()[:12]
    real_path = os.path.join(state_dir, f"registry_{real_hash}.json")
    if os.path.exists(real_path):
        return real_path

    abs_cwd = os.path.abspath(cwd)
    if abs_cwd != real_cwd:
        legacy_hash = hashlib.md5(abs_cwd.encode("utf-8")).hexdigest()[:12]
        legacy_path = os.path.join(state_dir, f"registry_{legacy_hash}.json")
        if os.path.exists(legacy_path):
            return legacy_path

    return real_path


def _read_registry_unlocked(reg_path: str, cwd: str) -> dict:
    if os.path.exists(reg_path):
        try:
            with open(reg_path, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    data.setdefault("cwd", os.path.realpath(cwd))
                    data.setdefault("sessions", [])
                    return data
        except Exception:
            pass
    return {"cwd": os.path.realpath(cwd), "sessions": []}


def _stamp_registry_meta(reg: dict):
    reg["updated_at"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_registry(cwd: str) -> dict:
    reg_path = get_registry_path(cwd)
    try:
        with _file_lock(reg_path + ".lock", exclusive=False):
            return _read_registry_unlocked(reg_path, cwd)
    except Exception:
        return _read_registry_unlocked(reg_path, cwd)


def save_registry(cwd: str, data: dict):
    reg_path = get_registry_path(cwd)
    _stamp_registry_meta(data)
    try:
        with _file_lock(reg_path + ".lock", exclusive=True):
            _write_json_atomic(reg_path, data)
    except Exception:
        _write_json_atomic(reg_path, data)


def make_title(prompt: str, custom_title: str = None) -> str:
    """Extract a clean, human-readable title from custom_title or prompt text."""
    if custom_title and custom_title.strip():
        cleaned = re.sub(r"\s+", " ", custom_title.strip())
        return cleaned[:60] if len(cleaned) <= 60 else cleaned[:57].rstrip() + "..."

    lines = [l.strip() for l in (prompt or "").splitlines() if l.strip()]
    first_line = lines[0] if lines else "Untitled Task"
    first_line = re.sub(r"^(Goal:|Task:|Prompt:|Instructions?:|#+)\s*", "", first_line, flags=re.I).strip()
    first_line = TAG_STRIP.sub("", first_line).strip()
    first_line = re.sub(r"[`*~]+", "", first_line).strip()
    first_line = re.sub(r"\s+", " ", first_line).strip()
    if not first_line:
        first_line = "Task"
    if len(first_line) > 50:
        return first_line[:47].rstrip() + "..."
    return first_line


def _enrich_session_entry(s: dict, workspace_cwd: str = None) -> dict:
    entry = dict(s)
    raw_status = entry.get("status") or "completed"
    pid = entry.get("pid")
    if raw_status == "running":
        if pid and not _is_pid_alive(pid):
            entry["effective_status"] = "interrupted"
            entry["stale_pid"] = True
        else:
            entry["effective_status"] = "running"
            entry["stale_pid"] = False
    else:
        entry["effective_status"] = raw_status
        entry["stale_pid"] = False
    if workspace_cwd:
        entry["cwd"] = workspace_cwd
    return entry


def get_sessions_data(cwd: str) -> list:
    """Return session dicts enriched with effective live/stale-PID status for target workspace."""
    reg = load_registry(cwd)
    ws_cwd = reg.get("cwd") or os.path.realpath(cwd)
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
        try:
            with open(fpath, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            continue
        if not isinstance(data, dict) or not isinstance(data.get("sessions"), list):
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
        sid = s.get("id")
        title = s.get("title", "Untitled")
        updated = s.get("updated_at", s.get("created_at", "N/A"))
        turns = s.get("turns", 1)
        model = s.get("model", "default")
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
        out.append(
            f"- {cwd_prefix}**#{sid}** [{updated}] {title} ({status_label} | Turns: {turns} | Model: `{model}`{wt_suffix})"
        )
    return "\n".join(out)


def get_sessions_text(cwd: str, show_all: bool = False) -> str:
    """Return human/agent-readable string listing numbered sessions."""
    real_cwd = os.path.realpath(cwd)
    if show_all:
        sessions = list_all_sessions()
        if not sessions:
            return "No subagent sessions recorded across any workspace."
        return _format_sessions_lines(
            sessions,
            "### All Subagent Sessions Across Workspaces:",
            show_cwd=True,
        )

    sessions = get_sessions_data(real_cwd)
    if not sessions:
        return f"No subagent sessions recorded for workspace: {real_cwd}"
    return _format_sessions_lines(
        sessions,
        f"### Subagent Sessions for `{real_cwd}`:",
        show_cwd=False,
    )


def list_sessions(cwd: str, show_all: bool = False):
    print(get_sessions_text(cwd, show_all=show_all))


def clear_sessions(cwd: str) -> int:
    """Remove all recorded numbered sessions for target workspace `cwd`, returning removed count."""
    reg_path = get_registry_path(cwd)
    with _file_lock(reg_path + ".lock", exclusive=True):
        reg = _read_registry_unlocked(reg_path, cwd)
        count = len(reg.get("sessions", []))
        reg["sessions"] = []
        _stamp_registry_meta(reg)
        _write_json_atomic(reg_path, reg)
        return count


def _same_round(current: dict, observed: dict) -> bool:
    return (
        current.get("session_id") == observed.get("session_id")
        and current.get("run_token") == observed.get("run_token")
        and (current.get("status") != "running" or current.get("pid") == observed.get("pid"))
    )


def delete_session(cwd: str, ref: str, *, expected_entry: dict = None) -> bool:
    """Delete a single numbered session (or UUID) from the registry for target workspace `cwd`."""
    reg_path = get_registry_path(cwd)
    clean_ref = str(ref).lstrip("#").strip()
    with _file_lock(reg_path + ".lock", exclusive=True):
        reg = _read_registry_unlocked(reg_path, cwd)
        sessions = reg.get("sessions", [])
        kept = []
        removed = False
        for s in sessions:
            match_num = clean_ref.isdigit() and s.get("id") == int(clean_ref)
            match_uuid = s.get("session_id") == ref
            if match_num or match_uuid:
                if expected_entry is not None and not _same_round(s, expected_entry):
                    return False
                removed = True
            else:
                kept.append(s)
        if removed:
            reg["sessions"] = kept
            _stamp_registry_meta(reg)
            _write_json_atomic(reg_path, reg)
        return removed


def resolve_session_entry(cwd: str, ref: str):
    """Resolve user reference (int, '#int', 'latest', or UUID) to full session dict or None."""
    reg = load_registry(cwd)
    sessions = reg.get("sessions", [])
    if not sessions:
        if ref and len(str(ref)) > 20:
            return {"session_id": ref, "id": None, "title": "External Session"}
        return None

    if ref in (None, "latest", "AUTO"):
        return dict(sessions[-1])

    clean_ref = str(ref).lstrip("#").strip()
    if clean_ref.isdigit():
        num_id = int(clean_ref)
        for s in sessions:
            if s.get("id") == num_id:
                return dict(s)

    for s in sessions:
        if s.get("session_id") == ref:
            return dict(s)

    if len(str(ref)) > 20:
        return {"session_id": ref, "id": None, "title": "Custom UUID"}

    return None


def resolve_session(cwd: str, ref: str) -> tuple:
    """Resolve user reference (int, '#int', 'latest', or UUID) to (session_id, numeric_id, title)."""
    entry = resolve_session_entry(cwd, ref)
    if not entry:
        return None, None, None
    return entry["session_id"], entry.get("id"), entry.get("title", "")


def _write_session(
    cwd, session_id, prompt, model, existing_id, custom_title, worktree_path,
    *, status, pid=None, start_turn=False, turns_override=None, last_activity=None,
    run_token=None,
) -> tuple:
    """Apply one registry transition under the workspace lock and publish it atomically.

    ``run_token`` identifies one execution round. A terminal worker result whose
    token no longer matches the stored round is stale (the session was stopped and
    resumed) and is ignored instead of overwriting the newer round.
    """
    if not session_id or session_id == "N/A":
        return None, make_title(prompt, custom_title) if custom_title else "N/A"

    path = get_registry_path(cwd)
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    with _file_lock(path + ".lock", exclusive=True):
        registry = _read_registry_unlocked(path, cwd)
        sessions = registry.setdefault("sessions", [])
        entry = None
        if existing_id is not None:
            entry = next((row for row in sessions if row.get("id") == existing_id), None)
        if entry is None:
            entry = next((row for row in sessions if row.get("session_id") == session_id), None)

        if start_turn and entry is not None and entry.get("status") == "running":
            active_pid = entry.get("pid")
            # The reservation precedes process launch. Missing/invalid PIDs are
            # unconfirmed ownership, not evidence that another caller may steal
            # the round. A dead leader can still have a live process group.
            if (type(active_pid) is not int or active_pid <= 0
                    or _is_pid_alive(active_pid) or _pgid_alive(active_pid)):
                raise SessionBusyError(
                    f"Session #{entry['id']} has an active or unconfirmed round; resume refused"
                )

        if not start_turn and run_token is not None and (
            entry is None or entry.get("run_token") != run_token
        ):
            # A newer round (or deletion) has revoked this worker's ownership.
            return (entry.get("id"), entry.get("title", "")) if entry else (None, "")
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

        # A new round clears any previous stop request and starts a fresh token.
        if start_turn:
            entry["stop_requested"] = False
            entry["run_token"] = run_token or uuid.uuid4().hex
        # An explicit stop is durable within its own round: a racing worker result
        # (failed/interrupted) must never overwrite the requested state.
        if entry.get("stop_requested") and status in ("failed", "interrupted", "stopped"):
            status = "stopped"
        entry.update(session_id=session_id, updated_at=now, model=model, status=status, pid=pid)
        if turns_override is not None:
            entry["turns"] = turns_override
        if worktree_path:
            entry["worktree_path"] = worktree_path
        if last_activity:
            entry["last_activity"] = last_activity[:240]
        _stamp_registry_meta(registry)
        _write_json_atomic(path, registry)
        return entry["id"], entry.get("title", "")


def register_running_session(
    cwd: str,
    session_id: str,
    prompt: str,
    model: str,
    existing_id: int = None,
    custom_title: str = None,
    worktree_path: str = None,
    pid: int = None,
    run_token: str = None,
) -> tuple:
    """Atomically pre-register or mark an active session as `running` before execution."""
    return _write_session(
        cwd, session_id, prompt, model, existing_id, custom_title, worktree_path,
        status="running", pid=pid, start_turn=True, run_token=run_token,
    )


def update_session_pid(cwd: str, numeric_id: int, pid: int, run_token: str = None):
    """Attach live subprocess PID to an active running session entry."""
    if numeric_id is None or not pid:
        return
    reg_path = get_registry_path(cwd)
    try:
        with _file_lock(reg_path + ".lock", exclusive=True):
            reg = _read_registry_unlocked(reg_path, cwd)
            for s in reg.get("sessions", []):
                if s.get("id") == numeric_id:
                    if run_token is not None and (
                        s.get("run_token") != run_token or s.get("status") != "running"
                    ):
                        return
                    s["pid"] = pid
                    _write_json_atomic(reg_path, reg)
                    return
    except Exception:
        pass


def finalize_session(
    cwd: str,
    session_id: str,
    prompt: str,
    model: str,
    status: str = "completed",
    existing_id: int = None,
    custom_title: str = None,
    worktree_path: str = None,
    last_activity: str = None,
    turns_override: int = None,
    run_token: str = None,
) -> tuple:
    """Finalize a pre-registered (or unrecorded) session entry with final status and metadata."""
    return _write_session(
        cwd, session_id, prompt, model, existing_id, custom_title, worktree_path,
        status=status, turns_override=turns_override, last_activity=last_activity,
        run_token=run_token,
    )


def record_session(
    cwd: str,
    session_id: str,
    prompt: str,
    model: str,
    existing_id: int = None,
    custom_title: str = None,
    worktree_path: str = None,
) -> tuple:
    """Atomically record or update a session in the registry, returning (numeric_id, title)."""
    return _write_session(
        cwd, session_id, prompt, model, existing_id, custom_title, worktree_path,
        status="completed", start_turn=True,
    )


def stop_session(cwd: str, ref: str) -> dict:
    """Stop a running subagent session by terminating its process group, preserving session entry."""
    entry = resolve_session_entry(cwd, ref)
    if not entry or entry.get("id") is None:
        return {"ok": False, "found": False, "error": f"Session '{ref}' not found in {os.path.realpath(cwd)}"}

    reg_path = get_registry_path(cwd)
    pid = entry.get("pid")
    if entry.get("status") == "running" and (type(pid) is not int or pid <= 0):
        return {
            "ok": False, "found": True, "id": entry["id"],
            "wasRunning": False, "terminated": False, "status": entry["status"],
            "error": f"Session #{entry['id']} has no registered valid PID; stop not confirmed",
        }
    was_running = entry.get("status") == "running" and (_is_pid_alive(pid) or _pgid_alive(pid))
    terminated = True
    if was_running:
        terminated = _terminate_pid_group(pid, grace_sec=2.0)
        if not terminated:
            return {
                "ok": False, "found": True, "id": entry["id"],
                "wasRunning": was_running, "terminated": False,
                "status": entry["status"],
                "error": f"Session #{entry['id']} process group did not terminate",
            }

    with _file_lock(reg_path + ".lock", exclusive=True):
        reg = _read_registry_unlocked(reg_path, cwd)
        for s in reg.get("sessions", []):
            if s.get("id") == entry.get("id"):
                # Termination runs outside the registry lock. Only the round we
                # observed may be stopped; a resumed worker owns a different token.
                if not _same_round(s, entry):
                    return {
                        "ok": False, "found": True, "id": s["id"],
                        "wasRunning": was_running, "terminated": terminated,
                        "status": s["status"],
                        "error": f"Session #{s['id']} changed while stopping; current round left unchanged",
                    }
                if was_running or s.get("status") == "running":
                    s["stop_requested"] = True
                    s["status"] = "stopped"
                    s["last_activity"] = "Stopped via `claude-subagent stop`"
                s["pid"] = None
                s["updated_at"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
                _stamp_registry_meta(reg)
                _write_json_atomic(reg_path, reg)
                return {
                    "ok": True,
                    "found": True,
                    "id": s["id"],
                    "wasRunning": was_running,
                    "terminated": terminated,
                    "status": s["status"],
                }

    return {"ok": False, "found": False, "error": f"Session '{ref}' not found"}
