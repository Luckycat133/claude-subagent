"""Read Claude JSON output and session transcripts, and format run reports."""

import json
import os
import re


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
                txt_lines = [l.strip() for l in block["text"].splitlines() if l.strip()]
                if txt_lines:
                    last_text = block["text"].strip()
                    activity = txt_lines[-1][:200]
                break
    return model, activity, last_text


def clean_output(raw_text: str):
    """Strip ANSI escapes and locate/parse the final result JSON payload (supports stream-json & json)."""
    cleaned = ANSI_ESCAPE.sub("", raw_text or "")
    # Prefer a final result event, then a result/session payload, then any JSON
    # object. Within each category the last event wins.
    best = None
    best_priority = 0
    for line in cleaned.splitlines():
        line = line.strip()
        if not (line.startswith("{") and line.endswith("}")):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("type") == "result":
            priority = 2
        elif "result" in obj or "session_id" in obj:
            priority = 1
        else:
            priority = 0
        if priority >= best_priority:
            best, best_priority = obj, priority

    if best is not None:
        return best

    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        try:
            obj = json.loads(cleaned[start : end + 1])
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass

    return None


def _encode_claude_project_dir(cwd: str) -> str:
    return re.sub(r"[^a-zA-Z0-9-]", "-", os.path.abspath(cwd))


def recover_session_telemetry(cwd: str, session_uuid: str, claude_projects_dir: str = None) -> dict:
    """Inspect Claude Code's native session JSONL on timeout/crash to recover model, turns, and last activity."""
    if not session_uuid:
        return {}
    projects_root = claude_projects_dir or os.path.expanduser("~/.claude/projects")
    if not os.path.isdir(projects_root):
        return {}

    candidates = []
    for path_variant in (os.path.abspath(cwd), os.path.realpath(cwd)):
        encoded = _encode_claude_project_dir(path_variant)
        cand = os.path.join(projects_root, encoded, f"{session_uuid}.jsonl")
        if cand not in candidates:
            candidates.append(cand)

    transcript_path = next((p for p in candidates if os.path.isfile(p)), None)
    if not transcript_path:
        return {}

    model = None
    num_turns = 0
    last_activity = None

    try:
        with open(transcript_path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(entry, dict):
                    continue

                etype = entry.get("type")
                if etype == "cost-state":
                    mu = entry.get("modelUsage")
                    if isinstance(mu, dict) and mu:
                        model = list(mu.keys())[0]
                elif etype == "assistant":
                    num_turns += 1
                    msg_model, msg_act, _ = _extract_activity_from_assistant_message(entry.get("message"))
                    if msg_model:
                        model = msg_model
                    if msg_act:
                        last_activity = msg_act
    except Exception:
        return {"exists": True, "transcript_path": transcript_path}

    return {
        "exists": True,
        "transcript_path": transcript_path,
        "model": model,
        "num_turns": num_turns,
        "last_activity": last_activity,
    }


def extract_actual_model(payload: dict, fallback_model: str) -> str:
    """Extract canonical model name actually executed from Claude Code payload."""
    if payload and isinstance(payload, dict):
        model_usage = payload.get("modelUsage")
        if model_usage and isinstance(model_usage, dict) and len(model_usage) > 0:
            return list(model_usage.keys())[0]
        if payload.get("model"):
            return payload.get("model")
    return fallback_model or "default"


def is_free_or_local_model(actual_model: str = None, provider: str = None) -> bool:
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
    actual_model: str = None,
    provider: str = None,
    recovered_turns: int = None,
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

    is_free_or_local = is_free_or_local_model(actual_model=actual_model, provider=provider)
    cost = payload.get("total_cost_usd") if isinstance(payload, dict) else None
    if is_free_or_local:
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
    if not lines:
        return "(no error output recorded)"
    return "\n".join("  " + line for line in lines[-max_lines:])


def format_delivery_report(
    text: str,
    max_lines: int = None,
    max_chars: int = None,
) -> str:
    """Clean and return the full Markdown delivery report (no truncation unless explicitly requested)."""
    cleaned = ANSI_ESCAPE.sub("", text or "").strip()
    filtered_lines = []
    for line in cleaned.splitlines():
        if line.startswith("[claude-code:") or line.startswith("auth:") or line.startswith("crouter:"):
            continue
        filtered_lines.append(line)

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
