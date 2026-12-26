"""Live terminal dashboard for watching a team's members and message board."""
from __future__ import annotations

import contextlib
import os
import re
import sys
import time
from datetime import datetime, timezone

from . import terminal_ui as tui
from .team_store import read_board_messages, reconcile_team_state

_SPINNER_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
_PREFIX_RE = re.compile(r"^\[claude-subagent[^\]]*\]\s*")


def _format_elapsed(iso_ts: str | None, now_ts: float | None = None) -> str:
    """Format elapsed seconds since an ISO-8601 UTC timestamp."""
    if not iso_ts or not isinstance(iso_ts, str):
        return "-"
    raw = iso_ts.strip()
    if not raw:
        return "-"
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return "-"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    now = time.time() if now_ts is None else float(now_ts)
    elapsed = max(0, int(now - dt.timestamp()))
    if elapsed < 60:
        return f"{elapsed}s"
    if elapsed < 3600:
        minutes, seconds = divmod(elapsed, 60)
        return f"{minutes}m{seconds:02d}s"
    hours, rem = divmod(elapsed, 3600)
    minutes = rem // 60
    return f"{hours}h{minutes:02d}m"


def _extract_latest_activity(log_path: str | None, max_len: int = 72) -> str:
    """Extract the latest meaningful non-empty line from the tail of a log file."""
    if not log_path or not os.path.isfile(log_path):
        return ""
    try:
        with open(log_path, "rb") as stream:
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            if size <= 0:
                return ""
            read_size = min(size, 8192)
            stream.seek(-read_size, os.SEEK_END)
            data = stream.read(read_size)
    except OSError:
        return ""
    text = data.decode("utf-8", errors="replace")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return ""
    latest = _PREFIX_RE.sub("", lines[-1]).strip()
    latest = " ".join(latest.split())
    if max_len > 0 and len(latest) > max_len:
        if max_len <= 3:
            return latest[:max_len]
        return latest[: max_len - 3] + "..."
    return latest


def _member_wt_label(member: dict) -> str:
    branch = member.get("worktreeBranch")
    if branch:
        return str(branch)
    wt = member.get("worktree")
    if member.get("status") == "running" and wt:
        name = str(member.get("name") or "worker")
        if isinstance(wt, str) and wt not in ("True", "true"):
            return f"worktree-{wt}"
        return f"worktree-{name}"
    wt_path = member.get("worktreePath")
    if wt_path:
        return os.path.basename(str(wt_path)) or "worktree"
    return "shared"


def render_watch_frame(
    team: dict,
    board_msgs: list[dict],
    *,
    tick: int = 0,
    color: bool = False,
    now_ts: float | None = None,
) -> str:
    """Render a deterministic multi-line watch dashboard frame."""
    name = str(team.get("name") or team.get("slug") or "team")
    status = str(team.get("status") or "unknown")
    base_head = (str(team.get("baseHead") or "-") or "-")[:12]
    goal = str(team.get("goal") or "").strip()
    elapsed = _format_elapsed(team.get("createdAt") or team.get("updatedAt"), now_ts=now_ts)

    members_map = team.get("members") or {}
    members = [m for m in members_map.values() if isinstance(m, dict)]
    total_n = len(members)
    running_n = sum(1 for m in members if m.get("status") == "running")
    done_n = sum(1 for m in members if m.get("status") in ("done", "completed"))
    failed_n = sum(1 for m in members if m.get("status") == "failed")

    status_styled = tui.ok(status, enabled=color) if status == "active" else tui.dim(status, enabled=color)
    header = (
        f"Team: {tui.bold(name, enabled=color)} [{status_styled}] | "
        f"Base HEAD: {base_head} | elapsed={elapsed} | "
        f"members={done_n}/{total_n} done, {running_n} running, {failed_n} failed"
    )
    lines = [header]
    if goal:
        lines.append(f"Goal: {goal}")

    lines.append("Members:")
    if not members:
        lines.append("  (none)")
    else:
        spinner_ch = _SPINNER_FRAMES[tick % len(_SPINNER_FRAMES)]
        for m in members:
            m_name = str(m.get("name") or "member")
            m_status = str(m.get("status") or "unknown")
            if m_status == "running":
                icon = tui.info(spinner_ch, enabled=color)
                status_txt = tui.info(m_status, enabled=color)
            elif m_status in ("done", "completed"):
                icon = tui.ok("✓", enabled=color)
                status_txt = tui.ok(m_status, enabled=color)
            elif m_status == "failed":
                icon = tui.err("✗", enabled=color)
                status_txt = tui.err(m_status, enabled=color)
            else:
                icon = tui.warn("•", enabled=color)
                status_txt = tui.warn(m_status, enabled=color)

            wt_label = _member_wt_label(m)
            changed_n = len(m.get("changedFiles") or [])
            merged_badge = f" [{tui.ok('merged', enabled=color)}]" if m.get("merged") else ""

            if m_status == "running":
                activity = _extract_latest_activity(m.get("logPath"), max_len=72)
            else:
                report = str(m.get("lastReport") or m.get("note") or "").strip()
                if report:
                    first_line = next((ln.strip() for ln in report.splitlines() if ln.strip()), "")
                    activity = first_line[:69] + "..." if len(first_line) > 72 else first_line
                else:
                    activity = _extract_latest_activity(m.get("logPath"), max_len=72)
            activity_part = f" — {tui.dim(activity, enabled=color)}" if activity else ""

            lines.append(
                f"  {icon} {tui.bold(m_name, enabled=color)} ({status_txt}) "
                f"[{wt_label}] changed={changed_n}{merged_badge}{activity_part}"
            )

    tail_msgs = list(board_msgs or [])[-5:]
    lines.append("Board:")
    if not tail_msgs:
        lines.append("  (no messages)")
    else:
        for msg in tail_msgs:
            seq = msg.get("seq", "?")
            sender = msg.get("sender", "?")
            text = " ".join(str(msg.get("text") or "").split())
            lines.append(f"  #{seq} {sender}: {text}")

    footer = "Ctrl-C to exit watch" if running_n > 0 else "All members settled."
    lines.append(tui.dim(footer, enabled=color))
    return "\n".join(lines)


def _is_tty(stream) -> bool:
    if os.environ.get("TERM", "").strip().lower() == "dumb":
        return False
    isatty = getattr(stream, "isatty", None)
    if not callable(isatty):
        return False
    with contextlib.suppress(Exception):
        return bool(isatty())
    return False


def run_team_watch(
    team_dir: str,
    *,
    interval: float = 0.5,
    once: bool = False,
    keep_open: bool = False,
    timeout: float | None = None,
    stream=None,
) -> int:
    """Run the team watch loop, rendering frames to `stream`."""
    out = sys.stdout if stream is None else stream
    team = reconcile_team_state(team_dir)
    if not team:
        out.write(f"Error: Team not found in {team_dir}\n")
        out.flush()
        return 1

    board_msgs, _ = read_board_messages(team_dir, limit=5)
    is_tty = _is_tty(out)
    color = tui.use_color(out)

    if once or not is_tty:
        frame = render_watch_frame(team, board_msgs, tick=0, color=color)
        out.write(frame + "\n")
        out.flush()
        return 0

    sleep_interval = max(0.1, float(interval))
    deadline = (time.monotonic() + float(timeout)) if timeout is not None else None
    tick = 0

    out.write("\033[?25l")
    out.flush()
    try:
        while True:
            if deadline is not None and time.monotonic() >= deadline:
                return 1
            if tick > 0:
                team = reconcile_team_state(team_dir)
                if not team:
                    return 1
                board_msgs, _ = read_board_messages(team_dir, limit=5)

            frame = render_watch_frame(team, board_msgs, tick=tick, color=color)
            out.write("\033[H\033[J" + frame + "\n")
            out.flush()

            members = (team.get("members") or {}).values()
            any_running = any(isinstance(m, dict) and m.get("status") == "running" for m in members)
            if not any_running and not keep_open:
                return 0

            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return 1
                time.sleep(min(sleep_interval, remaining))
            else:
                time.sleep(sleep_interval)
            tick += 1
    except KeyboardInterrupt:
        return 0
    finally:
        with contextlib.suppress(Exception):
            out.write("\033[?25h")
            out.flush()
