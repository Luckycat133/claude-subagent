"""Live terminal dashboard for watching a team's members and message board."""
from __future__ import annotations

import contextlib
import os
import re
import select
import sys
import time
import unicodedata
from datetime import datetime, timezone

from . import terminal_ui as tui
from .team_audit import audit_team_contracts
from .team_merge import collect_team_diffs
from .team_store import read_board_messages, reconcile_team_state

_SPINNER_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
_PREFIX_RE = re.compile(r"^\[claude-subagent[^\]]*\]\s*")
_MENTION_RE = re.compile(r"(@[A-Za-z0-9._-]+)")
_VALID_DRAWERS = ("logs", "diff", "check")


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


def _char_width(ch: str) -> int:
    if unicodedata.combining(ch):
        return 0
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    return 1


def _visible_len(text: str) -> int:
    plain = re.sub(r"\x1b\[[0-9;]*m", "", text)
    return sum(_char_width(ch) for ch in plain)


def _truncate_ansi(text: str, max_width: int) -> str:
    if max_width <= 0:
        return ""
    if _visible_len(text) <= max_width:
        return text
    tokens: list[tuple[str, int]] = []
    i = 0
    has_ansi = False
    total_w = 0
    while i < len(text):
        if text[i] == "\x1b":
            match = re.match(r"\x1b\[[0-9;]*m", text[i:])
            if match:
                tok = match.group(0)
                tokens.append((tok, 0))
                i += len(tok)
                has_ansi = True
                continue
        ch = text[i]
        w = _char_width(ch)
        tokens.append((ch, w))
        total_w += w
        i += 1
    if total_w <= max_width:
        return text
    target = max(0, max_width - 3) if max_width >= 3 else max_width
    out: list[str] = []
    used = 0
    for tok, w in tokens:
        if w == 0:
            out.append(tok)
            continue
        if used + w > target:
            break
        out.append(tok)
        used += w
    if max_width >= 3:
        out.append("...")
    if has_ansi and not "".join(out).endswith("\033[0m"):
        out.append("\033[0m")
    return "".join(out)


def _box_line(content: str, width: int, *, border_color: bool = False) -> str:
    inner = max(10, width - 4)
    clipped = _truncate_ansi(content, inner)
    pad = max(0, inner - _visible_len(clipped))
    left = tui.dim("│ ", enabled=border_color)
    right = tui.dim(" │", enabled=border_color)
    return f"{left}{clipped}{' ' * pad}{right}"


def _box_top(title: str, width: int, *, border_color: bool = False) -> str:
    inner = max(10, width - 2)
    label = f" {title} " if title else ""
    if _visible_len(label) > inner - 2:
        label = _truncate_ansi(label, max(0, inner - 2)) + " "
    fill = max(0, inner - _visible_len(label))
    left_fill = 1
    right_fill = max(0, fill - left_fill)
    line = f"╭{'─' * left_fill}{label}{'─' * right_fill}╮"
    return tui.dim(line, enabled=border_color)


def _box_bottom(width: int, *, border_color: bool = False) -> str:
    inner = max(10, width - 2)
    return tui.dim(f"╰{'─' * inner}╯", enabled=border_color)


def _box_sep(width: int, *, border_color: bool = False) -> str:
    inner = max(10, width - 2)
    return tui.dim(f"├{'─' * inner}┤", enabled=border_color)


def _progress_bar(done_n: int, total_n: int, width: int = 10) -> str:
    if total_n <= 0:
        return "[" + ("░" * width) + "]"
    ratio = max(0.0, min(1.0, done_n / total_n))
    filled = int(round(ratio * width))
    filled = max(0, min(width, filled))
    return "[" + ("█" * filled) + ("░" * (width - filled)) + "]"


def _format_contract_badge(audit_report: dict | None, *, color: bool = False) -> str:
    if not isinstance(audit_report, dict):
        return ""
    violations = audit_report.get("violations")
    if isinstance(violations, list):
        count = len(violations)
    else:
        count = int(audit_report.get("violationCount") or audit_report.get("violations_count") or 0)
    if count <= 0:
        return f"AUDIT: {tui.ok('CLEAN', enabled=color)}"
    noun = "VIOLATION" if count == 1 else "VIOLATIONS"
    return f"AUDIT: {tui.err(f'{count} {noun}', enabled=color)}"


def _highlight_mentions(text: str, *, color: bool = False) -> str:
    if not color or not text:
        return text
    return _MENTION_RE.sub(lambda m: tui.info(m.group(1), enabled=True), text)


def _owns_summary(member: dict) -> str:
    owns = member.get("owns") or member.get("ownedPaths") or member.get("paths")
    if isinstance(owns, (list, tuple)):
        items = [str(x).strip() for x in owns if str(x).strip()]
        if not items:
            return ""
        if len(items) <= 2:
            return ", ".join(items)
        return f"{items[0]}, {items[1]} +{len(items) - 2}"
    if isinstance(owns, str) and owns.strip():
        return owns.strip()
    return ""


def _tail_file_lines(path: str | None, limit: int = 10) -> list[str]:
    if not path or not os.path.isfile(path):
        return []
    try:
        with open(path, "rb") as stream:
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            if size <= 0:
                return []
            read_size = min(size, 16384)
            stream.seek(-read_size, os.SEEK_END)
            data = stream.read(read_size)
    except OSError:
        return []
    lines = [" ".join(ln.split()) for ln in data.decode("utf-8", errors="replace").splitlines() if ln.strip()]
    return lines[-limit:]


def _build_drawer_lines(
    team_dir: str,
    team: dict,
    member_name: str | None,
    member: dict | None,
    drawer: str,
    audit_report: dict | None,
) -> tuple[str, list[str]]:
    target = member_name or "member"
    if drawer == "logs":
        title = f"Logs: @{target}" if member_name else "Logs: (no members)"
        log_path = member.get("logPath") if isinstance(member, dict) else None
        lines = _tail_file_lines(log_path, limit=10)
        if not lines and isinstance(member, dict):
            report = str(member.get("lastReport") or member.get("note") or "").strip()
            if report:
                lines = [ln.strip() for ln in report.splitlines() if ln.strip()][-10:]
        if not lines:
            lines = ["(no members yet)" if not member_name else "(no log lines)"]
        return title, lines
    if drawer == "diff":
        title = f"Diffstat: @{target}" if member_name else "Diffstat: (no members)"
        try:
            diff_info = collect_team_diffs(team_dir, member_name, stat_only=True)
        except Exception as exc:  # pragma: no cover - defensive
            return title, [f"(diff unavailable: {exc})"]
        lines: list[str] = []
        if isinstance(diff_info, dict):
            for entry in diff_info.get("members") or []:
                if not isinstance(entry, dict):
                    continue
                stat = str(entry.get("stat") or "").strip()
                if stat:
                    lines.extend(stat.splitlines())
            if not lines:
                summary = str(diff_info.get("summary") or "").strip()
                if summary:
                    lines.append(summary)
        if not lines and isinstance(member, dict):
            changed = member.get("changedFiles") or []
            lines = [f"changed: {f}" for f in changed[:10]]
        if not lines:
            lines = ["(no diff changes)"]
        return title, lines[:10]
    # drawer == "check"
    title = "Contract Audit"
    report = audit_report if isinstance(audit_report, dict) else audit_team_contracts(team)
    violations = report.get("violations") if isinstance(report, dict) else None
    if not violations:
        return title, ["CLEAN — no contract violations detected."]
    lines = []
    for v in list(violations)[:10]:
        if isinstance(v, dict):
            m = v.get("member") or "?"
            rule = v.get("rule") or v.get("kind") or "violation"
            path = v.get("path") or ""
            lines.append(f"[{m}] {rule}: {path}".rstrip(": "))
        else:
            lines.append(str(v))
    return title, lines[:10]


def render_watch_frame(
    team: dict,
    board_msgs: list[dict],
    *,
    tick: int = 0,
    color: bool = False,
    now_ts: float | None = None,
    selected_idx: int = 0,
    drawer: str | None = None,
    audit_report: dict | None = None,
    drawer_lines: list[str] | None = None,
    width: int = 96,
    interactive: bool = False,
) -> str:
    """Render a deterministic multi-line watch dashboard frame."""
    frame_width = max(48, int(width))
    name = str(team.get("name") or team.get("slug") or "team")
    status = str(team.get("status") or "unknown")
    base_head = (str(team.get("baseHead") or "-") or "-")[:12]
    goal = str(team.get("goal") or "").strip()
    protected = team.get("protectedPaths") or team.get("protected_paths") or []
    elapsed = _format_elapsed(team.get("createdAt") or team.get("updatedAt"), now_ts=now_ts)

    members_map = team.get("members") or {}
    members = [m for m in members_map.values() if isinstance(m, dict)]
    total_n = len(members)
    running_n = sum(1 for m in members if m.get("status") == "running")
    done_n = sum(1 for m in members if m.get("status") in ("done", "completed"))
    failed_n = sum(1 for m in members if m.get("status") == "failed")

    status_styled = tui.ok(status, enabled=color) if status == "active" else tui.dim(status, enabled=color)
    bar = _progress_bar(done_n, total_n, width=10)
    progress_txt = f"{bar} {done_n}/{total_n} done · {running_n} running · {failed_n} failed"
    badge = _format_contract_badge(audit_report, color=color)

    lines: list[str] = []
    # Header box
    lines.append(_box_top(f"Team: {name}", frame_width, border_color=color))
    lines.append(_box_line(f"[{status_styled}]  Base HEAD: {base_head}  elapsed={elapsed}", frame_width, border_color=color))
    header_progress = progress_txt if not badge else f"{progress_txt}  |  {badge}"
    lines.append(_box_line(header_progress, frame_width, border_color=color))
    if goal:
        lines.append(_box_line(f"Goal: {goal}", frame_width, border_color=color))
    if protected:
        prot_str = ", ".join(str(p) for p in protected) if isinstance(protected, (list, tuple)) else str(protected)
        lines.append(_box_line(f"Protected: {tui.dim(prot_str, enabled=color)}", frame_width, border_color=color))
    lines.append(_box_bottom(frame_width, border_color=color))

    # Members Kanban/Roster panel
    lines.append(_box_top("Members", frame_width, border_color=color))
    if not members:
        lines.append(_box_line("(none)", frame_width, border_color=color))
    else:
        spinner_ch = _SPINNER_FRAMES[tick % len(_SPINNER_FRAMES)]
        clamped_idx = max(0, min(total_n - 1, int(selected_idx)))
        show_selector = bool(interactive or drawer in _VALID_DRAWERS)
        for idx, m in enumerate(members):
            m_name = str(m.get("name") or "member")
            m_role = str(m.get("role") or "").strip()
            m_status = str(m.get("status") or "unknown")
            is_selected = show_selector and idx == clamped_idx
            pointer = tui.info("▸", enabled=color) if is_selected else " "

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

            role_part = f" <{m_role}>" if m_role else ""
            wt_label = _member_wt_label(m)
            owns_txt = _owns_summary(m)
            owns_part = f" owns={owns_txt}" if owns_txt else ""
            changed_n = len(m.get("changedFiles") or [])
            merged_badge = f" [{tui.ok('merged', enabled=color)}]" if m.get("merged") else ""

            if m_status == "running":
                activity = _extract_latest_activity(m.get("logPath"), max_len=64)
            else:
                report = str(m.get("lastReport") or m.get("note") or "").strip()
                if report:
                    first_line = next((ln.strip() for ln in report.splitlines() if ln.strip()), "")
                    activity = first_line[:61] + "..." if len(first_line) > 64 else first_line
                else:
                    activity = _extract_latest_activity(m.get("logPath"), max_len=64)
            activity_part = f" — {tui.dim(activity, enabled=color)}" if activity else ""

            row = (
                f"{pointer} {icon} {tui.bold(m_name, enabled=color)}{role_part} ({status_txt}) "
                f"[{wt_label}]{owns_part} changed={changed_n}{merged_badge}{activity_part}"
            )
            lines.append(_box_line(row, frame_width, border_color=color))
    lines.append(_box_bottom(frame_width, border_color=color))

    # Optional Inspector Drawer panel
    if drawer in _VALID_DRAWERS and drawer_lines is not None:
        selected_member = members[max(0, min(total_n - 1, int(selected_idx)))] if members else None
        sel_name = str(selected_member.get("name") or "") if isinstance(selected_member, dict) else ""
        if drawer == "logs":
            drawer_title = f"Logs: @{sel_name}" if sel_name else "Logs: (no members)"
        elif drawer == "diff":
            drawer_title = f"Diffstat: @{sel_name}" if sel_name else "Diffstat: (no members)"
        else:
            drawer_title = "Contract Audit"
        lines.append(_box_top(drawer_title, frame_width, border_color=color))
        shown = list(drawer_lines)[:10]
        if not shown:
            shown = ["(empty)"]
        for dline in shown:
            lines.append(_box_line(str(dline), frame_width, border_color=color))
        lines.append(_box_bottom(frame_width, border_color=color))

    # Shared Message Board panel
    tail_msgs = list(board_msgs or [])[-5:]
    lines.append(_box_top("Board", frame_width, border_color=color))
    if not tail_msgs:
        lines.append(_box_line("(no messages)", frame_width, border_color=color))
    else:
        for msg in tail_msgs:
            seq = msg.get("seq", "?")
            sender = str(msg.get("sender") or "?")
            text = " ".join(str(msg.get("text") or "").split())
            highlighted = _highlight_mentions(text, color=color)
            sender_lower = sender.lower()
            if sender_lower in ("system", "sys"):
                sender_styled = tui.dim(sender, enabled=color)
                body_styled = tui.dim(highlighted, enabled=color)
            elif sender_lower in ("coord", "coordinator", "lead"):
                sender_styled = tui.warn(sender, enabled=color)
                body_styled = highlighted
            else:
                sender_styled = sender
                body_styled = highlighted
            lines.append(_box_line(f"#{seq} {sender_styled}: {body_styled}", frame_width, border_color=color))
    lines.append(_box_bottom(frame_width, border_color=color))

    if interactive:
        footer = "↑/↓ or j/k select · l logs · d diff · c check · r refresh · q quit"
    else:
        footer = "Ctrl-C to exit watch" if running_n > 0 else "All members settled."
    lines.append(tui.dim(footer, enabled=color))
    return "\n".join(lines)


def _handle_watch_key(
    key: str,
    *,
    selected_idx: int,
    member_count: int,
    drawer: str | None,
) -> tuple[int, str | None, bool, bool]:
    """Handle a single key press in watch mode.

    Returns (new_selected_idx, new_drawer, force_refresh, should_quit).
    """
    if key in ("q", "\x03"):
        return selected_idx, drawer, False, True
    if key in ("j", "\x1b[B"):
        if member_count > 0:
            return (selected_idx + 1) % member_count, drawer, False, False
        return 0, drawer, False, False
    if key in ("k", "\x1b[A"):
        if member_count > 0:
            return (selected_idx - 1) % member_count, drawer, False, False
        return 0, drawer, False, False
    if key == "l":
        return selected_idx, (None if drawer == "logs" else "logs"), True, False
    if key == "d":
        return selected_idx, (None if drawer == "diff" else "diff"), True, False
    if key == "c":
        return selected_idx, (None if drawer == "check" else "check"), True, False
    if key == "r":
        return selected_idx, drawer, True, False
    return selected_idx, drawer, False, False

def _read_key_nonblocking(fd: int, timeout: float) -> str | None:
    if timeout <= 0:
        return None
    try:
        ready, _, _ = select.select([fd], [], [], timeout)
    except (OSError, ValueError):
        time.sleep(timeout)
        return None
    if not ready:
        return None
    try:
        chunk = os.read(fd, 8)
    except OSError:
        return None
    if not chunk:
        return None
    text = chunk.decode("utf-8", errors="ignore")
    if text.startswith("\x1b[") and len(text) >= 3:
        return text[:3]
    return text[:1] if text else None

def _is_tty(stream) -> bool:
    if os.environ.get("TERM", "").strip().lower() == "dumb":
        return False
    isatty = getattr(stream, "isatty", None)
    if not callable(isatty):
        return False
    with contextlib.suppress(Exception):
        return bool(isatty())
    return False

def _terminal_width(stream) -> int:
    try:
        size = os.get_terminal_size(stream.fileno())
        if size.columns > 0:
            return size.columns
    except Exception:
        pass
    return shutil_cols()

def shutil_cols() -> int:
    env_cols = os.environ.get("COLUMNS", "").strip()
    if env_cols.isdigit() and int(env_cols) >= 48:
        return int(env_cols)
    return 96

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

    board_msgs, _ = read_board_messages(team_dir, limit=6)
    is_tty = _is_tty(out)
    color = tui.use_color(out)
    width = _terminal_width(out)

    with contextlib.suppress(Exception):
        audit_report: dict | None = audit_team_contracts(team)
    if "audit_report" not in locals():
        audit_report = None

    if once or not is_tty:
        frame = render_watch_frame(
            team,
            board_msgs,
            tick=0,
            color=color,
            audit_report=audit_report,
            width=width,
            interactive=False,
        )
        out.write(frame + "\n")
        out.flush()
        return 0

    sleep_interval = max(0.1, float(interval))
    deadline = (time.monotonic() + float(timeout)) if timeout is not None else None
    tick = 0
    selected_idx = 0
    drawer: str | None = None
    force_refresh = False

    use_raw_input = (stream is None or out is sys.stdout) and _is_tty(sys.stdin) and is_tty
    stdin_is_tty = False
    stdin_fd: int | None = None
    old_termios = None
    termios_mod = None
    tty_mod = None
    if use_raw_input:
        with contextlib.suppress(Exception):
            stdin_fd = sys.stdin.fileno()
            import termios as _termios
            import tty as _tty

            termios_mod = _termios
            tty_mod = _tty
            old_termios = termios_mod.tcgetattr(stdin_fd)
            tty_mod.setcbreak(stdin_fd)
            stdin_is_tty = True

    interactive = stdin_is_tty

    out.write("\033[?25l")
    out.flush()
    try:
        while True:
            if deadline is not None and time.monotonic() >= deadline:
                return 1
            if tick > 0 or force_refresh:
                force_refresh = False
                team = reconcile_team_state(team_dir)
                if not team:
                    return 1
                board_msgs, _ = read_board_messages(team_dir, limit=6)
                with contextlib.suppress(Exception):
                    audit_report = audit_team_contracts(team)

            members_map = team.get("members") or {}
            member_names = [k for k, v in members_map.items() if isinstance(v, dict)]
            member_objs = [members_map[k] for k in member_names]
            selected_idx = max(0, min(len(member_names) - 1, selected_idx)) if member_names else 0

            drawer_title: str | None = None
            drawer_lines: list[str] | None = None
            if drawer in _VALID_DRAWERS:
                sel_name = member_names[selected_idx] if member_names else None
                sel_member = member_objs[selected_idx] if member_objs else None
                drawer_title, drawer_lines = _build_drawer_lines(
                    team_dir, team, sel_name, sel_member, drawer, audit_report
                )
                _ = drawer_title

            width = _terminal_width(out)
            frame = render_watch_frame(
                team,
                board_msgs,
                tick=tick,
                color=color,
                audit_report=audit_report,
                selected_idx=selected_idx,
                drawer=drawer,
                drawer_lines=drawer_lines,
                width=width,
                interactive=interactive,
            )
            out.write("\033[H\033[J" + frame + "\n")
            out.flush()

            any_running = any(m.get("status") == "running" for m in member_objs)
            if not any_running and not keep_open:
                return 0

            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return 1
                wait_for = min(sleep_interval, remaining)
            else:
                wait_for = sleep_interval

            if stdin_is_tty and stdin_fd is not None:
                key = _read_key_nonblocking(stdin_fd, wait_for)
                if key is not None:
                    selected_idx, drawer, force_refresh, should_quit = _handle_watch_key(
                        key,
                        selected_idx=selected_idx,
                        member_count=len(member_names),
                        drawer=drawer,
                    )
                    if should_quit:
                        return 0
            else:
                time.sleep(wait_for)
            tick += 1
    except KeyboardInterrupt:
        return 0
    finally:
        if stdin_is_tty and stdin_fd is not None and termios_mod is not None and old_termios is not None:
            with contextlib.suppress(Exception):
                termios_mod.tcsetattr(stdin_fd, termios_mod.TCSADRAIN, old_termios)
        with contextlib.suppress(Exception):
            out.write("\033[?25h")
            out.flush()
