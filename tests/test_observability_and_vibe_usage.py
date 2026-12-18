"""Offline tests for telemetry, Vibe Usage discoverability, session stats/reconcile, and UX."""
from __future__ import annotations

import datetime
import io
import json
import os
import shutil
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from support import (
    PARENT_ENV_KEYS,
    create_exec_capable_tempdir,
    make_fake_exec,
    run_cli_subprocess,
    temp_environ,
)

from claude_subagent import cli, runner, sessions, subcommands, telemetry


class ObservabilityAndVibeUsageTests(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = create_exec_capable_tempdir()
        self.fake_home = os.path.join(self.tmp_dir, "home")
        os.makedirs(self.fake_home, exist_ok=True)
        self.ws_dir = os.path.join(self.tmp_dir, "workspace")
        os.makedirs(self.ws_dir, exist_ok=True)
        self.state_dir = os.path.join(self.tmp_dir, "state")
        self.config_path = os.path.join(self.tmp_dir, "config", "config.json")
        self.vibe_dir = os.path.join(self.fake_home, ".vibe-usage")

        self._orig_env = {k: os.environ.get(k) for k in (
            "HOME",
            "CLAUDE_CONFIG_DIR",
            "VIBE_USAGE_DIR",
            "VIBE_USAGE_STATE_DIR",
            "CLAUDE_SUBAGENT_STATE_DIR",
            "CLAUDE_SUBAGENT_CONFIG",
            *PARENT_ENV_KEYS,
        )}
        for k in PARENT_ENV_KEYS:
            os.environ.pop(k, None)
        os.environ["HOME"] = self.fake_home
        os.environ.pop("CLAUDE_CONFIG_DIR", None)
        os.environ.pop("VIBE_USAGE_DIR", None)
        os.environ.pop("VIBE_USAGE_STATE_DIR", None)
        os.environ["CLAUDE_SUBAGENT_STATE_DIR"] = self.state_dir
        os.environ["CLAUDE_SUBAGENT_CONFIG"] = self.config_path

    def tearDown(self):
        for k, prev in self._orig_env.items():
            if prev is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = prev
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _clean_cli_env(self, **extra) -> dict:
        env = {k: v for k, v in os.environ.items() if k not in PARENT_ENV_KEYS}
        env["HOME"] = self.fake_home
        env["CLAUDE_SUBAGENT_NO_CROUTER"] = "1"
        env["CLAUDE_SUBAGENT_CONFIG"] = self.config_path
        env["CLAUDE_SUBAGENT_STATE_DIR"] = self.state_dir
        env.pop("CLAUDE_CONFIG_DIR", None)
        env.pop("VIBE_USAGE_DIR", None)
        env.pop("VIBE_USAGE_STATE_DIR", None)
        env.update(extra)
        return env

    def _write_transcript(
        self,
        claude_root: Path,
        cwd: str,
        session_id: str,
        entries: list[dict | str],
    ) -> Path:
        proj_dir = claude_root / "projects" / telemetry._encode_claude_project_dir(os.path.realpath(cwd))
        proj_dir.mkdir(parents=True, exist_ok=True)
        path = proj_dir / f"{session_id}.jsonl"
        with open(path, "w", encoding="utf-8") as stream:
            for item in entries:
                if isinstance(item, str):
                    stream.write(item + "\n")
                else:
                    stream.write(json.dumps(item) + "\n")
        return path

    def test_truncate_error_head_and_tail_and_filtering(self):
        raw = "\n".join(
            ["[claude-code: init noise]", "auth: ok", "\x1b[31mHeader 1\x1b[0m"]
            + [f"Line {i}" for i in range(2, 20)]
            + ["Tail detail A", "Tail detail B"]
        )
        truncated = telemetry.truncate_error(raw, max_lines=8, head_lines=3)
        self.assertIn("Header 1", truncated)
        self.assertIn("Line 3", truncated)
        self.assertIn("lines omitted", truncated)
        self.assertIn("Tail detail A", truncated)
        self.assertIn("Tail detail B", truncated)
        self.assertNotIn("claude-code:", truncated)
        self.assertNotIn("auth:", truncated)
        self.assertEqual(telemetry.truncate_error("  \n[claude-code: only]\n"), "(no error output recorded)")

    def test_classify_error_categories_and_reset_hint(self):
        res_quota = telemetry.classify_error(
            "429 RESOURCE_EXHAUSTED: You have exhausted your capacity on this model. Your quota will reset after 3h12m45s."
        )
        self.assertEqual(res_quota["category"], "rate_limited")
        self.assertTrue(res_quota["retryable"])
        self.assertIn("3h12m45s", res_quota["hint"])

        res_cap = telemetry.classify_error("exhausted your capacity; quota will reset in 45s")
        self.assertEqual(res_cap["category"], "rate_limited")
        self.assertTrue(res_cap["retryable"])
        self.assertIn("45s", res_cap["hint"])

        res_502 = telemetry.classify_error("HTTP 502 Bad Gateway: ProcessSession stalled")
        self.assertEqual(res_502["category"], "transient_upstream")
        self.assertTrue(res_502["retryable"])

        res_403 = telemetry.classify_error("HTTP 403 Key limit exceeded")
        self.assertEqual(res_403["category"], "auth_or_quota")
        self.assertFalse(res_403["retryable"])

        res_400 = telemetry.classify_error("400 bad_request: foo is not a valid model ID")
        self.assertEqual(res_400["category"], "invalid_model")
        self.assertFalse(res_400["retryable"])

        res_to = telemetry.classify_error("Timed out after 10s", exit_code=-1, timed_out=True)
        self.assertEqual(res_to["category"], "timeout")
        self.assertTrue(res_to["retryable"])

        res_fc = telemetry.classify_error("first-content response timed out", timed_out=True)
        self.assertEqual(res_fc["category"], "transient_upstream")
        self.assertTrue(res_fc["retryable"])

        res_int = telemetry.classify_error("SIGINT", exit_code=-1, interrupted=True)
        self.assertEqual(res_int["category"], "interrupted")
        self.assertTrue(res_int["retryable"])

        # Negative / boundary / ordering cases (Finding #2)
        self.assertEqual(telemetry.classify_error("TypeError: typeof x === 'undefined'")["category"], "unknown")
        self.assertEqual(telemetry.classify_error("ReferenceError: sizeof(buf) mismatch")["category"], "unknown")
        self.assertEqual(telemetry.classify_error("SyntaxError at line 1403 in parser.py")["category"], "unknown")
        self.assertEqual(telemetry.classify_error("Connection failed on port 5502")["category"], "unknown")
        self.assertEqual(telemetry.classify_error("Command failed (--timeout 30): HTTP 403 Forbidden")["category"], "auth_or_quota")
        self.assertEqual(telemetry.classify_error("req_42901 returned HTTP 403 Forbidden")["category"], "auth_or_quota")
        self.assertEqual(telemetry.classify_error("gateway timeout from upstream")["category"], "timeout")
        self.assertEqual(telemetry.classify_error("lock acquisition timeout")["category"], "timeout")
        self.assertEqual(telemetry.classify_error("killed by signal", exit_code=-15)["category"], "interrupted")

    def test_stream_state_tracker_dedups_chunks_and_ignores_synthetic(self):
        tracker = telemetry.StreamStateTracker("sid-1")
        lines = [
            json.dumps({
                "type": "assistant",
                "uuid": "u1",
                "message": {
                    "id": "msg_1",
                    "model": "claude-sonnet-4-6",
                    "usage": {"input_tokens": 100, "output_tokens": 5, "cache_read_input_tokens": 20},
                    "content": [{"type": "text", "text": "Working"}],
                },
            }),
            json.dumps({
                "type": "assistant",
                "uuid": "u2",
                "message": {
                    "id": "msg_1",
                    "model": "claude-sonnet-4-6",
                    "usage": {"input_tokens": 100, "output_tokens": 50, "cache_read_input_tokens": 20},
                    "content": [{"type": "text", "text": "Working more"}],
                },
            }),
            json.dumps({
                "type": "assistant",
                "uuid": "u3",
                "message": {
                    "id": "msg_syn",
                    "model": "<synthetic>",
                    "usage": {"input_tokens": 999, "output_tokens": 999},
                    "content": [{"type": "text", "text": "err"}],
                },
            }),
        ]
        for line in lines:
            tracker.consume_line(line)
        self.assertEqual(tracker.usage["input_tokens"], 100)
        self.assertEqual(tracker.usage["output_tokens"], 50)
        self.assertEqual(tracker.usage["cache_read_input_tokens"], 20)

        tracker.consume_line(json.dumps({
            "type": "result",
            "usage": {"input_tokens": 120, "output_tokens": 60, "cache_read_input_tokens": 20, "cache_creation_input_tokens": 10},
        }))
        self.assertEqual(tracker.usage["input_tokens"], 120)
        self.assertEqual(tracker.usage["output_tokens"], 60)
        self.assertEqual(tracker.usage["cache_creation_input_tokens"], 10)

    def test_claude_config_dir_and_vibe_usage_discoverability(self):
        default_dir = telemetry.resolve_claude_config_dir()
        self.assertEqual(default_dir.resolve(), (Path(self.fake_home) / ".claude").resolve())
        self.assertEqual(telemetry.is_vibe_usage_discoverable_claude_root(default_dir), (True, "default_root"))

        work_dir = Path(self.fake_home) / ".claude-work"
        with temp_environ(CLAUDE_CONFIG_DIR=str(work_dir)):
            self.assertEqual(telemetry.resolve_claude_config_dir(), work_dir)
        self.assertEqual(telemetry.is_vibe_usage_discoverable_claude_root(work_dir), (True, "profile_root"))

        custom_dir = Path(self.tmp_dir) / "custom-claude-root"
        self.assertEqual(
            telemetry.is_vibe_usage_discoverable_claude_root(custom_dir),
            (False, "custom_root_not_auto_discovered"),
        )

        # Symlinked ~/.claude-work profile root must still be discovered (Finding #1)
        ext_profile = Path(self.tmp_dir) / "external-profile-dir"
        ext_profile.mkdir(parents=True, exist_ok=True)
        sym_profile = Path(self.fake_home) / ".claude-team"
        sym_profile.symlink_to(ext_profile)
        self.assertEqual(telemetry.is_vibe_usage_discoverable_claude_root(sym_profile), (True, "profile_root"))

        # Empty profile suffix (`~/.claude-`) is not auto-discovered
        self.assertEqual(
            telemetry.is_vibe_usage_discoverable_claude_root(Path(self.fake_home) / ".claude-"),
            (False, "custom_root_not_auto_discovered"),
        )

    def test_inspect_claude_transcript_usage_variants(self):
        sid = "11111111-2222-3333-4444-555555555555"
        default_root = Path(self.fake_home) / ".claude"
        self._write_transcript(
            default_root,
            self.ws_dir,
            sid,
            [
                "{bad json",
                {"type": "assistant", "requestId": "req_1", "message": {"id": "m1", "model": "claude-sonnet-4-6", "usage": {"input_tokens": 10, "output_tokens": 5}}},
                {"type": "assistant", "requestId": "req_1", "message": {"id": "m1", "model": "claude-sonnet-4-6", "usage": {"input_tokens": 10, "output_tokens": 25, "cache_read_input_tokens": 40}}},
                {"type": "assistant", "message": {"id": "m2", "model": "claude-opus-4-6", "usage": {"input_tokens": 5, "output_tokens": 10}}},
                {"type": "assistant", "message": {"id": "m2", "model": "claude-opus-4-6", "usage": {"input_tokens": 5, "output_tokens": 30, "cache_creation_input_tokens": 15}}},
                {"type": "assistant", "requestId": "req_syn", "message": {"id": "m3", "model": "<synthetic>", "usage": {"input_tokens": 500, "output_tokens": 500}}},
                {"type": "assistant", "requestId": "req_zero", "message": {"id": "m4", "model": "claude-sonnet-4-6", "usage": {"input_tokens": 0, "output_tokens": 0}}},
            ],
        )

        res = telemetry.inspect_claude_transcript_usage(sid, self.ws_dir)
        self.assertTrue(res["exists"])
        self.assertTrue(res["vibeUsageDiscoverable"])
        self.assertEqual(res["discoverabilityReason"], "default_root")
        self.assertTrue(res["trackable"])
        self.assertEqual(res["reason"], "ok")
        self.assertEqual(res["usageRecords"], 2)
        self.assertEqual(res["models"], ["claude-sonnet-4-6", "claude-opus-4-6"])
        self.assertEqual(
            res["usage"],
            {"inputTokens": 15, "outputTokens": 55, "cacheReadTokens": 40, "cacheCreationTokens": 15},
        )

        # requestId-only, uuid-only, and cache_creation TTL breakdown (Finding #3)
        sid_vibe = "11111111-2222-3333-4444-666666666666"
        self._write_transcript(
            default_root,
            self.ws_dir,
            sid_vibe,
            [
                # requestId-only (no message.id) dedup
                {"type": "assistant", "requestId": "req_only_1", "message": {"model": "claude-sonnet-4-6", "usage": {"input_tokens": 10, "output_tokens": 2}}},
                {"type": "assistant", "requestId": "req_only_1", "message": {"model": "claude-sonnet-4-6", "usage": {"input_tokens": 10, "output_tokens": 8}}},
                # uuid-only (no message.id and no requestId) dedup
                {"type": "assistant", "uuid": "entry_uuid_1", "message": {"model": "claude-sonnet-4-6", "usage": {"input_tokens": 5, "output_tokens": 1}}},
                {"type": "assistant", "uuid": "entry_uuid_1", "message": {"model": "claude-sonnet-4-6", "usage": {"input_tokens": 5, "output_tokens": 4}}},
                # cache_creation TTL split (direct=0 vs ephemeral_5m + ephemeral_1h = 100)
                {"type": "assistant", "uuid": "entry_uuid_ttl", "message": {"model": "claude-sonnet-4-6", "usage": {"input_tokens": 1, "output_tokens": 1, "cache_creation_input_tokens": 0, "cache_creation": {"ephemeral_5m_input_tokens": 30, "ephemeral_1h_input_tokens": 70}}}},
                # cache_creation direct larger than sum (max(150, 100) = 150)
                {"type": "assistant", "uuid": "entry_uuid_ttl2", "message": {"model": "claude-sonnet-4-6", "usage": {"input_tokens": 0, "output_tokens": 0, "cache_creation_input_tokens": 150, "cache_creation": {"ephemeral_5m_input_tokens": 30, "ephemeral_1h_input_tokens": 70}}}},
            ],
        )
        vibe_res = telemetry.inspect_claude_transcript_usage(sid_vibe, self.ws_dir)
        self.assertEqual(vibe_res["usageRecords"], 4)
        self.assertEqual(
            vibe_res["usage"],
            {"inputTokens": 16, "outputTokens": 13, "cacheReadTokens": 0, "cacheCreationTokens": 250},
        )

        # StreamStateTracker parity for requestId-only, uuid-only, and cache_creation TTL split
        st = telemetry.StreamStateTracker("sid-ttl")
        st.consume_line(json.dumps({"type": "assistant", "requestId": "rq_a", "message": {"model": "claude-sonnet-4-6", "usage": {"input_tokens": 3, "output_tokens": 1}}}))
        st.consume_line(json.dumps({"type": "assistant", "requestId": "rq_a", "message": {"model": "claude-sonnet-4-6", "usage": {"input_tokens": 3, "output_tokens": 7}}}))
        st.consume_line(json.dumps({"type": "assistant", "uuid": "u_ttl", "message": {"model": "claude-sonnet-4-6", "usage": {"cache_creation_input_tokens": 0, "cache_creation": {"ephemeral_5m_input_tokens": 20, "ephemeral_1h_input_tokens": 40}}}}))
        self.assertEqual(st.usage["input_tokens"], 3)
        self.assertEqual(st.usage["output_tokens"], 7)
        self.assertEqual(st.usage["cache_creation_input_tokens"], 60)

        eph = telemetry.inspect_claude_transcript_usage(sid, self.ws_dir, ephemeral=True)
        self.assertFalse(eph["trackable"])
        self.assertTrue(eph["ephemeral"])
        self.assertFalse(eph["exists"])
        self.assertEqual(eph["reason"], "ephemeral_no_session_persistence")

        missing = telemetry.inspect_claude_transcript_usage("00000000-0000-0000-0000-000000000000", self.ws_dir)
        self.assertFalse(missing["exists"])
        self.assertFalse(missing["trackable"])
        self.assertEqual(missing["reason"], "transcript_not_found")

        custom_root = Path(self.tmp_dir) / "custom-claude"
        self._write_transcript(
            custom_root,
            self.ws_dir,
            sid,
            [{"type": "assistant", "message": {"id": "m1", "model": "claude-sonnet-4-6", "usage": {"input_tokens": 20, "output_tokens": 10}}}],
        )
        custom_res = telemetry.inspect_claude_transcript_usage(sid, self.ws_dir, claude_config_dir=custom_root)
        self.assertTrue(custom_res["exists"])
        self.assertFalse(custom_res["vibeUsageDiscoverable"])
        self.assertFalse(custom_res["trackable"])
        self.assertEqual(custom_res["reason"], "custom_root_not_auto_discovered")

    def test_inspect_vibe_usage_status_present_missing_malformed(self):
        missing = telemetry.inspect_vibe_usage_status(self.vibe_dir)
        self.assertFalse(missing["detected"])
        self.assertFalse(missing["stateExists"])
        self.assertFalse(missing["syncHistoryExists"])

        os.makedirs(self.vibe_dir, exist_ok=True)
        (Path(self.vibe_dir) / "state.json").write_text("{not valid json", encoding="utf-8")
        malformed = telemetry.inspect_vibe_usage_status(self.vibe_dir)
        self.assertFalse(malformed["detected"])
        self.assertTrue(malformed["stateExists"])

        (Path(self.vibe_dir) / "state.json").write_text(json.dumps({
            "buckets": {
                "claude-code|sonnet|proj|host|2026-12-18": {"total": 100},
                "codex|gpt-5|proj|host|2026-12-18": {"total": 50},
            },
            "sessions": {
                "claude-code|s1": {},
                "claude-code|s2": {},
                "antigravity|s3": {},
            },
        }), encoding="utf-8")
        (Path(self.vibe_dir) / "sync-history.json").write_text(json.dumps({
            "schemaVersion": 1,
            "entries": [
                {"endedAt": "2026-12-18T10:00:00Z", "result": "failed"},
                {"endedAt": "2026-12-18T12:00:00Z", "result": "success"},
            ],
        }), encoding="utf-8")

        present = telemetry.inspect_vibe_usage_status(self.vibe_dir)
        self.assertTrue(present["detected"])
        self.assertTrue(present["stateExists"])
        self.assertTrue(present["syncHistoryExists"])
        self.assertEqual(present["claudeCodeBuckets"], 1)
        self.assertEqual(present["claudeCodeSessions"], 2)
        self.assertEqual(present["lastSyncAt"], "2026-12-18T12:00:00Z")
        self.assertEqual(present["lastSyncResult"], "success")

        # VIBE_USAGE_STATE_DIR env resolution, ISO fractional timestamp ordering, and tie-break (Finding #4)
        state_only_dir = Path(self.tmp_dir) / "vibe-state-env"
        state_only_dir.mkdir(parents=True, exist_ok=True)
        (state_only_dir / "sync-history.json").write_text(json.dumps({
            "entries": [
                {"endedAt": "2026-12-18T12:00:00Z", "result": "failed"},
                {"endedAt": "2026-12-18T12:00:00.500Z", "result": "partial"},
                {"endedAt": "2026-12-18T12:00:00.500000Z", "result": "success"},
            ],
        }), encoding="utf-8")
        with temp_environ(VIBE_USAGE_DIR=None, VIBE_USAGE_STATE_DIR=str(state_only_dir)):
            from_env = telemetry.inspect_vibe_usage_status()
        self.assertTrue(from_env["detected"])
        self.assertEqual(from_env["lastSyncAt"], "2026-12-18T12:00:00.500000Z")
        self.assertEqual(from_env["lastSyncResult"], "success")

        # VIBE_USAGE_DIR takes precedence over VIBE_USAGE_STATE_DIR
        with temp_environ(VIBE_USAGE_DIR=self.vibe_dir, VIBE_USAGE_STATE_DIR=str(state_only_dir)):
            from_dir = telemetry.inspect_vibe_usage_status()
        self.assertEqual(from_dir["lastSyncAt"], "2026-12-18T12:00:00Z")

    def test_recover_transcript_with_deleted_worktree_dir(self):
        sid = "11111111-2222-3333-4444-777777777777"
        deleted_wt = os.path.join(self.ws_dir, ".claude", "worktrees", "removed-wt")
        self.assertFalse(os.path.exists(deleted_wt))
        self._write_transcript(
            Path(self.fake_home) / ".claude",
            deleted_wt,
            sid,
            [{"type": "assistant", "requestId": "r1", "message": {"id": "m1", "model": "claude-sonnet-4-6", "usage": {"input_tokens": 33, "output_tokens": 11}}}],
        )
        rec = telemetry.recover_transcript_with_worktree(self.ws_dir, sid, worktree_path=deleted_wt)
        self.assertTrue(rec.get("exists"))
        self.assertEqual(rec.get("model"), "claude-sonnet-4-6")
        self.assertEqual(rec.get("usage", {}).get("input_tokens"), 33)

    def test_sessions_metadata_synthetic_preservation_and_pid_bool(self):
        sid = "aaaaaaaa-1111-2222-3333-444444444444"
        tok = "tok1"
        num_id, _ = sessions.register_running_session(
            self.ws_dir, sid, "Test prompt", "sonnet",
            run_token=tok, backend="native", provider="claude",
            requested_model="sonnet", agent="workflow-reviewer", role="review",
        )
        self.assertEqual(num_id, 1)
        self.assertTrue(sessions.update_session_pid(self.ws_dir, 1, 4242, run_token=tok))
        self.assertFalse(sessions.update_session_pid(self.ws_dir, 1, 0, run_token=tok))
        self.assertFalse(sessions.update_session_pid(self.ws_dir, 1, 4243, run_token="wrong"))
        self.assertFalse(sessions.update_session_pid(self.ws_dir, 99, 4243))

        sessions.finalize_session(
            self.ws_dir, sid, "Test prompt", "<synthetic>",
            status="failed", existing_id=1, run_token=tok,
            backend="native", provider="claude", requested_model="sonnet",
            elapsed_sec=1.25, exit_code=1, error_category="rate_limited",
            error_summary="429 RESOURCE_EXHAUSTED", error_hint="Wait 10s",
        )
        entry = sessions.resolve_session_entry(self.ws_dir, "1")
        self.assertEqual(entry["model"], "sonnet")
        self.assertEqual(entry["requested_model"], "sonnet")
        self.assertEqual(entry["actual_model"], "<synthetic>")
        self.assertEqual(entry["error_category"], "rate_limited")
        self.assertEqual(entry["error_hint"], "Wait 10s")
        self.assertFalse(sessions.update_session_pid(self.ws_dir, 1, 4244))

        # Resuming and succeeding clears prior error fields and updates actual_model
        tok2 = "tok2"
        sessions.register_running_session(
            self.ws_dir, sid, "Retry", "sonnet", existing_id=1, run_token=tok2, requested_model="sonnet"
        )
        sessions.finalize_session(
            self.ws_dir, sid, "Retry", "claude-sonnet-4-6",
            status="completed", existing_id=1, run_token=tok2,
            elapsed_sec=2.0, exit_code=0, cost_usd=0.012,
            usage={"inputTokens": 100, "outputTokens": 50, "cacheReadTokens": 0, "cacheCreationTokens": 0},
        )
        entry2 = sessions.resolve_session_entry(self.ws_dir, "1")
        self.assertEqual(entry2["actual_model"], "claude-sonnet-4-6")
        self.assertIsNone(entry2["error_category"])
        self.assertIsNone(entry2["error_hint"])
        self.assertEqual(entry2["cost_usd"], 0.012)

    def test_ps_sorting_filtering_reconcile_and_stats(self):
        ws_a = os.path.join(self.tmp_dir, "ws_a")
        ws_b = os.path.join(self.tmp_dir, "ws_b")
        os.makedirs(ws_a)
        os.makedirs(ws_b)

        now_utc = datetime.datetime.now(datetime.timezone.utc)
        recent_iso = (now_utc - datetime.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        mid_iso = (now_utc - datetime.timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        newer_iso = (now_utc - datetime.timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
        old_iso = (now_utc - datetime.timedelta(days=20)).strftime("%Y-%m-%dT%H:%M:%SZ")

        sessions.save_registry(ws_a, {
            "cwd": os.path.realpath(ws_a),
            "sessions": [
                {
                    "id": 1, "session_id": "s-old", "title": "Old", "status": "completed",
                    "model": "m1", "provider": "openrouter", "turns": 2, "cost_usd": 0.05,
                    "usage": {"inputTokens": 100, "outputTokens": 20, "cacheReadTokens": 0, "cacheCreationTokens": 0},
                    "updated_at": old_iso,
                },
                {
                    "id": 2, "session_id": "s-dead", "title": "Dead PID", "status": "running", "pid": 999999,
                    "model": "m2", "provider": "claude", "turns": 1,
                    "updated_at": recent_iso,
                },
                {
                    "id": 3, "session_id": "s-untracked", "title": "Starting", "status": "running", "pid": None,
                    "model": "m2", "provider": "claude", "turns": 1,
                    "updated_at": recent_iso,
                },
            ],
        })
        sessions.save_registry(ws_b, {
            "cwd": os.path.realpath(ws_b),
            "sessions": [
                {
                    "id": 1, "session_id": "s-live", "title": "Live", "status": "running", "pid": os.getpid(),
                    "model": "m3", "provider": "claude", "turns": 3, "cost_usd": 0.1,
                    "usage": {"inputTokens": 300, "outputTokens": 40, "cacheReadTokens": 10, "cacheCreationTokens": 5},
                    "updated_at": newer_iso,
                },
                {
                    "id": 2, "session_id": "s-fail", "title": "Failed", "status": "failed",
                    "model": "m3", "provider": "claude", "turns": 1, "error_category": "rate_limited",
                    "error_summary": "429", "updated_at": mid_iso,
                },
            ],
        })

        with patch.object(sessions, "_is_pid_alive", side_effect=lambda p: p == os.getpid()), \
                patch.object(sessions, "_pgid_alive", side_effect=lambda p: p == os.getpid()):
            all_recent = sessions.list_all_sessions(sort_by="recent", limit=2)
            self.assertEqual([s["session_id"] for s in all_recent], ["s-live", "s-fail"])

            only_failed = sessions.list_all_sessions(status="failed", sort_by="recent")
            self.assertEqual([s["session_id"] for s in only_failed], ["s-fail"])

            stats = sessions.get_session_stats(all_workspaces=True, days=7)
            self.assertEqual(stats["total"], 4)
            self.assertEqual(stats["liveRunning"], 1)
            self.assertEqual(stats["staleRunning"], 1)
            self.assertEqual(stats["untrackedRunning"], 1)
            self.assertEqual(stats["totalTurns"], 6)
            self.assertAlmostEqual(stats["totalCostUsd"], 0.1)
            self.assertEqual(stats["totalTokens"], {
                "inputTokens": 300, "outputTokens": 40, "cacheReadTokens": 10, "cacheCreationTokens": 5,
            })
            self.assertEqual(stats["byErrorCategory"], {"rate_limited": 1})

            rec_res = sessions.reconcile_stale_sessions(all_workspaces=True)
            self.assertEqual(rec_res["checked"], 3)
            self.assertEqual(rec_res["reconciled"], 1)
            self.assertEqual(rec_res["live"], 1)
            self.assertEqual(rec_res["untracked"], 1)

            self.assertEqual(sessions.resolve_session_entry(ws_a, "2")["status"], "interrupted")
            self.assertIsNone(sessions.resolve_session_entry(ws_a, "2")["pid"])
            self.assertEqual(sessions.resolve_session_entry(ws_a, "3")["status"], "running")
            self.assertEqual(sessions.resolve_session_entry(ws_b, "1")["status"], "running")

    def test_cli_doctor_show_stats_reconcile_and_leading_cwd(self):
        os.makedirs(self.vibe_dir, exist_ok=True)
        (Path(self.vibe_dir) / "state.json").write_text(json.dumps({
            "buckets": {"claude-code|sonnet|w|h|2026-12-18": {}},
            "sessions": {"claude-code|abc": {}},
        }), encoding="utf-8")
        (Path(self.vibe_dir) / "sync-history.json").write_text(json.dumps({
            "entries": [{"endedAt": "2026-12-18T14:00:00Z", "result": "success"}],
        }), encoding="utf-8")

        sid = "bbbbbbbb-1111-2222-3333-444444444444"
        self._write_transcript(
            Path(self.fake_home) / ".claude",
            self.ws_dir,
            sid,
            [{"type": "assistant", "requestId": "r1", "message": {"id": "m1", "model": "claude-sonnet-4-6", "usage": {"input_tokens": 50, "output_tokens": 25}}}],
        )
        sessions.save_registry(self.ws_dir, {
            "cwd": os.path.realpath(self.ws_dir),
            "sessions": [
                {
                    "id": 1, "session_id": sid, "title": "Inspect me", "status": "failed",
                    "backend": "native", "provider": "claude", "requested_model": "sonnet",
                    "actual_model": "<synthetic>", "model": "sonnet", "turns": 1,
                    "elapsed_sec": 3.5, "exit_code": 1, "error_category": "rate_limited",
                    "error_summary": "RESOURCE_EXHAUSTED: quota will reset in 20s",
                    "updated_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                },
                {
                    "id": 2, "session_id": "dead-sid", "title": "Stale", "status": "running",
                    "pid": 999999, "model": "sonnet", "turns": 1,
                    "updated_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                },
            ],
        })

        env = self._clean_cli_env()
        doc_proc = run_cli_subprocess(["doctor", "-C", self.ws_dir, "--json"], env=env)
        doc_data = json.loads(doc_proc.stdout)
        self.assertEqual(doc_data["sessionsSummary"]["staleRunning"], 1)
        self.assertEqual(doc_data["sessionsSummary"]["liveRunning"], 0)
        self.assertTrue(doc_data["usageTracking"]["vibeUsageDiscoverable"])
        self.assertEqual(doc_data["usageTracking"]["discoverabilityReason"], "default_root")
        self.assertTrue(doc_data["usageTracking"]["vibeUsage"]["detected"])
        self.assertEqual(doc_data["usageTracking"]["vibeUsage"]["claudeCodeBuckets"], 1)

        # Verify `show` does not invoke `get_sessions_data` (enriches only the resolved entry)
        with patch.object(cli, "get_sessions_data", side_effect=AssertionError("duplicate scan!")) as _:
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_show = subcommands.handle_sessions(["show", "1", "-C", self.ws_dir, "--json"])
            self.assertEqual(rc_show, 0)
            show_data = json.loads(buf.getvalue())["session"]
            self.assertEqual(show_data["route"]["requestedModel"], "sonnet")
            self.assertEqual(show_data["route"]["actualModel"], "<synthetic>")
            self.assertEqual(show_data["elapsedSec"], 3.5)
            self.assertEqual(show_data["exitCode"], 1)
            self.assertEqual(show_data["errorCategory"], "rate_limited")
            self.assertIn("20s", show_data["errorHint"])
            self.assertTrue(show_data["usageTracking"]["trackable"])
            self.assertEqual(show_data["usage"]["inputTokens"], 50)

        show_txt_proc = run_cli_subprocess(["show", "1", "-C", self.ws_dir], env=env)
        self.assertIn("Error Hint", show_txt_proc.stdout)
        self.assertIn("Usage Tracking", show_txt_proc.stdout)

        # Leading -C <dir> stats --json
        stats_proc = run_cli_subprocess(["-C", self.ws_dir, "stats", "--days", "7", "--json"], env=env)
        stats_data = json.loads(stats_proc.stdout)
        self.assertEqual(stats_data["total"], 2)
        self.assertEqual(stats_data["byErrorCategory"]["rate_limited"], 1)

        stats_all_proc = run_cli_subprocess(["stats", "--all", "--days", "7", "--json"], env=env)
        self.assertEqual(json.loads(stats_all_proc.stdout)["scope"], "all_workspaces")

        ps_proc = run_cli_subprocess(["ps", "--all", "--limit", "1", "--json"], env=env)
        self.assertEqual(len(json.loads(ps_proc.stdout)["sessions"]), 1)

        rec_proc = run_cli_subprocess(["sessions", "reconcile", "-C", self.ws_dir, "--json"], env=env)
        self.assertEqual(json.loads(rec_proc.stdout)["reconciled"], 1)

        rec_top_proc = run_cli_subprocess(["-C", self.ws_dir, "reconcile", "--json"], env=env)
        self.assertEqual(json.loads(rec_top_proc.stdout)["reconciled"], 0)

    def test_runner_ephemeral_normal_transcript_and_synthetic_error_output(self):
        sid = "cccccccc-1111-2222-3333-444444444444"
        fake_claude = make_fake_exec(
            self.tmp_dir,
            "claude",
            "#!/bin/sh\n"
            "printf '{\"type\":\"assistant\",\"message\":{\"id\":\"m1\",\"model\":\"claude-sonnet-4-6\",\"usage\":{\"input_tokens\":40,\"output_tokens\":20},\"content\":[{\"type\":\"text\",\"text\":\"Done\"}]}}\\n'\n"
            f"printf '{{\"type\":\"result\",\"subtype\":\"success\",\"is_error\":false,\"duration_ms\":200,\"num_turns\":1,\"total_cost_usd\":0.005,\"session_id\":\"{sid}\",\"modelUsage\":{{\"claude-sonnet-4-6\":{{\"inputTokens\":40}}}},\"result\":\"All done\"}}\\n'\n",
        )
        env = self._clean_cli_env(CLAUDE_SUBAGENT_CLAUDE=fake_claude)

        # 1. --ephemeral warns and reports usageTracking.trackable == False
        eph_proc = run_cli_subprocess(
            ["--allow-unconfigured", "--ephemeral", "-C", self.ws_dir, "--json", "Ephemeral run"],
            env=env,
        )
        self.assertIn("--ephemeral skips Claude Code transcript persistence", eph_proc.stderr)
        eph_json = json.loads(eph_proc.stdout)
        self.assertTrue(eph_json["ok"])
        self.assertFalse(eph_json["usageTracking"]["trackable"])
        self.assertEqual(eph_json["usageTracking"]["reason"], "ephemeral_no_session_persistence")
        self.assertEqual(eph_json["metrics"]["usage"]["inputTokens"], 40)

        # 2. Normal run with transcript present reports trackable == True and persists usage
        self._write_transcript(
            Path(self.fake_home) / ".claude",
            self.ws_dir,
            sid,
            [{"type": "assistant", "requestId": "rq1", "message": {"id": "m1", "model": "claude-sonnet-4-6", "usage": {"input_tokens": 45, "output_tokens": 22, "cache_read_input_tokens": 10}}}],
        )
        norm_proc = run_cli_subprocess(
            ["--allow-unconfigured", "-C", self.ws_dir, "-m", "sonnet", "--json", "-q", "Normal run"],
            env=env,
        )
        norm_json = json.loads(norm_proc.stdout)
        self.assertTrue(norm_json["ok"])
        self.assertTrue(norm_json["usageTracking"]["trackable"])
        self.assertEqual(norm_json["metrics"]["usage"], {
            "inputTokens": 45, "outputTokens": 22, "cacheReadTokens": 10, "cacheCreationTokens": 0,
        })
        persisted = sessions.resolve_session_entry(self.ws_dir, "1")
        self.assertEqual(persisted["usage"]["inputTokens"], 45)
        self.assertTrue(persisted["transcript_path"].endswith(f"{sid}.jsonl"))

        # 3. Failed run returning <synthetic> + RESOURCE_EXHAUSTED surfaces errorCategory, hint, and requestedModel
        fake_fail_claude = make_fake_exec(
            self.tmp_dir,
            "claude_fail",
            "#!/bin/sh\n"
            "printf '{\"type\":\"result\",\"subtype\":\"error\",\"is_error\":true,\"duration_ms\":100,\"num_turns\":1,\"session_id\":\"dddddddd-1111-2222-3333-444444444444\",\"modelUsage\":{\"<synthetic>\":{\"inputTokens\":0}},\"result\":\"429 RESOURCE_EXHAUSTED: quota will reset after 15m.\"}\\n'\n"
            "exit 1\n",
        )
        fail_env = self._clean_cli_env(CLAUDE_SUBAGENT_CLAUDE=fake_fail_claude)
        fail_proc = run_cli_subprocess(
            ["--allow-unconfigured", "-C", self.ws_dir, "-m", "sonnet", "--json", "-q", "Fail run"],
            env=fail_env,
            check=False,
        )
        self.assertEqual(fail_proc.returncode, 1)
        fail_json = json.loads(fail_proc.stdout)
        self.assertFalse(fail_json["ok"])
        self.assertEqual(fail_json["errorCategory"], "rate_limited")
        self.assertTrue(fail_json["retryable"])
        self.assertIn("15m", fail_json["errorHint"])
        self.assertEqual(fail_json["route"]["requestedModel"], "sonnet")
        self.assertEqual(fail_json["route"]["model"], "sonnet")
        self.assertEqual(fail_json["route"]["actualModel"], "<synthetic>")

        fail_txt_proc = run_cli_subprocess(
            ["--allow-unconfigured", "-C", self.ws_dir, "-m", "sonnet", "-q", "Fail run text"],
            env=fail_env,
            check=False,
        )
        self.assertIn("sonnet (upstream error)", fail_txt_proc.stdout)
        self.assertIn("rate_limited", fail_txt_proc.stdout)

    def test_resume_synthetic_error_interrupted_clears_stale_exit_code_and_signal(self):
        # Turn 1 succeeds with exit_code=0, cost_usd=0.015
        turn1_script = make_fake_exec(
            self.tmp_dir,
            "claude_t1",
            "#!/bin/sh\n"
            "printf '{\"type\":\"assistant\",\"message\":{\"id\":\"m1\",\"model\":\"claude-sonnet-4-6\",\"usage\":{\"input_tokens\":50,\"output_tokens\":25},\"content\":[{\"type\":\"text\",\"text\":\"Turn 1\"}]}}\\n'\n"
            "printf '{\"type\":\"result\",\"subtype\":\"success\",\"is_error\":false,\"duration_ms\":100,\"num_turns\":1,\"total_cost_usd\":0.015,\"session_id\":\"eeeeeeee-1111-2222-3333-444444444444\",\"modelUsage\":{\"claude-sonnet-4-6\":{\"inputTokens\":50}},\"result\":\"T1 done\"}\\n'\n",
        )
        env1 = self._clean_cli_env(CLAUDE_SUBAGENT_CLAUDE=turn1_script)
        p1 = run_cli_subprocess(["--allow-unconfigured", "-C", self.ws_dir, "-m", "sonnet", "--json", "-q", "Turn 1"], env=env1)
        self.assertTrue(json.loads(p1.stdout)["ok"])
        e1 = sessions.resolve_session_entry(self.ws_dir, "1")
        self.assertEqual(e1["exit_code"], 0)
        self.assertEqual(e1["cost_usd"], 0.015)

        # Turn 2 resumes #1 and hits <synthetic> 429 error (clears stale cost_usd, updates exit_code=1)
        turn2_script = make_fake_exec(
            self.tmp_dir,
            "claude_t2",
            "#!/bin/sh\n"
            "printf '{\"type\":\"result\",\"subtype\":\"error\",\"is_error\":true,\"duration_ms\":50,\"num_turns\":1,\"session_id\":\"eeeeeeee-1111-2222-3333-444444444444\",\"modelUsage\":{\"<synthetic>\":{\"inputTokens\":0}},\"result\":\"429 RESOURCE_EXHAUSTED: quota will reset in 10s\"}\\n'\n"
            "exit 1\n",
        )
        env2 = self._clean_cli_env(CLAUDE_SUBAGENT_CLAUDE=turn2_script)
        p2 = run_cli_subprocess(["send", "1", "--allow-unconfigured", "-C", self.ws_dir, "-m", "sonnet", "--json", "-q", "Turn 2"], env=env2, check=False)
        self.assertEqual(p2.returncode, 1)
        e2 = sessions.resolve_session_entry(self.ws_dir, "1")
        self.assertEqual(e2["status"], "failed")
        self.assertEqual(e2["exit_code"], 1)
        self.assertIsNone(e2["cost_usd"])
        self.assertEqual(e2["actual_model"], "<synthetic>")
        self.assertEqual(e2["model"], "sonnet")

        # Turn 3 resumes #1 and is interrupted mid-stream via KeyboardInterrupt (exit_code=-1, partial usage)
        def interrupt_mid_stream(cmd, cwd, timeout, on_line, on_start):
            on_start(98765)
            on_line(json.dumps({
                "type": "assistant",
                "message": {
                    "id": "m_part",
                    "model": "claude-sonnet-4-6",
                    "usage": {"input_tokens": 77, "output_tokens": 13},
                    "content": [{"type": "text", "text": "Partial"}],
                },
            }))
            raise KeyboardInterrupt()

        with patch.object(cli, "load_config", return_value={}), \
                patch.object(cli, "resolve_effective_route", return_value=("native", "claude", "sonnet", None, "test")), \
                patch.object(cli, "build_command", return_value=["never-executed"]), \
                patch.object(cli, "get_git_head", return_value=None), \
                patch.object(cli, "run_subprocess_streaming", side_effect=interrupt_mid_stream), \
                self.assertRaises(KeyboardInterrupt):
            cli.execute_subagent("Turn 3", cwd=self.ws_dir, resume="1", model="sonnet", quiet=True, json_output=True)

        e3 = sessions.resolve_session_entry(self.ws_dir, "1")
        self.assertEqual(e3["status"], "interrupted")
        self.assertEqual(e3["exit_code"], -1)
        self.assertIsNone(e3["cost_usd"])
        self.assertEqual(e3["usage"]["inputTokens"], 77)
        self.assertEqual(e3["usage"]["outputTokens"], 13)

        # Negative POSIX signal exit code (-15) is treated as interrupted
        with patch.object(cli, "load_config", return_value={}), \
                patch.object(cli, "resolve_effective_route", return_value=("native", "claude", "sonnet", None, "test")), \
                patch.object(cli, "build_command", return_value=["never-executed"]), \
                patch.object(cli, "get_git_head", return_value=None), \
                patch.object(cli, "run_subprocess_streaming", return_value=(-15, "", "Terminated")):
            rc, out = cli.execute_subagent("Turn 4", cwd=self.ws_dir, resume="1", model="sonnet", quiet=True, json_output=True)
        self.assertEqual(rc, 1)
        sig_json = json.loads(out)
        self.assertEqual(sig_json["status"], "interrupted")
        self.assertEqual(sig_json["errorCategory"], "interrupted")

    def test_cli_flag_validation_help_empty_filter_legacy_show_and_richer_outputs(self):
        env = self._clean_cli_env()

        # Setup legacy session (no backend/provider/requested_model/actual_model/cost/usage) + rich failed session
        os.makedirs(self.vibe_dir, exist_ok=True)
        (Path(self.vibe_dir) / "state.json").write_text(json.dumps({
            "buckets": {"claude-code|sonnet|w|h|2026-12-18": {}, "claude-code|opus|w|h|2026-12-18": {}},
            "sessions": {"claude-code|s1": {}},
        }), encoding="utf-8")
        (Path(self.vibe_dir) / "sync-history.json").write_text(json.dumps({
            "entries": [{"endedAt": "2026-12-18T14:00:00Z", "result": "success"}],
        }), encoding="utf-8")

        now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        sessions.save_registry(self.ws_dir, {
            "cwd": os.path.realpath(self.ws_dir),
            "sessions": [
                {"id": 1, "session_id": "legacy-sid-1", "title": "Legacy", "status": "completed", "model": "sonnet", "turns": 1, "updated_at": now_iso},
                {
                    "id": 2, "session_id": "rich-sid-2", "title": "Rich Fail", "status": "failed",
                    "backend": "native", "provider": "claude", "model": "opus", "turns": 2,
                    "cost_usd": 0.02, "usage": {"inputTokens": 100, "outputTokens": 50, "cacheReadTokens": 0, "cacheCreationTokens": 0},
                    "error_category": "rate_limited", "updated_at": now_iso,
                },
            ],
        })

        # Invalid --status / negative --limit / --days 0
        bad_status = run_cli_subprocess(["ps", "-C", self.ws_dir, "--status", "bogus"], env=env, check=False)
        self.assertNotEqual(bad_status.returncode, 0)
        self.assertIn("Invalid --status", bad_status.stderr)

        bad_status_json = run_cli_subprocess(["ps", "-C", self.ws_dir, "--status", "bogus", "--json"], env=env, check=False)
        self.assertNotEqual(bad_status_json.returncode, 0)
        self.assertFalse(json.loads(bad_status_json.stdout)["ok"])

        bad_limit = run_cli_subprocess(["ps", "-C", self.ws_dir, "--limit", "-1"], env=env, check=False)
        self.assertNotEqual(bad_limit.returncode, 0)
        self.assertIn("--limit", bad_limit.stderr)

        bad_days = run_cli_subprocess(["stats", "-C", self.ws_dir, "--days", "0"], env=env, check=False)
        self.assertNotEqual(bad_days.returncode, 0)
        self.assertIn("--days", bad_days.stderr)

        # Case-insensitive --status normalization
        upper_ps = run_cli_subprocess(["ps", "-C", self.ws_dir, "--status", "COMPLETED", "--json"], env=env)
        self.assertEqual(len(json.loads(upper_ps.stdout)["sessions"]), 1)

        # Target verb --help
        for verb in ("show", "stop", "rm", "close"):
            help_proc = run_cli_subprocess([verb, "--help"], env=env)
            self.assertEqual(help_proc.returncode, 0)
            self.assertIn(f"claude-subagent {verb}", help_proc.stdout)

        # Empty-filter ps message (workspace & --all)
        empty_ws_ps = run_cli_subprocess(["ps", "-C", self.ws_dir, "--status", "stopped"], env=env)
        self.assertIn("No matching subagent sessions (0/2 shown)", empty_ws_ps.stdout)

        empty_all_ps = run_cli_subprocess(["ps", "--all", "--status", "stopped"], env=env)
        self.assertIn("No matching subagent sessions (0/2 shown)", empty_all_ps.stdout)

        # Legacy `show` omits redundant `Route: unknown`
        legacy_show = run_cli_subprocess(["show", "1", "-C", self.ws_dir], env=env)
        self.assertNotIn("**Route**", legacy_show.stdout)

        # Richer `stats` text output
        stats_txt = run_cli_subprocess(["stats", "-C", self.ws_dir, "--days", "7"], env=env)
        self.assertIn("(last 7 days)", stats_txt.stdout)
        self.assertIn("**By Status**", stats_txt.stdout)
        self.assertIn("**By Model**", stats_txt.stdout)
        self.assertIn("**By Provider**", stats_txt.stdout)
        self.assertIn("**By Error**", stats_txt.stdout)
        self.assertIn("(recorded on 1/2 sessions)", stats_txt.stdout)

        # Richer `doctor` text output
        doc_txt = run_cli_subprocess(["doctor", "-C", self.ws_dir], env=env)
        self.assertIn("claude-code: 2 buckets / 1 sessions", doc_txt.stdout)

        # Strict unknown-flag rejection on target verbs (Finding #3)
        bad_show = run_cli_subprocess(["show", "1", "-C", self.ws_dir, "--bogus"], env=env, check=False)
        self.assertNotEqual(bad_show.returncode, 0)
        self.assertIn("unrecognized arguments: --bogus", bad_show.stderr)

        bad_rm = run_cli_subprocess(["rm", "1", "-C", self.ws_dir, "--force"], env=env, check=False)
        self.assertNotEqual(bad_rm.returncode, 0)
        self.assertIn("unrecognized arguments: --force", bad_rm.stderr)

    def test_leading_flags_verb_dispatch_timestamps_and_normalize_usage(self):
        # 1. Leading flags before subcommand verbs (Finding #1)
        fake_claude = make_fake_exec(self.tmp_dir, "claude_sentinel", "#!/bin/sh\necho SHOULD_NOT_RUN >&2\nexit 99\n")
        env = self._clean_cli_env(CLAUDE_SUBAGENT_CLAUDE=fake_claude)
        sid = "ffffffff-1111-2222-3333-444444444444"
        sessions.save_registry(self.ws_dir, {
            "cwd": os.path.realpath(self.ws_dir),
            "sessions": [{"id": 1, "session_id": sid, "title": "Target", "status": "completed", "model": "sonnet", "turns": 1}],
        })

        send_dry = run_cli_subprocess(
            ["-C", self.ws_dir, "--allow-unconfigured", "--provider", "claude", "send", "1", "--dry-run", "hi"],
            env=env,
        )
        send_data = json.loads(send_dry.stdout)
        self.assertEqual(send_data["sessionId"], sid)
        self.assertIn("--resume", send_data["command"])
        self.assertIn(sid, send_data["command"])
        self.assertNotIn("--fork-session", send_data["command"])

        fork_dry = run_cli_subprocess(
            ["--allow-unconfigured", "-C", self.ws_dir, "-m", "sonnet", "fork", "1", "--dry-run", "branch"],
            env=env,
        )
        fork_data = json.loads(fork_dry.stdout)
        self.assertTrue(fork_data["forkSession"])
        self.assertEqual(fork_data["sessionId"], sid)
        self.assertIn("--fork-session", fork_data["command"])

        doc_json = run_cli_subprocess(["--json", "doctor", "-C", self.ws_dir], env=env)
        self.assertIn("usageTracking", json.loads(doc_json.stdout))

        ps_json = run_cli_subprocess(["--json", "ps", "-C", self.ws_dir, "--limit", "5"], env=env)
        self.assertEqual(len(json.loads(ps_json.stdout)["sessions"]), 1)

        stats_json = run_cli_subprocess(["-C", self.ws_dir, "--json", "stats", "--days", "7"], env=env)
        self.assertEqual(json.loads(stats_json.stdout)["days"], 7)

        # Unsupported flag before direct verb fails fast without launching Claude
        bad_stats = run_cli_subprocess(["-C", self.ws_dir, "-q", "stats"], env=env, check=False)
        self.assertNotEqual(bad_stats.returncode, 0)
        self.assertNotIn("SHOULD_NOT_RUN", bad_stats.stderr)
        self.assertIn("unrecognized arguments: -q", bad_stats.stderr)

        # Normal prompts with -w "<prompt>" or -m <model> "<prompt>" still dispatch as prompts
        wt_dry = run_cli_subprocess(
            ["--allow-unconfigured", "-C", self.ws_dir, "--dry-run", "-w", "fix bug"],
            env=env,
        )
        wt_data = json.loads(wt_dry.stdout)
        self.assertIn("--worktree", wt_data["command"])
        self.assertIn("fix bug", wt_data["command"])

        msg_dry = run_cli_subprocess(
            ["--allow-unconfigured", "-C", self.ws_dir, "-m", "sonnet", "--dry-run", "explain ps and stats"],
            env=env,
        )
        msg_data = json.loads(msg_dry.stdout)
        self.assertIn("explain ps and stats", msg_data["command"])

        # 2. Python 3.9 ISO timestamp normalization in sessions._parse_session_timestamp (Finding #2)
        dt_short = sessions._parse_session_timestamp("2026-12-18T12:00:00.5z")
        self.assertIsNotNone(dt_short)
        self.assertEqual(dt_short.microsecond, 500000)

        dt_nano = sessions._parse_session_timestamp("2026-12-18T12:00:00.123456789Z")
        self.assertIsNotNone(dt_nano)
        self.assertEqual(dt_nano.microsecond, 123456)

        dt_local = sessions._parse_session_timestamp("2026-12-18 12:00")
        self.assertIsNotNone(dt_local)

        # 3. Uniform cache_creation TTL fallback in runner._normalize_usage (Finding #4)
        norm_ttl = runner._normalize_usage({
            "input_tokens": 10,
            "output_tokens": 5,
            "cache_read_input_tokens": 20,
            "cache_creation_input_tokens": 0,
            "cache_creation": {"ephemeral_5m_input_tokens": 30, "ephemeral_1h_input_tokens": 70},
        })
        self.assertEqual(
            norm_ttl,
            {"inputTokens": 10, "outputTokens": 5, "cacheReadTokens": 20, "cacheCreationTokens": 100},
        )
        norm_direct = runner._normalize_usage({
            "input_tokens": 10,
            "output_tokens": 5,
            "cache_creation_input_tokens": 150,
            "cache_creation": {"ephemeral_5m_input_tokens": 30, "ephemeral_1h_input_tokens": 70},
        })
        self.assertEqual(norm_direct["cacheCreationTokens"], 150)


if __name__ == "__main__":
    unittest.main()
