"""Unit tests for Tier 1 native Claude Code orchestration and diagnostics."""
from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

import claude_subagent.cli as cs
from claude_subagent import subcommands
from claude_subagent.telemetry import StreamStateTracker


class TestNativeOrchestration(unittest.TestCase):
    def test_resolve_agents_input_inline_and_file_and_validation(self):
        raw = '{"reviewer": {"description": "Reviews diffs", "prompt": "Check bugs"}}'
        self.assertEqual(cs.resolve_agents_input(raw), raw)
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "agents.json")
            with open(p, "w", encoding="utf-8") as f:
                f.write(raw + "\n")
            self.assertEqual(cs.resolve_agents_input(p), raw)
        with self.assertRaises(ValueError):
            cs.resolve_agents_input("not-json")
        with self.assertRaises(TypeError):
            cs.resolve_agents_input('["list", "not", "object"]')
        with self.assertRaises(ValueError):
            cs.resolve_agents_input("")

    def test_build_command_agents_auto_forwards_subagent_text_in_stream_json_only(self):
        agents_json = '{"scout": {"description": "Scouts", "prompt": "Find entrypoints"}}'
        cmd = cs.build_command(
            prompt="lead goal",
            backend="native",
            provider="claude",
            claude_path="/usr/bin/claude",
            crouter_path="",
            agents=agents_json,
            output_format="stream-json",
        )
        self.assertIn("--agents", cmd)
        self.assertEqual(cmd[cmd.index("--agents") + 1], agents_json)
        self.assertIn("--forward-subagent-text", cmd)

        cmd_raw = cs.build_command(
            prompt="lead goal",
            backend="native",
            provider="claude",
            claude_path="/usr/bin/claude",
            crouter_path="",
            agents=agents_json,
            forward_subagent_text=True,
            output_format="json",
        )
        self.assertIn("--agents", cmd_raw)
        self.assertNotIn("--forward-subagent-text", cmd_raw)
        self.assertNotIn("--verbose", cmd_raw)
        self.assertNotIn("--include-partial-messages", cmd_raw)

    def test_dry_run_exposes_agents_and_forward_flag(self):
        with tempfile.TemporaryDirectory() as td:
            agents_json = '{"rev": {"description": "Review", "prompt": "Audit"}}'
            rc, out = cs.execute_subagent(
                prompt="Plan and execute",
                cwd=td,
                provider="claude",
                agents=agents_json,
                allow_unconfigured=True,
                dry_run=True,
            )
            self.assertEqual(rc, 0)
            payload = json.loads(out)
            self.assertEqual(payload["agents"], agents_json)
            self.assertTrue(payload["forwardSubagentText"])
            self.assertIn("--agents", payload["command"])
            self.assertIn("--forward-subagent-text", payload["command"])

    def test_dry_run_rejects_invalid_agents_json(self):
        with tempfile.TemporaryDirectory() as td:
            rc, out = cs.execute_subagent(
                prompt="Plan",
                cwd=td,
                provider="claude",
                agents="{bad json",
                allow_unconfigured=True,
                dry_run=True,
                json_output=True,
            )
            self.assertEqual(rc, 1)
            payload = json.loads(out)
            self.assertFalse(payload["ok"])
            self.assertIn("Invalid --agents", payload["error"])

    def test_telemetry_nested_subagent_and_orchestration_tool_hints(self):
        tracker = StreamStateTracker()
        # Root assistant turn
        root_ev = json.dumps({
            "type": "assistant",
            "message": {
                "model": "claude-sonnet-4-6",
                "content": [
                    {"type": "tool_use", "name": "SendMessage", "input": {"to": "reviewer", "message": "Please audit auth.py"}}
                ],
            },
        })
        act1 = tracker.consume_line(root_ev)
        self.assertEqual(tracker.turns, 1)
        self.assertEqual(tracker.model, "claude-sonnet-4-6")
        self.assertIn("Tool `SendMessage`: to reviewer: Please audit auth.py", act1)

        # Nested subagent event (has parent_tool_use_id) must NOT bump root turns or overwrite root model
        sub_ev = json.dumps({
            "type": "assistant",
            "parent_tool_use_id": "toolu_123",
            "message": {
                "model": "claude-haiku-4-5",
                "content": [
                    {"type": "tool_use", "name": "EnterWorktree", "input": {"name": "slice-a"}}
                ],
            },
        })
        act2 = tracker.consume_line(sub_ev)
        self.assertEqual(tracker.turns, 1)
        self.assertEqual(tracker.model, "claude-sonnet-4-6")
        self.assertEqual(act2, "[subagent] Tool `EnterWorktree`: slice-a")

        # Task tool preserves subagent_type: description format
        task_ev = json.dumps({
            "type": "assistant",
            "message": {
                "model": "claude-sonnet-4-6",
                "content": [
                    {"type": "tool_use", "name": "Task", "input": {"subagent_type": "Explore", "description": "Map auth flow"}}
                ],
            },
        })
        act3 = tracker.consume_line(task_ev)
        self.assertEqual(tracker.turns, 2)
        self.assertEqual(act3, "Tool `Task`: Explore: Map auth flow")

        # Empty message/description fields must not raise IndexError
        root_init = json.dumps({"type": "system", "subtype": "init", "session_id": "root-sess-1", "model": "claude-sonnet-4-6"})
        tracker.consume_line(root_init)
        send_only_to = json.dumps({
            "type": "assistant",
            "session_id": "root-sess-1",
            "message": {"model": "claude-sonnet-4-6", "content": [{"type": "tool_use", "name": "SendMessage", "input": {"to": "reviewer"}}]},
        })
        task_only_type = json.dumps({
            "type": "assistant",
            "parent_tool_use_id": "toolu_999",
            "session_id": "child-sess-999",
            "message": {"model": "claude-haiku-4-5", "content": [{"type": "tool_use", "name": "Task", "input": {"subagent_type": "Explore"}}]},
        })
        self.assertEqual(tracker.consume_line(send_only_to), "Tool `SendMessage`: to reviewer")
        self.assertEqual(tracker.consume_line(task_only_type), "[subagent] Tool `Task`: Explore")
        # Nested child session_id must NOT overwrite established root session_id
        self.assertEqual(tracker.session_id, "root-sess-1")

    def test_list_native_claude_agents_success_and_degradation(self):
        fake_agents = [{"id": "abc123", "kind": "background", "state": "running", "name": "worker-1", "cwd": "/tmp"}]
        with mock.patch("claude_subagent.cli._is_executable_file", return_value=True), \
             mock.patch("subprocess.run", return_value=mock.Mock(returncode=0, stdout=json.dumps(fake_agents), stderr="")):
            res = subcommands.list_native_claude_agents(cwd="/tmp", include_all=True, claude_path="/usr/bin/claude")
            self.assertTrue(res["available"])
            self.assertEqual(len(res["agents"]), 1)
            self.assertEqual(res["agents"][0]["id"], "abc123")

        with mock.patch("claude_subagent.cli._is_executable_file", return_value=True), \
             mock.patch("subprocess.run", return_value=mock.Mock(returncode=1, stdout="", stderr="unknown command: agents")):
            res_err = subcommands.list_native_claude_agents(claude_path="/usr/bin/claude")
            self.assertFalse(res_err["available"])
            self.assertEqual(res_err["agents"], [])
            self.assertIn("unknown command", res_err["error"])

    def test_inspect_claude_startup_and_doctor_json(self):
        with tempfile.TemporaryDirectory() as td:
            cc_dir = os.path.join(td, "cc")
            proj_dir = os.path.join(td, "repo")
            os.makedirs(cc_dir)
            os.makedirs(os.path.join(proj_dir, ".claude"))
            with open(os.path.join(cc_dir, "settings.json"), "w", encoding="utf-8") as f:
                json.dump({"hooks": {"SessionStart": [{"hooks": []}]}, "enabledPlugins": {"p1": True, "p2": False}}, f)
            with open(os.path.join(proj_dir, ".claude", "settings.json"), "w", encoding="utf-8") as f:
                json.dump({"hooks": {"SessionStart": [{"hooks": []}, {"hooks": []}]}, "enabledPlugins": {"p3": True}}, f)

            with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": cc_dir, "CLAUDE_SUBAGENT_CONFIG": os.path.join(td, "cfg.json")}):
                info = subcommands.inspect_claude_startup(proj_dir)
                self.assertEqual(info["sessionStartHooks"], 3)
                self.assertEqual(info["enabledPlugins"], 2)
                self.assertIsNotNone(info["hint"])

                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = subcommands.handle_doctor(["-C", proj_dir, "--json"])
                self.assertEqual(rc, 0)
                doc = json.loads(buf.getvalue())
                self.assertEqual(doc["claudeStartup"]["sessionStartHooks"], 3)
                self.assertEqual(doc["claudeStartup"]["enabledPlugins"], 2)


if __name__ == "__main__":
    unittest.main()
