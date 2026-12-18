"""Read Claude JSON output and session transcripts, track live stream events, and format reports."""
from __future__ import annotations

import datetime
import json
import os
from pathlib import Path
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


def _nonneg_int(val) -> int:
    try:
        return max(0, int(val or 0))
    except (TypeError, ValueError):
        return 0


def extract_cache_creation_tokens(usage_obj: dict | None) -> int:
    if not isinstance(usage_obj, dict):
        return 0
    direct = _nonneg_int(usage_obj.get("cache_creation_input_tokens"))
    cc = usage_obj.get("cache_creation")
    if isinstance(cc, dict):
        e5m = _nonneg_int(cc.get("ephemeral_5m_input_tokens"))
        e1h = _nonneg_int(cc.get("ephemeral_1h_input_tokens"))
        return max(direct, e5m + e1h)
    return direct


_extract_cache_creation_tokens = extract_cache_creation_tokens


class StreamStateTracker:
    """Stateful accumulator for live `stream-json` NDJSON events during a subagent run."""

    def __init__(self, initial_session_id: str | None = None):
        self.session_id = initial_session_id
        self.model = None
        self.turns = 0
        self.last_activity = None
        self.last_text = None
        self.last_reported_activity = None
        self.usage = {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
        }
        self._message_usage_by_id: dict[tuple[str, ...], dict[str, int]] = {}
        self._anon_usage = {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
        }
        self._has_result_usage = False

    @staticmethod
    def _extract_usage_vals(usage_obj: dict | None) -> dict[str, int] | None:
        if not isinstance(usage_obj, dict):
            return None
        return {
            "input_tokens": _nonneg_int(usage_obj.get("input_tokens")),
            "output_tokens": _nonneg_int(usage_obj.get("output_tokens")),
            "cache_read_input_tokens": _nonneg_int(usage_obj.get("cache_read_input_tokens")),
            "cache_creation_input_tokens": _extract_cache_creation_tokens(usage_obj),
        }

    def _recompute_stream_usage(self) -> None:
        if self._has_result_usage:
            return
        totals = dict(self._anon_usage)
        for vals in self._message_usage_by_id.values():
            for k, v in vals.items():
                totals[k] = totals.get(k, 0) + v
        self.usage = totals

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
            msg = ev.get("message")
            msg_model, msg_act, msg_txt = _extract_activity_from_assistant_message(msg)
            if msg_model:
                self.model = msg_model
            if msg_txt:
                self.last_text = msg_txt
            if isinstance(msg, dict) and msg_model != "<synthetic>" and not self._has_result_usage:
                vals = self._extract_usage_vals(msg.get("usage"))
                if vals and sum(vals.values()) > 0:
                    msg_id = str(msg.get("id") or "").strip()
                    req_id = str(ev.get("requestId") or ev.get("request_id") or "").strip()
                    entry_uuid = str(ev.get("uuid") or "").strip()
                    if msg_id or req_id:
                        key: tuple[str, ...] | None = ("call", msg_id, req_id)
                    elif entry_uuid:
                        key = ("uuid", entry_uuid)
                    else:
                        key = None
                    if key is not None:
                        prev = self._message_usage_by_id.get(key)
                        if not prev or sum(vals.values()) >= sum(prev.values()):
                            self._message_usage_by_id[key] = vals
                    else:
                        for k, v in vals.items():
                            self._anon_usage[k] = self._anon_usage.get(k, 0) + v
                    self._recompute_stream_usage()
            if msg_act:
                self.last_activity = msg_act
                if msg_act != self.last_reported_activity:
                    self.last_reported_activity = msg_act
                    return msg_act
        elif etype == "result":
            vals = self._extract_usage_vals(ev.get("usage"))
            if vals and sum(vals.values()) > 0:
                self.usage = vals
                self._has_result_usage = True
        return None


def clean_output(raw_text: str):
    """Strip ANSI escapes and locate/parse the final result JSON payload (supports stream-json & json)."""
    cleaned = ANSI_ESCAPE.sub("", raw_text or "")
    best, best_priority = None, 0
    for line in cleaned.splitlines():
        obj = parse_stream_event(line)
        if obj is None or not line.strip().endswith("}"):
            continue
        priority = 2 if obj.get("type") == "result" else (1 if ("result" in obj or "session_id" in obj) else 0)
        if priority >= best_priority:
            best, best_priority = obj, priority
    if best is not None:
        return best

    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start != -1 and end > start:
        try:
            obj = json.loads(cleaned[start : end + 1])
            return obj if isinstance(obj, dict) else None
        except json.JSONDecodeError:
            pass
    return None


def _encode_claude_project_dir(cwd: str) -> str:
    return re.sub(r"[^a-zA-Z0-9-]", "-", os.path.abspath(cwd))


def resolve_claude_config_dir(claude_config_dir: str | os.PathLike | None = None) -> Path:
    """Resolve Claude Code configuration directory (explicit arg, $CLAUDE_CONFIG_DIR, or ~/.claude)."""
    raw = str(claude_config_dir).strip() if claude_config_dir is not None else ""
    if not raw:
        raw = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    if raw:
        return Path(os.path.expanduser(raw))
    return Path.home() / ".claude"


def is_vibe_usage_discoverable_claude_root(claude_dir: str | os.PathLike | None) -> tuple[bool, str]:
    """Match Vibe Usage `claude-roots.js` auto-discovery rules for Claude config roots."""
    if not claude_dir or not str(claude_dir).strip():
        return False, "custom_root_not_auto_discovered"
    raw_path = Path(os.path.abspath(os.path.expanduser(str(claude_dir))))
    home_abs = Path(os.path.abspath(str(Path.home())))
    home_res = Path.home().resolve()
    if raw_path.resolve() == (home_res / ".claude").resolve():
        return True, "default_root"
    if (
        (raw_path.parent in (home_abs, home_res) or raw_path.parent.resolve() == home_res)
        and raw_path.name.startswith(".claude-")
        and len(raw_path.name) > len(".claude-")
    ):
        return True, "profile_root"
    return False, "custom_root_not_auto_discovered"


def find_claude_transcript_path(
    session_id: str | None,
    cwd: str | None,
    worktree_path: str | None = None,
    claude_config_dir: str | os.PathLike | None = None,
) -> Path | None:
    """Locate Claude Code's session JSONL transcript checking worktree_path then cwd."""
    if not session_id or session_id == "N/A":
        return None
    projects_root = resolve_claude_config_dir(claude_config_dir) / "projects"
    if not projects_root.is_dir():
        return None
    bases: list[str] = []
    for base in (worktree_path, cwd):
        if not base:
            continue
        for variant in (os.path.abspath(base), os.path.realpath(base)):
            if variant not in bases:
                bases.append(variant)
    for base in bases:
        cand = projects_root / _encode_claude_project_dir(base) / f"{session_id}.jsonl"
        if cand.is_file():
            return cand
    return None


def _parse_transcript_usage_records(transcript_path: str | os.PathLike) -> tuple[dict, int, list[str], dict[str, int]]:
    """Parse transcript JSONL, deduping assistant usage by (message.id, requestId) or entry uuid keeping max token score."""
    model = None
    num_turns = 0
    last_activity = None
    dedup_by_key: dict[tuple[str, ...], tuple[int, dict[str, int], str | None]] = {}
    anon_records: list[tuple[dict[str, int], str | None]] = []

    with open(transcript_path, "r", encoding="utf-8", errors="replace") as stream:
        for raw_line in stream:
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
                msg = entry.get("message")
                msg_model, msg_act, _ = _extract_activity_from_assistant_message(msg)
                if msg_model and msg_model != "<synthetic>":
                    model = msg_model
                elif msg_model and model is None:
                    model = msg_model
                last_activity = msg_act or last_activity
                if not isinstance(msg, dict) or msg_model == "<synthetic>":
                    continue
                u = msg.get("usage")
                if not isinstance(u, dict):
                    continue
                vals = {
                    "inputTokens": _nonneg_int(u.get("input_tokens")),
                    "outputTokens": _nonneg_int(u.get("output_tokens")),
                    "cacheReadTokens": _nonneg_int(u.get("cache_read_input_tokens")),
                    "cacheCreationTokens": _extract_cache_creation_tokens(u),
                }
                score = sum(vals.values())
                if score <= 0:
                    continue
                msg_id = str(msg.get("id") or "").strip()
                req_id = str(entry.get("requestId") or entry.get("request_id") or "").strip()
                entry_uuid = str(entry.get("uuid") or "").strip()
                if msg_id or req_id:
                    key: tuple[str, ...] = ("call", msg_id, req_id)
                elif entry_uuid:
                    key = ("uuid", entry_uuid)
                else:
                    anon_records.append((vals, msg_model))
                    continue
                prev = dedup_by_key.get(key)
                if prev is None or score >= prev[0]:
                    dedup_by_key[key] = (score, vals, msg_model)

    usage_totals = {
        "inputTokens": 0,
        "outputTokens": 0,
        "cacheReadTokens": 0,
        "cacheCreationTokens": 0,
    }
    models: list[str] = []
    seen_models: set[str] = set()

    for _, vals, rec_model in dedup_by_key.values():
        for k, v in vals.items():
            usage_totals[k] += v
        if rec_model and rec_model not in seen_models:
            seen_models.add(rec_model)
            models.append(rec_model)
    for vals, rec_model in anon_records:
        for k, v in vals.items():
            usage_totals[k] += v
        if rec_model and rec_model not in seen_models:
            seen_models.add(rec_model)
            models.append(rec_model)

    usage_records = len(dedup_by_key) + len(anon_records)
    return {
        "model": model,
        "num_turns": num_turns,
        "last_activity": last_activity,
    }, usage_records, models, usage_totals


def inspect_claude_transcript_usage(
    session_id: str | None,
    cwd: str | None,
    worktree_path: str | None = None,
    claude_config_dir: str | os.PathLike | None = None,
    ephemeral: bool = False,
) -> dict:
    """Inspect transcript JSONL usage & Vibe Usage discoverability without modifying any state."""
    config_dir = resolve_claude_config_dir(claude_config_dir)
    discoverable, disc_reason = is_vibe_usage_discoverable_claude_root(config_dir)
    empty_usage = {
        "inputTokens": 0,
        "outputTokens": 0,
        "cacheReadTokens": 0,
        "cacheCreationTokens": 0,
    }
    if ephemeral:
        return {
            "claudeConfigDir": str(config_dir),
            "vibeUsageDiscoverable": discoverable,
            "discoverabilityReason": disc_reason,
            "ephemeral": True,
            "transcriptPath": None,
            "exists": False,
            "usageRecords": 0,
            "models": [],
            "usage": empty_usage,
            "trackable": False,
            "reason": "ephemeral_no_session_persistence",
        }

    transcript_path = find_claude_transcript_path(
        session_id, cwd, worktree_path=worktree_path, claude_config_dir=config_dir
    )
    exists = bool(transcript_path and transcript_path.is_file())
    if not exists:
        return {
            "claudeConfigDir": str(config_dir),
            "vibeUsageDiscoverable": discoverable,
            "discoverabilityReason": disc_reason,
            "ephemeral": False,
            "transcriptPath": str(transcript_path) if transcript_path else None,
            "exists": False,
            "usageRecords": 0,
            "models": [],
            "usage": empty_usage,
            "trackable": False,
            "reason": "transcript_not_found",
        }

    try:
        _, usage_records, models, usage_totals = _parse_transcript_usage_records(transcript_path)
    except (OSError, ValueError):
        return {
            "claudeConfigDir": str(config_dir),
            "vibeUsageDiscoverable": discoverable,
            "discoverabilityReason": disc_reason,
            "ephemeral": False,
            "transcriptPath": str(transcript_path),
            "exists": True,
            "usageRecords": 0,
            "models": [],
            "usage": empty_usage,
            "trackable": False,
            "reason": "transcript_unreadable",
        }

    if usage_records == 0:
        trackable, reason = False, "no_trackable_usage_records"
    elif not discoverable:
        trackable, reason = False, disc_reason
    else:
        trackable, reason = True, "ok"

    return {
        "claudeConfigDir": str(config_dir),
        "vibeUsageDiscoverable": discoverable,
        "discoverabilityReason": disc_reason,
        "ephemeral": False,
        "transcriptPath": str(transcript_path),
        "exists": True,
        "usageRecords": usage_records,
        "models": models,
        "usage": usage_totals,
        "trackable": trackable,
        "reason": reason,
    }


def _parse_iso_timestamp(value) -> float | None:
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
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    else:
        dt = dt.astimezone(datetime.timezone.utc)
    return dt.timestamp()


def inspect_vibe_usage_status(vibe_usage_dir: str | os.PathLike | None = None) -> dict:
    """Strictly READ-ONLY inspection of Vibe Usage local state/sync-history."""
    raw = str(vibe_usage_dir).strip() if vibe_usage_dir is not None else ""
    if not raw:
        raw = os.environ.get("VIBE_USAGE_DIR", "").strip() or os.environ.get("VIBE_USAGE_STATE_DIR", "").strip()
    root = Path(os.path.expanduser(raw)) if raw else (Path.home() / ".vibe-usage")

    default_resp = {
        "detected": False,
        "stateExists": False,
        "syncHistoryExists": False,
        "lastSyncAt": None,
        "lastSyncResult": None,
        "claudeCodeBuckets": 0,
        "claudeCodeSessions": 0,
    }
    if not root.is_dir():
        return default_resp

    state_path = root / "state.json"
    sync_path = root / "sync-history.json"
    state_exists = state_path.is_file()
    sync_exists = sync_path.is_file()
    if not state_exists and not sync_exists:
        return default_resp

    state_valid = False
    claude_buckets = 0
    claude_sessions = 0
    if state_exists:
        try:
            state_data = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(state_data, dict):
                state_valid = True
                buckets = state_data.get("buckets")
                if isinstance(buckets, dict):
                    claude_buckets = sum(
                        1 for k, v in buckets.items()
                        if str(k).startswith(("claude-code|", "claude_code|"))
                        or (isinstance(v, dict) and v.get("source") in ("claude-code", "claude_code"))
                    )
                sessions_map = state_data.get("sessions")
                if isinstance(sessions_map, dict):
                    claude_sessions = sum(
                        1 for k, v in sessions_map.items()
                        if str(k).startswith(("claude-code|", "claude_code|"))
                        or (isinstance(v, dict) and v.get("source") in ("claude-code", "claude_code"))
                    )
        except (OSError, ValueError, TypeError):
            state_valid = False

    sync_valid = False
    last_sync_at = None
    last_sync_result = None
    if sync_exists:
        try:
            sync_data = json.loads(sync_path.read_text(encoding="utf-8"))
            entries = None
            if isinstance(sync_data, dict) and isinstance(sync_data.get("entries"), list):
                entries = sync_data["entries"]
                sync_valid = True
            elif isinstance(sync_data, list):
                entries = sync_data
                sync_valid = True
            if entries:
                dict_entries = [e for e in entries if isinstance(e, dict)]
                if dict_entries:
                    def _sync_sort_key(item: tuple[int, dict]) -> tuple[int, float, int]:
                        idx, entry = item
                        ts_val = entry.get("endedAt") or entry.get("startedAt") or ""
                        parsed = _parse_iso_timestamp(ts_val)
                        return (1, parsed, idx) if parsed is not None else (0, 0.0, idx)

                    _, latest = max(enumerate(dict_entries), key=_sync_sort_key)
                    last_sync_at = latest.get("endedAt") or latest.get("startedAt")
                    last_sync_result = latest.get("result")
        except (OSError, ValueError, TypeError):
            sync_valid = False

    detected = bool((state_exists and state_valid) or (sync_exists and sync_valid))
    return {
        "detected": detected,
        "stateExists": state_exists,
        "syncHistoryExists": sync_exists,
        "lastSyncAt": last_sync_at,
        "lastSyncResult": last_sync_result,
        "claudeCodeBuckets": claude_buckets,
        "claudeCodeSessions": claude_sessions,
    }


def recover_session_telemetry(cwd: str, session_uuid: str, claude_projects_dir: str | None = None) -> dict:
    """Inspect Claude Code's native session JSONL on timeout/crash to recover model, turns, and last activity."""
    if not session_uuid:
        return {}
    projects_root = claude_projects_dir or str(resolve_claude_config_dir() / "projects")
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

    try:
        meta, _, _, usage_camel = _parse_transcript_usage_records(transcript_path)
    except (OSError, ValueError):
        return {"exists": True, "transcript_path": transcript_path}

    return {
        "exists": True,
        "transcript_path": transcript_path,
        "model": meta["model"],
        "num_turns": meta["num_turns"],
        "last_activity": meta["last_activity"],
        "usage": {
            "input_tokens": usage_camel["inputTokens"],
            "output_tokens": usage_camel["outputTokens"],
            "cache_read_input_tokens": usage_camel["cacheReadTokens"],
            "cache_creation_input_tokens": usage_camel["cacheCreationTokens"],
        },
    }


def recover_transcript_with_worktree(
    target_cwd: str, session_uuid: str, worktree_path: str | None = None, *, recover_fn=None
) -> dict:
    """Recover session transcript preferring `worktree_path` when present, falling back to `target_cwd`."""
    if not session_uuid:
        return {}
    probe = recover_session_telemetry if recover_fn is None else recover_fn
    if worktree_path:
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
    error_info = outcome.get("error_info")
    if not success and error_info is None:
        error_info = classify_error(error_blob)
    usage = outcome.get("usage") or (outcome.get("metrics") or {}).get("usage")
    usage_tracking = outcome.get("usage_tracking")

    resolved_model = requested_model if (actual_model == "<synthetic>" and requested_model) else actual_model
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
                "requestedModel": requested_model,
                "model": resolved_model,
                "actualModel": actual_model,
                "strictMcp": outcome["eff_strict_mcp"],
                "chrome": outcome["chrome"],
            },
            "metrics": {
                "elapsedSec": round(elapsed_sec, 2),
                "durationMs": duration_ms,
                "turns": num_turns,
                "costUsd": None if free_or_local else cost,
                "isFreeOrLocal": free_or_local,
                "usage": usage,
            },
            "usageTracking": usage_tracking,
            "git": {
                "summary": git_summary,
                "files": [{"status": sc, "path": p} for sc, p in git_files],
            },
            "report": format_delivery_report(result_text, max_chars=max_output_chars) if success else "",
            "lastActivity": last_activity,
            "error": None if success else truncate_error(error_blob),
            "errorCategory": None if success else (error_info.get("category") if error_info else None),
            "retryable": None if success else (error_info.get("retryable") if error_info else None),
            "errorHint": None if success else (error_info.get("hint") if error_info else None),
        }
        return json.dumps(envelope, indent=2, ensure_ascii=False)

    status_label = "SUCCESS" if success else "FAILED"
    session_label = f"#{numeric_id} (\"{display_title}\")" if numeric_id else (f"\"{display_title}\"" if display_title else "")
    session_str = f" Session {session_label} |" if session_label else ""
    metrics_str = format_metrics(payload, elapsed_sec, actual_model=resolved_model, provider=eff_provider, recovered_turns=effective_turns)
    metrics_suffix = f" | {metrics_str}" if metrics_str else ""
    if actual_model == "<synthetic>" and requested_model:
        display_model = f"{requested_model} (upstream error)"
    else:
        display_model = actual_model
    lines = [f"### [Claude Subagent: {status_label}]{session_str} Model: `{display_model}`{metrics_suffix}"]

    if isinstance(usage, dict):
        tok_in = int(usage.get("inputTokens") or usage.get("input_tokens") or 0)
        tok_out = int(usage.get("outputTokens") or usage.get("output_tokens") or 0)
        tok_cr = int(usage.get("cacheReadTokens") or usage.get("cache_read_input_tokens") or 0)
        tok_cc = int(usage.get("cacheCreationTokens") or usage.get("cache_creation_input_tokens") or 0)
        if tok_in or tok_out or tok_cr or tok_cc:
            lines.append(f"**Tokens:** in={tok_in}, out={tok_out}, cache_read={tok_cr}, cache_create={tok_cc}")

    if isinstance(usage_tracking, dict):
        trackable = bool(usage_tracking.get("trackable"))
        reason = usage_tracking.get("reason") or ("ok" if trackable else "unknown")
        lines.append(f"**Usage Tracking:** {'trackable' if trackable else 'untracked'} ({reason})")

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
        if error_info:
            lines.append(
                f"**Error Category:** `{error_info['category']}` "
                f"(retryable: {'yes' if error_info.get('retryable') else 'no'}) — {error_info.get('hint', '')}"
            )
        lines.append("**Error (Actionable Details):**")
        lines.append(truncate_error(error_blob))
    else:
        lines.append("**Subagent Delivery & Review Report:**")
        lines.append(format_delivery_report(result_text, max_chars=max_output_chars))

    return "\n".join(lines)


def classify_error(error_text: str, exit_code: int | None = None, timed_out: bool = False, interrupted: bool = False) -> dict:
    raw = error_text or ""
    msg = raw.lower()
    explicit_timeout = bool(
        timed_out
        or "timed out" in msg
        or re.search(r"\b(?:request|gateway|read|connect|execution)\s+timeout\b", msg)
    )
    if explicit_timeout:
        if "first-content" in msg or "response timed out" in msg or "processsession stalled" in msg:
            return {"category": "transient_upstream", "retryable": True, "hint": "Transient upstream stall/timeout; retry."}
        return {"category": "timeout", "retryable": True, "hint": "Execution timed out; increase --timeout or retry."}
    if interrupted or (exit_code is not None and exit_code < 0):
        return {"category": "interrupted", "retryable": True, "hint": "Run was interrupted; resume or retry."}
    if "is not a valid model id" in msg or "model not found" in msg:
        return {"category": "invalid_model", "retryable": False, "hint": "Check -m/--model ID and provider configuration."}
    if (
        re.search(r"\b429\b", msg)
        or "rate limit" in msg
        or "resource_exhausted" in msg
        or "exhausted your capacity" in msg
        or "quota will reset" in msg
    ):
        reset_match = re.search(
            r"(?:quota\s+will\s+)?reset\s+(after|in|at)\s+([^\n.;]+)",
            raw,
            re.IGNORECASE,
        )
        if reset_match:
            prep = reset_match.group(1).lower()
            window = reset_match.group(2).strip().rstrip(".,;:")
            return {
                "category": "rate_limited",
                "retryable": True,
                "hint": f"Rate/capacity limit exhausted (resets {prep} {window}); retry after reset or switch model/provider.",
            }
        return {"category": "rate_limited", "retryable": True, "hint": "Rate limited; back off and retry."}
    if (
        re.search(r"\b(?:401|403)\b", msg)
        or "key limit exceeded" in msg
        or re.search(r"\bunauthorized\b", msg)
        or "insufficient quota" in msg
        or "insufficient credit" in msg
    ):
        return {"category": "auth_or_quota", "retryable": False, "hint": "Verify credentials, API key limits, or account quota."}
    if (
        re.search(r"\b(?:502|503|504)\b", msg)
        or "processsession stalled" in msg
        or "no verified outcome" in msg
        or "connection reset" in msg
        or re.search(r"\beof\b", msg)
    ):
        return {"category": "transient_upstream", "retryable": True, "hint": "Transient upstream error; retry."}
    if "admission" in msg and "reject" in msg:
        return {"category": "admission_rejected", "retryable": True, "hint": "Session admission rejected; retry after active round completes."}
    if re.search(r"\btimeout\b", msg):
        return {"category": "timeout", "retryable": True, "hint": "Execution timed out; increase --timeout or retry."}
    return {"category": "unknown", "retryable": False, "hint": "Inspect stderr/transcript for details."}
