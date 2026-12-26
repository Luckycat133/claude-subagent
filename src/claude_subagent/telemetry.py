"""Read Claude JSON output and session transcripts, track live stream events, and format reports."""
from __future__ import annotations

import json
import os
import re
import shlex

from .configuration import get_claude_config_dir

ANSI_ESCAPE = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")


def parse_stream_event(line: str):
    """Parse a single NDJSON line from `claude --output-format stream-json`."""
    stripped = ANSI_ESCAPE.sub("", line or "").strip()
    if not stripped.startswith("{"):
        return None
    try:
        obj = json.loads(stripped)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        return None


_ORCHESTRATION_TOOLS = {
    "Task",
    "SendMessage",
    "ListAgents",
    "EnterWorktree",
    "ExitWorktree",
    "TaskStop",
    "Monitor",
    "Workflow",
    "ScheduleWakeup",
    "CronCreate",
}


def _first_line(value, max_len: int) -> str:
    """Return the first stripped line of `value` truncated to `max_len`, safely handling empty text."""
    lines = str(value or "").splitlines()
    return lines[0][:max_len].strip() if lines else ""


def _extract_activity_from_assistant_message(msg: dict) -> tuple:
    """Return (model_or_none, activity_or_none, text_or_none) from a Claude assistant message."""
    if not isinstance(msg, dict):
        return None, None, None
    model = msg.get("model") or None
    activity = None
    last_text = None
    content = msg.get("content")
    if isinstance(content, list):
        for block in reversed(content):
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "tool_use":
                tname = block.get("name", "tool")
                tinp = block.get("input") or {}
                hint = ""
                if isinstance(tinp, dict):
                    if tname == "SendMessage":
                        recipient = str(tinp.get("recipient") or tinp.get("to") or "").strip()
                        preview = _first_line(tinp.get("content") or tinp.get("message") or tinp.get("text"), 80)
                        if recipient and preview:
                            hint = f"to {recipient}: {preview}"
                        elif recipient:
                            hint = f"to {recipient}"
                        elif preview:
                            hint = preview
                    elif tname in ("Task", "Agent"):
                        subagent_type = str(tinp.get("subagent_type") or tinp.get("name") or "").strip()
                        desc = _first_line(tinp.get("description") or tinp.get("prompt"), 100)
                        if subagent_type and desc:
                            hint = f"{subagent_type}: {desc}"[:120]
                        elif subagent_type or desc:
                            hint = (subagent_type or desc)[:120]
                    elif tname in _ORCHESTRATION_TOOLS:
                        for key in ("name", "description", "reason", "command", "cron", "prompt", "query"):
                            if tinp.get(key):
                                hint = _first_line(tinp[key], 120)
                                break
                    else:
                        subagent_type = str(tinp.get("subagent_type") or "").strip()
                        if subagent_type:
                            desc = str(tinp.get("description") or "").strip()
                            hint = _first_line(f"{subagent_type}: {desc}" if desc else subagent_type, 120)
                        else:
                            for key in ("command", "file_path", "path", "pattern", "query", "skill", "url", "description"):
                                if tinp.get(key):
                                    hint = _first_line(tinp[key], 120)
                                    break
                activity = f"Tool `{tname}`" + (f": {hint}" if hint else "")
                break
            if btype == "text" and block.get("text", "").strip():
                txt_lines = [line.strip() for line in block["text"].splitlines() if line.strip()]
                if txt_lines:
                    last_text = block["text"].strip()
                    activity = txt_lines[-1][:200]
                break
    return model, activity, last_text


class StreamStateTracker:
    """Stateful accumulator for live `stream-json` NDJSON events during a subagent run."""

    def __init__(self, initial_session_id: str | None = None):
        self.session_id = initial_session_id
        self.model = None
        self.turns = 0
        self.last_activity = None
        self.last_text = None
        self.last_reported_activity = None

    def consume_line(self, line: str):
        """Ingest one stdout line and return a new progress activity string when changed, else None."""
        ev = parse_stream_event(line)
        if not ev:
            return None
        if ev.get("session_id") and (not ev.get("parent_tool_use_id") or not self.session_id):
            self.session_id = ev.get("session_id")
        etype = ev.get("type")
        if etype == "system" and ev.get("subtype") == "init":
            if ev.get("model"):
                self.model = ev.get("model")
            return None
        if etype == "assistant":
            is_subagent = bool(ev.get("parent_tool_use_id"))
            msg_model, msg_act, msg_txt = _extract_activity_from_assistant_message(ev.get("message"))
            if is_subagent:
                if msg_act:
                    nested_act = f"[subagent] {msg_act}"
                    self.last_activity = nested_act
                    if nested_act != self.last_reported_activity:
                        self.last_reported_activity = nested_act
                        return nested_act
                return None
            self.turns += 1
            if msg_model and (msg_model != "<synthetic>" or self.model is None):
                self.model = msg_model
            if msg_txt:
                self.last_text = msg_txt
            if msg_act:
                self.last_activity = msg_act
                if msg_act != self.last_reported_activity:
                    self.last_reported_activity = msg_act
                    return msg_act
        return None


def _is_result(obj) -> bool:
    return obj is not None and (obj.get("type") == "result" or ("type" not in obj and "result" in obj))


def clean_output(raw_text: str):
    """Return the last explicit result, falling back to a legacy JSON result."""
    cleaned = ANSI_ESCAPE.sub("", raw_text or "")
    explicit = legacy = None
    for line in cleaned.split("\n"):
        obj = parse_stream_event(line)
        if not _is_result(obj):
            continue
        if obj.get("type") == "result":
            explicit = obj
        else:
            legacy = obj
    if explicit or legacy:
        return explicit or legacy

    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start != -1 and end > start:
        obj = parse_stream_event(cleaned[start : end + 1])
        if _is_result(obj):
            return obj
    return None


def _encode_claude_project_dir(cwd: str) -> str:
    return re.sub(r"[^a-zA-Z0-9-]", "-", os.path.abspath(cwd))


def recover_session_telemetry(
    cwd: str,
    session_uuid: str,
    claude_projects_dir: str | None = None,
    worktree_path: str | None = None,
) -> dict:
    """Locate Claude Code's native session JSONL (trying worktree_path then cwd) and recover model/turns/activity."""
    if not session_uuid or session_uuid == "N/A":
        return {}
    projects_root = claude_projects_dir or os.path.join(get_claude_config_dir(), "projects")
    if not os.path.isdir(projects_root):
        return {}

    bases: list[str] = []
    for base in (worktree_path, cwd):
        if not base:
            continue
        for variant in (os.path.abspath(base), os.path.realpath(base)):
            if variant not in bases:
                bases.append(variant)

    transcript_path = next(
        (
            cand
            for base in bases
            for cand in (os.path.join(projects_root, _encode_claude_project_dir(base), f"{session_uuid}.jsonl"),)
            if os.path.isfile(cand)
        ),
        None,
    )
    if not transcript_path:
        return {}

    model, num_turns, last_activity = None, 0, None
    try:
        with open(transcript_path, encoding="utf-8", errors="replace") as stream:
            for raw_line in stream:
                if '"assistant"' not in raw_line and '"cost-state"' not in raw_line:
                    continue
                entry = parse_stream_event(raw_line)
                if not entry:
                    continue
                etype = entry.get("type")
                if etype == "cost-state":
                    mu = entry.get("modelUsage")
                    if isinstance(mu, dict) and mu:
                        cand_model = next(iter(mu.keys()))
                        if cand_model and cand_model != "<synthetic>":
                            model = cand_model
                elif etype == "assistant":
                    num_turns += 1
                    msg_model, msg_act, _ = _extract_activity_from_assistant_message(entry.get("message"))
                    if msg_model and (msg_model != "<synthetic>" or model is None):
                        model = msg_model
                    last_activity = msg_act or last_activity
    except (OSError, ValueError):
        return {
            "exists": True,
            "transcript_path": transcript_path,
            "model": model,
            "num_turns": num_turns,
            "last_activity": last_activity,
        }

    return {
        "exists": True,
        "transcript_path": transcript_path,
        "model": model,
        "num_turns": num_turns,
        "last_activity": last_activity,
    }


def extract_actual_model(payload: dict, fallback_model: str) -> str:
    """Extract canonical model name actually executed from Claude Code payload."""
    if isinstance(payload, dict):
        model_usage = payload.get("modelUsage")
        if isinstance(model_usage, dict) and model_usage:
            return next(iter(model_usage.keys()))
        if payload.get("model"):
            return payload.get("model")
    return fallback_model or "default"


def is_free_or_local_model(actual_model: str | None = None, provider: str | None = None) -> bool:
    model_l = (actual_model or "").lower()
    prov_l = (provider or "").lower()
    return (
        model_l.endswith(":free")
        or prov_l in ("ollama", "lmstudio", "local")
        or "ollama" in model_l
        or "-dflash" in model_l
    )


def format_metrics(
    payload: dict,
    elapsed_sec: float,
    actual_model: str | None = None,
    provider: str | None = None,
    recovered_turns: int | None = None,
) -> str:
    """Build concise telemetry snippet: duration, turns, optional cost (omitting fake USD on :free/local)."""
    parts = []
    duration_ms = payload.get("duration_ms") if isinstance(payload, dict) else None
    if isinstance(duration_ms, (int, float)) and duration_ms > 0:
        parts.append(f"{duration_ms / 1000.0:.1f}s")
    elif elapsed_sec is not None and elapsed_sec >= 0:
        parts.append(f"{elapsed_sec:.1f}s")

    num_turns = payload.get("num_turns") if isinstance(payload, dict) else None
    if not (isinstance(num_turns, int) and num_turns > 0) and isinstance(recovered_turns, int) and recovered_turns > 0:
        num_turns = recovered_turns
    if isinstance(num_turns, int) and num_turns > 0:
        parts.append(f"{num_turns} turn{'s' if num_turns != 1 else ''}")

    cost = payload.get("total_cost_usd") if isinstance(payload, dict) else None
    if is_free_or_local_model(actual_model=actual_model, provider=provider):
        parts.append("free")
    elif isinstance(cost, (int, float)) and cost > 0:
        parts.append(f"est. ${cost:.4f}")
    return " · ".join(parts)


def truncate_error(text: str, max_lines: int = 12, head_lines: int = 4) -> str:
    """Return actionable lines of failure keeping both leading error headers and tail details."""
    cleaned = ANSI_ESCAPE.sub("", text or "")
    lines = [
        line.strip()
        for line in cleaned.splitlines()
        if line.strip() and not line.startswith("[claude-code:") and not line.startswith("auth:")
    ]
    if not lines:
        return "(no error output recorded)"
    limit = max(1, int(max_lines))
    keep_head = max(0, min(int(head_lines), limit // 2))
    keep_tail = max(1, limit - keep_head)
    if len(lines) <= limit:
        return "\n".join("  " + line for line in lines)
    head = lines[:keep_head]
    tail = lines[-keep_tail:]
    omitted = len(lines) - len(head) - len(tail)
    out = ["  " + line for line in head]
    if omitted > 0:
        out.append(f"  ... ({omitted} lines omitted) ...")
    out.extend("  " + line for line in tail)
    return "\n".join(out)


def format_delivery_report(text: str, max_lines: int | None = None, max_chars: int | None = None) -> str:
    """Clean and return the full Markdown delivery report (no truncation unless explicitly requested)."""
    cleaned = ANSI_ESCAPE.sub("", text or "").strip()
    filtered_lines = [
        line
        for line in cleaned.splitlines()
        if not line.startswith(("[claude-code:", "auth:", "crouter:"))
    ]
    if not filtered_lines:
        return "Subagent completed the task with no text output."

    joined = "\n".join(filtered_lines)
    over_lines = bool(max_lines and max_lines > 0 and len(filtered_lines) > max_lines)
    over_chars = bool(max_chars and max_chars > 0 and len(joined) > max_chars)
    if over_lines or over_chars:
        truncated = "\n".join(filtered_lines[:max_lines]) if over_lines else joined
        if max_chars and max_chars > 0 and len(truncated) > max_chars:
            truncated = truncated[:max_chars].rstrip()
        return truncated + "\n\n... (Delivery report capped per explicit --max-output-chars limit)"
    return joined


def render_run_output(outcome: dict, *, json_output: bool = False) -> str:
    """Render either the `--json` structured envelope or the Markdown run report from `outcome`."""
    success = outcome["success"]
    payload = outcome["payload"]
    actual_model = outcome["actual_model"]
    requested_model = outcome.get("requested_model")
    eff_provider = outcome["eff_provider"]
    effective_turns = outcome["effective_turns"]
    elapsed_sec = outcome["elapsed_sec"]
    numeric_id = outcome["numeric_id"]
    display_title = outcome["display_title"]
    target_cwd = outcome["target_cwd"]
    worktree_path = outcome["worktree_path"]
    worktree_branch = outcome["worktree_branch"]
    git_summary = outcome["git_summary"]
    git_files = outcome["git_files"]
    result_text = outcome["result_text"]
    max_output_chars = outcome["max_output_chars"]
    last_activity = outcome["last_activity"]
    error_blob = outcome["error_blob"]

    if actual_model == "<synthetic>":
        fallback_label = requested_model or outcome.get("prior_model") or eff_provider or "default"
        resolved_model = fallback_label
        display_model = f"{fallback_label} (upstream error)"
    else:
        resolved_model = actual_model
        display_model = actual_model
    free_or_local = is_free_or_local_model(resolved_model, eff_provider)

    if json_output:
        duration_ms = payload.get("duration_ms") if isinstance(payload, dict) else None
        num_turns = (payload.get("num_turns") if isinstance(payload, dict) else None) or effective_turns
        cost = payload.get("total_cost_usd") if isinstance(payload, dict) else None
        envelope = {
            "ok": success,
            "status": "success" if success else outcome["final_status"],
            "exitCode": 0 if success else 1,
            "session": {
                "id": numeric_id,
                "uuid": outcome["session_uuid"],
                "title": display_title,
                "cwd": target_cwd,
                "worktreePath": worktree_path,
                "worktreeBranch": worktree_branch,
            },
            "route": {
                "source": outcome["route_source"],
                "backend": outcome["eff_backend"],
                "provider": eff_provider,
                "model": resolved_model,
                "strictMcp": outcome["eff_strict_mcp"],
                "chrome": outcome["chrome"],
                "effort": outcome.get("effort"),
            },
            "metrics": {
                "elapsedSec": round(elapsed_sec, 2),
                "durationMs": duration_ms,
                "turns": num_turns,
                "costUsd": None if free_or_local else cost,
                "isFreeOrLocal": free_or_local,
            },
            "git": {
                "summary": git_summary,
                "files": [{"status": sc, "path": p} for sc, p in git_files],
            },
            "report": format_delivery_report(result_text, max_chars=max_output_chars) if success else "",
            "lastActivity": last_activity,
            "error": None if success else truncate_error(error_blob),
        }
        return json.dumps(envelope, indent=2, ensure_ascii=False)

    status_label = "SUCCESS" if success else "FAILED"
    title_part = f' "{display_title}" |' if display_title else ""
    metrics_str = format_metrics(
        payload,
        elapsed_sec,
        actual_model=resolved_model,
        provider=eff_provider,
        recovered_turns=effective_turns,
    )
    metrics_suffix = f" | {metrics_str}" if metrics_str else ""
    lines = [f"### [Claude Subagent: {status_label}]{title_part} Model: `{display_model}`{metrics_suffix}"]

    if worktree_path:
        branch_part = f" (branch: `{worktree_branch}`)" if worktree_branch else ""
        lines.append(f"**Worktree:** `{worktree_path}`{branch_part}")

    if git_summary:
        lines.append(f"**Git Changes:** {git_summary}")
        for status_code, path in git_files[:15]:
            lines.append(f"  * `{status_code}` {path}")
        if len(git_files) > 15:
            lines.append(f"  * ... and {len(git_files) - 15} more files")
        lines.append("")

    if not success:
        if last_activity:
            lines.append(f"**Last Activity Before Interruption:** {last_activity}")
        if numeric_id:
            cwd_hint = f"-C {shlex.quote(target_cwd)} " if target_cwd != os.path.realpath(os.getcwd()) else ""
            lines.append(
                f'**Resume:** `claude-subagent send {numeric_id} {cwd_hint}"Continue from where you stopped."`'
            )
        lines.append("**Error (Actionable Details):**")
        lines.append(truncate_error(error_blob))
    else:
        lines.append("**Subagent Delivery & Review Report:**")
        lines.append(format_delivery_report(result_text, max_chars=max_output_chars))
        if numeric_id:
            lines.append("")
            cwd_hint = (
                f" -C {shlex.quote(target_cwd)}"
                if target_cwd and os.path.realpath(target_cwd) != os.path.realpath(os.getcwd())
                else ""
            )
            lines.append(f"ref: #{numeric_id} (follow-up: `claude-subagent send {numeric_id}{cwd_hint}`)")

    return "\n".join(lines)
