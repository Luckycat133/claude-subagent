"""Atomic team state and sequence-numbered message board storage."""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
from datetime import datetime, timezone

from .configuration import get_config_path
from .file_storage import (
    _file_lock,
    _read_json_dict,
    _write_json_atomic,
    normalize_workspace,
)
from .process_control import _is_pid_alive, _is_valid_pid, _pgid_alive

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


def _teams_root_dir() -> str:
    base_dir = os.path.dirname(os.path.abspath(get_config_path()))
    return os.path.join(base_dir, "teams")


def _workspace_teams_dir(cwd: str) -> str:
    norm = normalize_workspace(cwd)
    ws_hash = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]
    return os.path.join(_teams_root_dir(), ws_hash)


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


def reset_board_file(team_dir: str) -> None:
    """Atomically remove `board.jsonl` under the board lock during `--replace`."""
    bpath = _board_path(team_dir)
    with _file_lock(_board_lock_path(team_dir), exclusive=True), contextlib.suppress(OSError):
        os.unlink(bpath)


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


def _has_dead_running_member(data: dict) -> bool:
    members = data.get("members") or {}
    return any(
        isinstance(member, dict)
        and member.get("status") == "running"
        and not _is_member_pid_live(member)
        for member in members.values()
    )


def reconcile_team_state(team_dir: str) -> dict | None:
    """Refresh any `running` members whose background worker process has died.

    Uses a lock-free fast read first so read-only commands and `team wait` polling
    avoid exclusive lock contention when no running PID has exited.
    """
    snapshot = _read_json_dict(_team_json_path(team_dir))
    if snapshot is None or not _has_dead_running_member(snapshot):
        return snapshot

    with _file_lock(_team_lock_path(team_dir), exclusive=True):
        data = _read_json_dict(_team_json_path(team_dir))
        if data is None:
            return None
        changed = False
        for member in (data.get("members") or {}).values():
            if not isinstance(member, dict):
                continue
            if member.get("status") == "running" and not _is_member_pid_live(member):
                member["status"] = "failed"
                member["note"] = member.get("note") or "background worker exited unexpectedly"
                member["workerPid"] = None
                member["updatedAt"] = _utc_now()
                changed = True
        if changed:
            data["updatedAt"] = _utc_now()
            _write_json_atomic(_team_json_path(team_dir), data)
        return data
