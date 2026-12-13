"""Read Claude JSON output and session transcripts, track live stream events, and format reports."""
from __future__ import annotations

import json
import os
import re
import shlex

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
                for key in ("command", "file_path", "path", "pattern", "query"):
                    if isinstance(tinp, dict) and tinp.get(key):
                        hint = str(tinp[key]).splitlines()[0][:120]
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
        if ev.get("session_id"):
            self.session_id = ev.get("session_id")
        etype = ev.get("type")
        if etype == "system" and ev.get("subtype") == "init":
            if ev.get("model"):
                self.model = ev.get("model")
            return None
        if etype == "assistant":
            self.turns += 1
            msg_model, msg_act, msg_txt = _extract_activity_from_assistant_message(ev.get("message"))
            if msg_model:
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
    # Legacy JSON results can omit the type. Progress events also carry session IDs.
    return obj is not None and (obj.get("type") == "result" or ("type" not in obj and "result" in obj))


def clean_output(raw_text: str):
    """Return the last explicit result, falling back to a legacy JSON result."""
    cleaned = ANSI_ESCAPE.sub("", raw_text or "")
    explicit = legacy = None
    # Only newlines delimit NDJSON; other Unicode line separators can occur in strings.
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

    # Pretty-printed JSON, possibly surrounded by non-JSON log lines.
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start != -1 and end > start:
        obj = parse_stream_event(cleaned[start : end + 1])
        if _is_result(obj):
            return obj
    return None


def _encode_claude_project_dir(cwd: str) -> str:
    return re.sub(r"[^a-zA-Z0-9-]", "-", os.path.abspath(cwd))


def recover_session_telemetry(cwd: str, session_uuid: str, claude_projects_dir: str | None = None) -> dict:
    """Inspect Claude Code's native session JSONL on timeout/crash to recover model, turns, and last activity."""
    if not session_uuid:
        return {}
    projects_root = claude_projects_dir or os.path.expanduser("~/.claude/projects")
    if not os.path.isdir(projects_root):
        return {}

    candidates = []
    for path_variant in (os.path.abspath(cwd), os.path.realpath(cwd)):
        cand = os.path.join(projects_root, _encode_claude_project_dir(path_variant), f"{session_uuid}.jsonl")
        if cand not in candidates:
            candidates.append(cand)

    transcript_path = next((p for p in candidates if os.path.isfile(p)), None)
    if not transcript_path:
        return {}

    model, num_turns, last_activity = None, 0, None
    try:
        with open(transcript_path, "r", encoding="utf-8", errors="replace") as stream:
            for raw_line in stream:
                entry = parse_stream_event(raw_line)
                if not entry:
                    continue
                etype = entry.get("type")
                if etype == "cost-state":
                    mu = entry.get("modelUsage")
                    if isinstance(mu, dict) and mu:
                        model = next(iter(mu.keys()))
                elif etype == "assistant":
                    num_turns += 1
                    msg_model, msg_act, _ = _extract_activity_from_assistant_message(entry.get("message"))
                    model = msg_model or model
                    last_activity = msg_act or last_activity
    except (OSError, ValueError):
        return {"exists": True, "transcript_path": transcript_path}

    return {
        "exists": True,
        "transcript_path": transcript_path,
        "model": model,
        "num_turns": num_turns,
        "last_activity": last_activity,
    }


def recover_transcript_with_worktree(
    target_cwd: str, session_uuid: str, worktree_path: str | None = None, *, recover_fn=None
) -> dict:
    """Recover session transcript preferring `worktree_path` when present, falling back to `target_cwd`."""
    if not session_uuid:
        return {}
    probe = recover_session_telemetry if recover_fn is None else recover_fn
    if worktree_path and os.path.isdir(worktree_path):
        rec = probe(worktree_path, session_uuid)
        if rec:
            return rec
    return probe(target_cwd, session_uuid)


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
    payload: dict, elapsed_sec: float, actual_model: str | None = None, provider: str | None = None, recovered_turns: int | None = None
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


def truncate_error(text: str, max_lines: int = 12) -> str:
    """Return last N actionable lines of failure."""
    cleaned = ANSI_ESCAPE.sub("", text or "")
    lines = [
        line.strip()
        for line in cleaned.splitlines()
        if line.strip() and not line.startswith("[claude-code:") and not line.startswith("auth:")
    ]
    return "\n".join("  " + line for line in lines[-max_lines:]) if lines else "(no error output recorded)"


def format_delivery_report(text: str, max_lines: int | None = None, max_chars: int | None = None) -> str:
    """Clean and return the full Markdown delivery report (no truncation unless explicitly requested)."""
    cleaned = ANSI_ESCAPE.sub("", text or "").strip()
    filtered_lines = [
        line
        for line in cleaned.splitlines()
        if not (line.startswith(("[claude-code:", "auth:", "crouter:")))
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

    if json_output:
        duration_ms = payload.get("duration_ms") if isinstance(payload, dict) else None
        num_turns = (payload.get("num_turns") if isinstance(payload, dict) else None) or effective_turns
        cost = payload.get("total_cost_usd") if isinstance(payload, dict) else None
        free_or_local = is_free_or_local_model(actual_model, eff_provider)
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
                "model": actual_model,
                "strictMcp": outcome["eff_strict_mcp"],
                "chrome": outcome["chrome"],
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
    session_label = f"#{numeric_id} (\"{display_title}\")" if numeric_id else (f"\"{display_title}\"" if display_title else "")
    session_str = f" Session {session_label} |" if session_label else ""
    metrics_str = format_metrics(payload, elapsed_sec, actual_model=actual_model, provider=eff_provider, recovered_turns=effective_turns)
    metrics_suffix = f" | {metrics_str}" if metrics_str else ""
    lines = [f"### [Claude Subagent: {status_label}]{session_str} Model: `{actual_model}`{metrics_suffix}"]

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
            lines.append(f"**Resume:** `claude-subagent send {numeric_id} {cwd_hint}\"Continue from where you stopped.\"`")
        lines.append("**Error (Actionable Details):**")
        lines.append(truncate_error(error_blob))
    else:
        lines.append("**Subagent Delivery & Review Report:**")
        lines.append(format_delivery_report(result_text, max_chars=max_output_chars))

    return "\n".join(lines)
