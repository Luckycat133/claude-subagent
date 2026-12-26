"""Workspace-scoped session registry, lifecycle transitions and display."""
from __future__ import annotations

import contextlib
import datetime
import os
import re
import uuid

from .file_storage import (
    _file_lock,
    _read_json_dict,
    _write_json_atomic,
    normalize_workspace,
)
from .process_control import (
    _is_pid_alive,
    _is_valid_pid,
    _pgid_alive,
    _terminate_pid_group,
)
from .session_registry import (
    TAG_STRIP,
    VALID_SESSION_STATUSES,
    _iter_registry_files,
    _local_minute_now,
    _read_registry_unlocked,
    _registry_filename,
    _stamp_registry_meta,
    _utc_iso_now,
    get_state_dir,
    make_title,
    validate_session_status,
)
from .session_registry import _mutate_registry as _registry_mutate_registry
from .session_registry import get_registry_path as _registry_get_registry_path
from .session_registry import load_registry as _registry_load_registry
from .session_registry import save_registry as _registry_save_registry

__all__ = [
    "TAG_STRIP",
    "VALID_SESSION_STATUSES",
    "SessionBusyError",
    "_iter_registry_files",
    "_local_minute_now",
    "_read_registry_unlocked",
    "_registry_filename",
    "_stamp_registry_meta",
    "_utc_iso_now",
    "clear_sessions",
    "count_session_statuses",
    "delete_session",
    "finalize_session",
    "get_registry_path",
    "get_sessions_data",
    "get_sessions_text",
    "get_state_dir",
    "list_all_sessions",
    "load_registry",
    "make_title",
    "prune_stale_sessions",
    "record_session",
    "register_running_session",
    "resolve_session",
    "resolve_session_entry",
    "save_registry",
    "stop_session",
    "update_session_pid",
    "validate_session_status",
]


class SessionBusyError(RuntimeError):
    """An execution round still owns the requested session."""


def get_registry_path(cwd: str) -> str:
    return _registry_get_registry_path(cwd, state_dir_fn=get_state_dir)


def _mutate_registry(cwd: str, mutator):
    """Run `mutator(reg)` under an exclusive workspace registry lock, persisting iff mutated."""
    return _registry_mutate_registry(cwd, mutator, registry_path_fn=get_registry_path, lock_fn=_file_lock)


def load_registry(cwd: str) -> dict:
    return _registry_load_registry(cwd, registry_path_fn=get_registry_path, lock_fn=_file_lock)


def save_registry(cwd: str, data: dict):
    return _registry_save_registry(cwd, data, registry_path_fn=get_registry_path, lock_fn=_file_lock)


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


def _parse_session_timestamp(value) -> datetime.datetime | None:
    if not value or not isinstance(value, str):
        return None
    text = re.sub(r"\.(\d+)", lambda m: "." + (m.group(1) + "000000")[:6], value.strip())
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    for parser in (datetime.datetime.fromisoformat, lambda s: datetime.datetime.strptime(s, "%Y-%m-%d %H:%M")):
        with contextlib.suppress(ValueError):
            return parser(text).astimezone(datetime.timezone.utc)
    return None


def _sort_sessions(sessions: list, sort_by: str | None) -> list:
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
            return (
                -(ts.timestamp() if ts is not None else float("-inf")),
                -(s.get("id") if isinstance(s.get("id"), int) else 0),
                str(s.get("session_id") or ""),
            )
        return sorted(sessions, key=_recent_key)
    return list(sessions)


def _filter_sessions(sessions: list, status: str | None = None, limit: int | None = None) -> list:
    rows = list(sessions)
    if status is not None:
        target = validate_session_status(status)
        rows = [s for s in rows if str(s.get("effective_status") or s.get("status") or "").lower() == target]
    if limit is not None:
        limit_int = int(limit)
        if limit_int < 0:
            raise ValueError(f"Invalid --limit '{limit}'. Must be >= 0.")
        rows = rows[:limit_int]
    return rows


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
    return _filter_sessions(_sort_sessions(sessions, sort_by), status=status, limit=limit)


def list_all_sessions(
    *,
    status: str | None = None,
    limit: int | None = None,
    sort_by: str | None = "recent",
) -> list:
    """List sessions across all tracked target workspaces."""
    state_dir = get_state_dir()
    results = []
    for fpath, _fname in _iter_registry_files(state_dir):
        data = _read_json_dict(fpath)
        if not data or not isinstance(data.get("sessions"), list):
            continue
        ws_cwd = data.get("cwd") or ""
        for s in data["sessions"]:
            item = _enrich_session_entry(s, workspace_cwd=ws_cwd)
            item["registryPath"] = fpath
            results.append(item)
    return _filter_sessions(_sort_sessions(results, sort_by), status=status, limit=limit)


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


def count_session_statuses(sessions: list) -> dict:
    """Return live running, stale running, and interrupted counts for enriched sessions."""
    live_running = sum(
        1 for s in sessions
        if s.get("status") == "running" and not s.get("stale_pid") and _is_valid_pid(s.get("pid"))
    )
    stale_running = sum(1 for s in sessions if s.get("stale_pid"))
    interrupted = sum(1 for s in sessions if (s.get("effective_status") or s.get("status")) == "interrupted")
    return {
        "liveRunning": live_running,
        "staleRunning": stale_running,
        "interrupted": interrupted,
    }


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
        counts = count_session_statuses(all_sessions)
        live_running = counts["liveRunning"]
        stale_running = counts["staleRunning"]
        header = (
            f"### All Subagent Sessions Across Workspaces "
            f"(showing {len(sessions)}/{len(all_sessions)} "
            f"| live running: {live_running} | stale running: {stale_running}):"
        )
        return _format_sessions_lines(sessions, header, show_cwd=True)
    all_ws_sessions = get_sessions_data(real_cwd, sort_by=sort_by)
    sessions = _filter_sessions(all_ws_sessions, status=status, limit=limit)
    if not sessions:
        if all_ws_sessions:
            return f"No matching subagent sessions (0/{len(all_ws_sessions)} shown) for workspace: {real_cwd}"
        return f"No subagent sessions recorded for workspace: {real_cwd}"
    return _format_sessions_lines(sessions, f"### Subagent Sessions for `{real_cwd}`:", show_cwd=False)


def clear_sessions(cwd: str) -> int:
    """Clear the observed batch or raise SessionBusyError without deleting any records."""
    observed = load_registry(cwd)["sessions"]
    for entry in observed:
        if entry.get("status") == "running" and not _is_valid_pid(entry.get("pid")):
            raise SessionBusyError(f"Session #{entry['id']} has no registered valid PID; records preserved")

    for entry in observed:
        ok, _, _, error = _teardown_running_entry(
            entry, invalid_pid_suffix="records preserved", failed_term_suffix="records preserved",
        )
        if not ok:
            raise SessionBusyError(error)

    def _unchanged_or_finished(row: dict, old: dict) -> bool:
        return row == old or (
            old.get("status") == "running"
            and row.get("status") in ("completed", "failed", "interrupted", "stopped")
            and row.get("id") == old.get("id")
            and _same_round(row, old)
        )

    observed_keys = {(row.get("id"), row.get("session_id")) for row in observed}

    def _clear(reg: dict):
        current = reg["sessions"]
        if {(row.get("id"), row.get("session_id")) for row in current} != observed_keys:
            raise SessionBusyError("Sessions changed while clearing; current records preserved")
        if any(
            row.get("status") == "running"
            and _is_valid_pid(row.get("pid"))
            and _is_round_still_active(row.get("pid"))
            for row in current
        ):
            raise SessionBusyError("Sessions changed while clearing; current records preserved")
        if len(current) != len(observed) or not all(
            _unchanged_or_finished(row, old) for row, old in zip(current, observed)
        ):
            raise SessionBusyError("Sessions changed while clearing; current records preserved")
        reg["sessions"] = []
        return bool(current), len(current)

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
    requested_model=None,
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
                raise SessionBusyError(f"Session #{entry['id']} has an active or unconfirmed round; resume refused")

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
        has_real_existing = (
            isinstance(existing_model, str) and existing_model.strip() and existing_model != "<synthetic>"
        )
        has_requested = isinstance(requested_model, str) and requested_model.strip()
        if model == "<synthetic>":
            fallback_model = existing_model if has_real_existing else model
            effective_model = requested_model.strip() if has_requested else fallback_model
        elif start_turn and not has_requested and has_real_existing:
            effective_model = existing_model
        else:
            effective_model = model

        entry.update(session_id=session_id, updated_at=now, model=effective_model, status=eff_status, pid=pid)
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
    pid: int | None = None, run_token: str | None = None, requested_model: str | None = None,
) -> tuple:
    """Atomically pre-register or mark an active session as `running` before execution."""
    return _write_session(
        cwd, session_id, prompt, model, existing_id, custom_title, worktree_path,
        status="running", pid=pid, start_turn=True, run_token=run_token, requested_model=requested_model,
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
    requested_model: str | None = None,
) -> tuple:
    """Finalize a pre-registered (or unrecorded) session entry with final status and metadata."""
    return _write_session(
        cwd, session_id, prompt, model, existing_id, custom_title, worktree_path,
        status=status, turns_override=turns_override, last_activity=last_activity,
        run_token=run_token, requested_model=requested_model,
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

    if not _is_round_still_active(pid, is_pid_alive_fn=is_pid_alive_fn, pgid_alive_fn=pgid_alive_fn):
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
                changed = bool(was_running or s.get("status") == "running" or s.get("pid") is not None)
                if was_running or s.get("status") == "running":
                    s["stop_requested"] = True
                    s["status"] = "stopped"
                    s["last_activity"] = "Stopped via `claude-subagent stop`"
                if changed:
                    s["pid"] = None
                    s["updated_at"] = _local_minute_now()
                return changed, {
                    "ok": True, "found": True, "id": s["id"],
                    "wasRunning": was_running, "terminated": terminated, "status": s["status"],
                }
        return False, {"ok": False, "found": False, "error": f"Session '{ref}' not found"}

    return _mutate_registry(real_cwd, _mark_stopped)


def prune_stale_sessions(cwd: str | None = None, *, all_workspaces: bool = False) -> dict:
    """Reconcile dead-PID `running` session entries to `interrupted` under registry locks."""
    state_dir = get_state_dir()
    if all_workspaces or cwd is None:
        targets = [(fpath, None) for fpath, _ in _iter_registry_files(state_dir)]
    else:
        real_cwd = normalize_workspace(cwd)
        targets = [(get_registry_path(real_cwd), real_cwd)]

    counts = {"checked": 0, "pruned": 0, "live": 0, "untracked": 0, "registriesUpdated": 0}
    for reg_path, fallback_cwd in targets:
        if not os.path.isfile(reg_path):
            continue
        with _file_lock(reg_path + ".lock", exclusive=True):
            reg = _read_registry_unlocked(reg_path, fallback_cwd or "")
            changed = False
            for s in reg.get("sessions", []):
                if s.get("status") != "running":
                    continue
                counts["checked"] += 1
                pid = s.get("pid")
                if not _is_valid_pid(pid):
                    counts["untracked"] += 1
                elif _is_round_still_active(pid):
                    counts["live"] += 1
                else:
                    s["status"] = "interrupted"
                    s["pid"] = None
                    s["updated_at"] = _local_minute_now()
                    changed = True
                    counts["pruned"] += 1
            if changed:
                _stamp_registry_meta(reg)
                _write_json_atomic(reg_path, reg)
                counts["registriesUpdated"] += 1
    return counts
