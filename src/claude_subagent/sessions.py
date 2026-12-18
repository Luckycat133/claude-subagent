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
VALID_SESSION_STATUSES = ("running", "completed", "failed", "interrupted", "stopped")


def validate_session_status(status: str | None) -> str | None:
    if status is None:
        return None
    norm = str(status).strip().lower()
    if norm not in VALID_SESSION_STATUSES:
        raise ValueError(
            f"Invalid --status '{status}'. Valid choices: {', '.join(VALID_SESSION_STATUSES)}."
        )
    return norm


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
    for field in (
        "backend",
        "provider",
        "requested_model",
        "actual_model",
        "agent",
        "role",
        "elapsed_sec",
        "exit_code",
        "error_category",
        "error_summary",
        "error_hint",
        "cost_usd",
        "usage",
        "transcript_path",
    ):
        entry.setdefault(field, None)
    return entry


def _parse_session_timestamp(value) -> datetime.datetime | None:
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    m = re.match(r"^(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2})\.(\d+)(.*)$", text)
    if m:
        frac = (m.group(2) + "000000")[:6]
        text = f"{m.group(1)}.{frac}{m.group(3)}"
    try:
        dt = datetime.datetime.fromisoformat(text)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                dt = datetime.datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
        else:
            return None
    if dt.tzinfo is None:
        return dt.astimezone(datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def _sort_sessions(sessions: list, sort_by: str | None) -> list:
    if not sort_by:
        return list(sessions)
    if sort_by == "id":
        return sorted(
            sessions,
            key=lambda s: (
                s.get("cwd") or "",
                s.get("id") is None,
                s.get("id") if isinstance(s.get("id"), int) else 0,
                str(s.get("session_id") or ""),
            ),
        )
    if sort_by == "recent":
        def _recent_key(s: dict):
            ts = _parse_session_timestamp(s.get("updated_at")) or _parse_session_timestamp(s.get("created_at"))
            ts_epoch = ts.timestamp() if ts is not None else float("-inf")
            numeric_id = s.get("id") if isinstance(s.get("id"), int) else 0
            return (-ts_epoch, -numeric_id, str(s.get("session_id") or ""))
        return sorted(sessions, key=_recent_key)
    return list(sessions)


def _filter_sessions(sessions: list, status: str | None = None, limit: int | None = None) -> list:
    rows = list(sessions)
    if status is not None:
        target = validate_session_status(status)
        rows = [
            s for s in rows
            if str(s.get("effective_status") or s.get("status") or "").lower() == target
        ]
    if limit is not None:
        limit_int = int(limit)
        if limit_int < 0:
            raise ValueError(f"Invalid --limit '{limit}'. Must be >= 0.")
        rows = rows[:limit_int]
    return rows


def summarize_workspace_sessions(cwd: str) -> dict:
    """Return live/stale/untracked/interrupted counts for a workspace registry."""
    sessions = get_sessions_data(cwd)
    live_running = 0
    stale_running = 0
    untracked_running = 0
    interrupted = 0
    for s in sessions:
        raw_status = s.get("status") or "completed"
        eff_status = s.get("effective_status") or raw_status
        pid = s.get("pid")
        if raw_status == "running":
            if s.get("stale_pid"):
                stale_running += 1
                interrupted += 1
            elif _is_valid_pid(pid):
                live_running += 1
            else:
                untracked_running += 1
        elif eff_status == "interrupted":
            interrupted += 1
    return {
        "total": len(sessions),
        "running": live_running,
        "liveRunning": live_running,
        "staleRunning": stale_running,
        "untrackedRunning": untracked_running,
        "interrupted": interrupted,
    }


def get_sessions_data(
    cwd: str,
    *,
    status: str | None = None,
    limit: int | None = None,
    sort_by: str | None = None,
) -> list:
    """Return session dicts enriched with effective live/stale-PID status for target workspace."""
    reg = load_registry(cwd)
    ws_cwd = reg.get("cwd") or normalize_workspace(cwd)
    sessions = [_enrich_session_entry(s, workspace_cwd=ws_cwd) for s in reg.get("sessions", [])]
    sessions = _sort_sessions(sessions, sort_by)
    return _filter_sessions(sessions, status=status, limit=limit)


def list_all_sessions(
    *,
    status: str | None = None,
    limit: int | None = None,
    sort_by: str | None = "recent",
) -> list:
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
    results = _sort_sessions(results, sort_by)
    return _filter_sessions(results, status=status, limit=limit)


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
        meta_parts = []
        route = "/".join(p for p in (s.get("backend"), s.get("provider")) if p)
        if route:
            meta_parts.append(f"Route: {route}")
        elapsed = s.get("elapsed_sec")
        if elapsed is not None:
            meta_parts.append(f"Elapsed: {elapsed}s")
        err_cat = s.get("error_category")
        if err_cat:
            meta_parts.append(f"Error: {err_cat}")
        meta_suffix = f" | {' | '.join(meta_parts)}" if meta_parts else ""
        out.append(
            f"- {cwd_prefix}**#{s.get('id')}** [{updated}] {s.get('title', 'Untitled')} "
            f"({status_label} | Turns: {s.get('turns', 1)} | Model: `{s.get('model', 'default')}`{meta_suffix}{wt_suffix})"
        )
    return "\n".join(out)


def get_sessions_text(
    cwd: str,
    show_all: bool = False,
    *,
    status: str | None = None,
    limit: int | None = None,
    sort_by: str | None = None,
) -> str:
    """Return human/agent-readable string listing numbered sessions."""
    real_cwd = normalize_workspace(cwd)
    if show_all:
        all_sessions = list_all_sessions(sort_by=sort_by or "recent")
        sessions = _filter_sessions(all_sessions, status=status, limit=limit)
        if not sessions:
            if all_sessions:
                return f"No matching subagent sessions (0/{len(all_sessions)} shown) across any workspace."
            return "No subagent sessions recorded across any workspace."
        live_running = sum(1 for s in all_sessions if s.get("status") == "running" and not s.get("stale_pid") and _is_valid_pid(s.get("pid")))
        stale_running = sum(1 for s in all_sessions if s.get("stale_pid"))
        header = (
            f"### All Subagent Sessions Across Workspaces "
            f"(showing {len(sessions)}/{len(all_sessions)} | live running: {live_running} | stale running: {stale_running}):"
        )
        return _format_sessions_lines(sessions, header, show_cwd=True)
    all_ws_sessions = get_sessions_data(real_cwd, sort_by=sort_by)
    sessions = _filter_sessions(all_ws_sessions, status=status, limit=limit)
    if not sessions:
        if all_ws_sessions:
            return f"No matching subagent sessions (0/{len(all_ws_sessions)} shown) for workspace: {real_cwd}"
        return f"No subagent sessions recorded for workspace: {real_cwd}"
    return _format_sessions_lines(sessions, f"### Subagent Sessions for `{real_cwd}`:", show_cwd=False)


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
    backend=None, provider=None, requested_model=None, agent=None, role=None,
    elapsed_sec=None, exit_code=None, error_category=None, error_summary=None, error_hint=None,
    cost_usd=None, usage=None, transcript_path=None,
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

        existing_model = entry.get("model")
        effective_requested_model = requested_model if (isinstance(requested_model, str) and requested_model.strip()) else entry.get("requested_model")
        if model == "<synthetic>":
            entry["actual_model"] = "<synthetic>"
            if effective_requested_model:
                entry["requested_model"] = effective_requested_model
                effective_model = effective_requested_model
            elif isinstance(existing_model, str) and existing_model.strip() and existing_model != "<synthetic>":
                effective_model = existing_model
            else:
                effective_model = model
        else:
            effective_model = model
            entry["actual_model"] = model
            if effective_requested_model:
                entry["requested_model"] = effective_requested_model

        entry.update(session_id=session_id, updated_at=now, model=effective_model, status=eff_status, pid=pid)
        if start_turn:
            entry["exit_code"] = None
            entry["cost_usd"] = None
            entry["elapsed_sec"] = None
        if start_turn or eff_status == "completed":
            entry["error_category"] = None
            entry["error_summary"] = None
            entry["error_hint"] = None
        if turns_override is not None:
            entry["turns"] = turns_override
        if worktree_path:
            entry["worktree_path"] = worktree_path
        if last_activity:
            entry["last_activity"] = last_activity[:240]
        for key, val in (
            ("backend", backend),
            ("provider", provider),
            ("agent", agent),
            ("role", role),
            ("elapsed_sec", elapsed_sec),
            ("exit_code", exit_code),
            ("error_category", error_category),
            ("error_summary", error_summary),
            ("error_hint", error_hint),
            ("cost_usd", cost_usd),
            ("usage", usage),
            ("transcript_path", transcript_path),
        ):
            if val is not None:
                entry[key] = val
        return True, (entry["id"], entry.get("title", ""))

    return _mutate_registry(cwd, _apply)


def register_running_session(
    cwd: str, session_id: str, prompt: str, model: str,
    existing_id: int | None = None, custom_title: str | None = None, worktree_path: str | None = None,
    pid: int | None = None, run_token: str | None = None,
    backend: str | None = None, provider: str | None = None, requested_model: str | None = None,
    agent: str | None = None, role: str | None = None,
    elapsed_sec: float | None = None, exit_code: int | None = None,
    error_category: str | None = None, error_summary: str | None = None, error_hint: str | None = None,
    cost_usd: float | None = None, usage: dict | None = None, transcript_path: str | None = None,
) -> tuple:
    """Atomically pre-register or mark an active session as `running` before execution."""
    return _write_session(
        cwd, session_id, prompt, model, existing_id, custom_title, worktree_path,
        status="running", pid=pid, start_turn=True, run_token=run_token,
        backend=backend, provider=provider, requested_model=requested_model,
        agent=agent, role=role, elapsed_sec=elapsed_sec, exit_code=exit_code,
        error_category=error_category, error_summary=error_summary, error_hint=error_hint,
        cost_usd=cost_usd, usage=usage, transcript_path=transcript_path,
    )


def update_session_pid(cwd: str, numeric_id: int, pid: int, run_token: str | None = None) -> bool:
    """Attach live subprocess PID to an active running session entry."""
    if numeric_id is None or not _is_valid_pid(pid):
        return False

    def _attach(reg: dict):
        for s in reg.get("sessions", []):
            if s.get("id") == numeric_id:
                if s.get("status") != "running" or (run_token is not None and s.get("run_token") != run_token):
                    return False, False
                s["pid"] = pid
                return True, True
        return False, False

    try:
        return bool(_mutate_registry(cwd, _attach))
    except (OSError, ValueError):
        return False


def finalize_session(
    cwd: str, session_id: str, prompt: str, model: str, status: str = "completed",
    existing_id: int | None = None, custom_title: str | None = None, worktree_path: str | None = None,
    last_activity: str | None = None, turns_override: int | None = None, run_token: str | None = None,
    backend: str | None = None, provider: str | None = None, requested_model: str | None = None,
    agent: str | None = None, role: str | None = None,
    elapsed_sec: float | None = None, exit_code: int | None = None,
    error_category: str | None = None, error_summary: str | None = None, error_hint: str | None = None,
    cost_usd: float | None = None, usage: dict | None = None, transcript_path: str | None = None,
) -> tuple:
    """Finalize a pre-registered (or unrecorded) session entry with final status and metadata."""
    return _write_session(
        cwd, session_id, prompt, model, existing_id, custom_title, worktree_path,
        status=status, turns_override=turns_override, last_activity=last_activity, run_token=run_token,
        backend=backend, provider=provider, requested_model=requested_model,
        agent=agent, role=role, elapsed_sec=elapsed_sec, exit_code=exit_code,
        error_category=error_category, error_summary=error_summary, error_hint=error_hint,
        cost_usd=cost_usd, usage=usage, transcript_path=transcript_path,
    )


def record_session(
    cwd: str, session_id: str, prompt: str, model: str,
    existing_id: int | None = None, custom_title: str | None = None, worktree_path: str | None = None,
    backend: str | None = None, provider: str | None = None, requested_model: str | None = None,
    agent: str | None = None, role: str | None = None,
    elapsed_sec: float | None = None, exit_code: int | None = None,
    error_category: str | None = None, error_summary: str | None = None, error_hint: str | None = None,
    cost_usd: float | None = None, usage: dict | None = None, transcript_path: str | None = None,
) -> tuple:
    """Atomically record or update a session in the registry, returning (numeric_id, title)."""
    return _write_session(
        cwd, session_id, prompt, model, existing_id, custom_title, worktree_path,
        status="completed", start_turn=True,
        backend=backend, provider=provider, requested_model=requested_model,
        agent=agent, role=role, elapsed_sec=elapsed_sec, exit_code=exit_code,
        error_category=error_category, error_summary=error_summary, error_hint=error_hint,
        cost_usd=cost_usd, usage=usage, transcript_path=transcript_path,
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


def reconcile_stale_sessions(cwd: str | None = None, *, all_workspaces: bool = False) -> dict:
    """Safely reconcile dead-PID running session entries into `interrupted` under registry locks."""
    state_dir = get_state_dir()
    targets: list[tuple[str, str | None]] = []
    if all_workspaces or cwd is None:
        if os.path.isdir(state_dir):
            for fname in sorted(os.listdir(state_dir)):
                if fname.startswith("registry_") and fname.endswith(".json"):
                    targets.append((os.path.join(state_dir, fname), None))
    else:
        real_cwd = normalize_workspace(cwd)
        targets.append((get_registry_path(real_cwd), real_cwd))

    checked = 0
    reconciled = 0
    live = 0
    untracked = 0
    registries_updated = 0
    items: list[dict] = []

    for reg_path, fallback_cwd in targets:
        if not os.path.isfile(reg_path):
            continue
        lock_path = reg_path + ".lock"
        os.makedirs(os.path.dirname(reg_path), exist_ok=True)
        with _file_lock(lock_path, exclusive=True):
            reg = _read_registry_unlocked(reg_path, fallback_cwd or "")
            ws_cwd = reg.get("cwd") or fallback_cwd or ""
            sessions = reg.get("sessions", [])
            changed = False
            for s in sessions:
                if s.get("status") != "running":
                    continue
                checked += 1
                pid = s.get("pid")
                if not _is_valid_pid(pid):
                    untracked += 1
                    items.append({
                        "cwd": ws_cwd,
                        "id": s.get("id"),
                        "session_id": s.get("session_id"),
                        "outcome": "untracked",
                    })
                    continue
                if _is_round_still_active(pid):
                    live += 1
                    items.append({
                        "cwd": ws_cwd,
                        "id": s.get("id"),
                        "session_id": s.get("session_id"),
                        "outcome": "live",
                    })
                    continue
                s["status"] = "interrupted"
                s["pid"] = None
                s["updated_at"] = _local_minute_now()
                changed = True
                reconciled += 1
                items.append({
                    "cwd": ws_cwd,
                    "id": s.get("id"),
                    "session_id": s.get("session_id"),
                    "outcome": "reconciled",
                })
            if changed:
                _stamp_registry_meta(reg)
                _write_json_atomic(reg_path, reg)
                registries_updated += 1

    return {
        "checked": checked,
        "reconciled": reconciled,
        "live": live,
        "untracked": untracked,
        "registriesUpdated": registries_updated,
        "items": items,
    }


def get_session_stats(
    cwd: str | None = None,
    *,
    all_workspaces: bool = False,
    days: int | None = None,
) -> dict:
    """Aggregate session health, model/provider breakdowns, token usage, and recent failures."""
    if all_workspaces or cwd is None:
        raw_sessions = list_all_sessions(sort_by="recent")
        scope = "all_workspaces"
        registry_paths = {s.get("registryPath") for s in raw_sessions if s.get("registryPath")}
        registries = len(registry_paths)
    else:
        real_cwd = normalize_workspace(cwd)
        raw_sessions = get_sessions_data(real_cwd, sort_by="recent")
        scope = real_cwd
        registries = 1 if os.path.exists(get_registry_path(real_cwd)) else 0

    cutoff = None
    if days is not None:
        days_int = int(days)
        if days_int < 1:
            raise ValueError(f"Invalid --days '{days}'. Must be >= 1.")
        cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days_int)

    sessions = []
    for s in raw_sessions:
        if cutoff is not None:
            ts = _parse_session_timestamp(s.get("updated_at")) or _parse_session_timestamp(s.get("created_at"))
            if ts is None or ts < cutoff:
                continue
        sessions.append(s)

    by_status: dict[str, int] = {}
    by_model: dict[str, int] = {}
    by_provider: dict[str, int] = {}
    by_error_category: dict[str, int] = {}
    live_running = 0
    stale_running = 0
    untracked_running = 0
    total_turns = 0
    total_cost_usd = 0.0
    cost_recorded_sessions = 0
    token_recorded_sessions = 0
    input_tokens = 0
    output_tokens = 0
    cache_read_tokens = 0
    cache_creation_tokens = 0
    recent_failures: list[dict] = []

    for s in sessions:
        eff_status = str(s.get("effective_status") or s.get("status") or "unknown")
        by_status[eff_status] = by_status.get(eff_status, 0) + 1

        raw_status = s.get("status") or "completed"
        pid = s.get("pid")
        if raw_status == "running":
            if s.get("stale_pid"):
                stale_running += 1
            elif _is_valid_pid(pid):
                live_running += 1
            else:
                untracked_running += 1

        model_name = s.get("model") or "default"
        by_model[model_name] = by_model.get(model_name, 0) + 1

        provider_name = s.get("provider") or s.get("backend") or "unknown"
        by_provider[provider_name] = by_provider.get(provider_name, 0) + 1

        err_cat = s.get("error_category")
        if err_cat:
            by_error_category[str(err_cat)] = by_error_category.get(str(err_cat), 0) + 1

        turns = s.get("turns")
        if isinstance(turns, (int, float)):
            total_turns += int(turns)

        cost = s.get("cost_usd")
        if isinstance(cost, (int, float)) and not isinstance(cost, bool):
            total_cost_usd += float(cost)
            cost_recorded_sessions += 1

        usage = s.get("usage")
        if isinstance(usage, dict):
            u_in = int(usage.get("input_tokens") or usage.get("inputTokens") or 0)
            u_out = int(usage.get("output_tokens") or usage.get("outputTokens") or 0)
            u_cr = int(usage.get("cache_read_input_tokens") or usage.get("cacheReadTokens") or 0)
            u_cc = int(usage.get("cache_creation_input_tokens") or usage.get("cacheCreationTokens") or 0)
            input_tokens += u_in
            output_tokens += u_out
            cache_read_tokens += u_cr
            cache_creation_tokens += u_cc
            if u_in or u_out or u_cr or u_cc:
                token_recorded_sessions += 1

        if eff_status in ("failed", "interrupted", "stopped") or err_cat:
            recent_failures.append({
                "id": s.get("id"),
                "session_id": s.get("session_id"),
                "cwd": s.get("cwd"),
                "title": s.get("title"),
                "status": eff_status,
                "error_category": err_cat,
                "error_summary": s.get("error_summary"),
                "updated_at": s.get("updated_at") or s.get("created_at"),
            })

    return {
        "scope": scope,
        "days": days,
        "total": len(sessions),
        "registries": registries,
        "byStatus": by_status,
        "liveRunning": live_running,
        "staleRunning": stale_running,
        "untrackedRunning": untracked_running,
        "byModel": by_model,
        "byProvider": by_provider,
        "byErrorCategory": by_error_category,
        "totalTurns": total_turns,
        "totalCostUsd": round(total_cost_usd, 6),
        "costRecordedSessions": cost_recorded_sessions,
        "tokenRecordedSessions": token_recorded_sessions,
        "totalTokens": {
            "inputTokens": input_tokens,
            "outputTokens": output_tokens,
            "cacheReadTokens": cache_read_tokens,
            "cacheCreationTokens": cache_creation_tokens,
        },
        "recentFailures": recent_failures[:10],
    }
