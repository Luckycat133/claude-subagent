"""Low-level session registry storage, validation, and title formatting."""
from __future__ import annotations

import datetime
import hashlib
import os
import re

from .file_storage import (
    _file_lock,
    _read_json_dict,
    _write_json_atomic,
    normalize_workspace,
    resolve_xdg_path,
)

TAG_STRIP = re.compile(r"<[^>]+>")
VALID_SESSION_STATUSES = ("running", "completed", "failed", "interrupted", "stopped")


def validate_session_status(status: str | None) -> str | None:
    if status is None:
        return None
    norm = str(status).strip().lower()
    if norm not in VALID_SESSION_STATUSES:
        raise ValueError(f"Invalid --status '{status}'. Valid choices: {', '.join(VALID_SESSION_STATUSES)}.")
    return norm


def _utc_iso_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _local_minute_now() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M")


def get_state_dir() -> str:
    """Resolve portable session state directory (env override or XDG state dir)."""
    return resolve_xdg_path(
        "CLAUDE_SUBAGENT_STATE_DIR", "XDG_STATE_HOME", "~/.local/state", "claude-subagent", "sessions"
    )


def _registry_filename(path_key: str) -> str:
    return f"registry_{hashlib.md5(path_key.encode('utf-8')).hexdigest()[:12]}.json"


def _iter_registry_files(state_dir: str):
    """Yield `(fpath, fname)` for registry JSON files in `state_dir`."""
    if not os.path.isdir(state_dir):
        return
    with os.scandir(state_dir) as entries:
        names = sorted(
            entry.name for entry in entries
            if entry.name.startswith("registry_") and entry.name.endswith(".json") and entry.is_file()
        )
    for fname in names:
        yield os.path.join(state_dir, fname), fname


def get_registry_path(cwd: str, *, state_dir_fn=None) -> str:
    resolve_state_dir = get_state_dir if state_dir_fn is None else state_dir_fn
    state_dir = resolve_state_dir()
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


def _mutate_registry(cwd: str, mutator, *, registry_path_fn=None, lock_fn=None):
    """Run `mutator(reg)` under an exclusive workspace registry lock, persisting iff mutated."""
    resolve_path = get_registry_path if registry_path_fn is None else registry_path_fn
    file_lock = _file_lock if lock_fn is None else lock_fn
    reg_path = resolve_path(cwd)
    with file_lock(reg_path + ".lock", exclusive=True):
        reg = _read_registry_unlocked(reg_path, cwd)
        mutated, result = mutator(reg)
        if mutated:
            _stamp_registry_meta(reg)
            _write_json_atomic(reg_path, reg)
        return result


def load_registry(cwd: str, *, registry_path_fn=None, lock_fn=None) -> dict:
    resolve_path = get_registry_path if registry_path_fn is None else registry_path_fn
    file_lock = _file_lock if lock_fn is None else lock_fn
    reg_path = resolve_path(cwd)
    with file_lock(reg_path + ".lock", exclusive=False):
        return _read_registry_unlocked(reg_path, cwd)


def save_registry(cwd: str, data: dict, *, registry_path_fn=None, lock_fn=None):
    resolve_path = get_registry_path if registry_path_fn is None else registry_path_fn
    file_lock = _file_lock if lock_fn is None else lock_fn
    reg_path = resolve_path(cwd)
    _stamp_registry_meta(data)
    with file_lock(reg_path + ".lock", exclusive=True):
        _write_json_atomic(reg_path, data)


def make_title(prompt: str, custom_title: str | None = None) -> str:
    """Extract a clean, human-readable title from custom_title or prompt text."""
    if custom_title and custom_title.strip():
        cleaned = re.sub(r"\s+", " ", custom_title.strip())
        return cleaned[:60] if len(cleaned) <= 60 else cleaned[:57].rstrip() + "..."

    lines = [line.strip() for line in (prompt or "").splitlines() if line.strip()]
    first_line = lines[0] if lines else "Untitled Task"
    first_line = re.sub(r"^(Goal:|Task:|Prompt:|Instructions?:|#+)?\s*", "", first_line, flags=re.IGNORECASE).strip()
    first_line = TAG_STRIP.sub("", first_line).strip()
    first_line = re.sub(r"[`*~]+", "", first_line).strip()
    first_line = re.sub(r"\s+", " ", first_line).strip() or "Task"
    return first_line if len(first_line) <= 50 else first_line[:47].rstrip() + "..."
