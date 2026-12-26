"""Offline regression tests for the 4 audit-hardening fixes."""
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from support import SessionSandboxTestCase  # noqa: E402

from claude_subagent import cli, sessions, subcommands, team_worker, teams, telemetry  # noqa: E402


class AuditHardeningTests(SessionSandboxTestCase):
    def test_clear_sessions_rejects_key_mismatch_and_live_running_entry(self):
        sessions.register_running_session(self.cwd, "s1", "task 1", "fake", pid=101, run_token="t1")
        with patch.object(sessions, "_is_pid_alive", return_value=False), \
                patch.object(sessions, "_pgid_alive", return_value=False):
            observed_reg = sessions.load_registry(self.cwd)
            # Mutate session_id under the hood so key set changes.
            mutated = json.loads(json.dumps(observed_reg))
            mutated["sessions"][0]["session_id"] = "s1-changed"
            sessions.save_registry(self.cwd, mutated)

            with patch.object(sessions, "load_registry", return_value=observed_reg), \
                    self.assertRaises(sessions.SessionBusyError):
                sessions.clear_sessions(self.cwd)

        # Now test live running entry inside _clear.
        self.reset_registry()
        sessions.register_running_session(self.cwd, "s2", "task 2", "fake", pid=202, run_token="t2")
        observed_reg = sessions.load_registry(self.cwd)

        def fake_teardown(entry, **kwargs):
            return True, True, True, None

        with patch.object(sessions, "load_registry", return_value=observed_reg), \
                patch.object(sessions, "_teardown_running_entry", side_effect=fake_teardown), \
                patch.object(sessions, "_is_pid_alive", return_value=True), \
                self.assertRaises(sessions.SessionBusyError):
            sessions.clear_sessions(self.cwd)

    def test_recover_session_telemetry_preserves_partial_fields_on_oserror(self):
        proj_dir = os.path.join(self.cwd, "projects", telemetry._encode_claude_project_dir(self.cwd))
        os.makedirs(proj_dir, exist_ok=True)
        sid = "11111111-2222-3333-4444-555555555555"
        transcript = os.path.join(proj_dir, f"{sid}.jsonl")
        line = json.dumps({
            "type": "assistant",
            "message": {
                "model": "claude-sonnet-5-6",
                "content": [{"type": "text", "text": "Working on fix"}],
            },
        }) + "\n"
        with open(transcript, "w", encoding="utf-8") as f:
            f.write(line)

        class ExplodingStream:
            def __init__(self, first_line):
                self._lines = [first_line]
                self._yielded = False

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def __iter__(self):
                return self

            def __next__(self):
                if not self._yielded:
                    self._yielded = True
                    return self._lines[0]
                raise OSError("disk read error")

        with patch("builtins.open", return_value=ExplodingStream(line)):
            rec = telemetry.recover_session_telemetry(self.cwd, sid, claude_projects_dir=os.path.join(self.cwd, "projects"))

        self.assertTrue(rec["exists"])
        self.assertEqual(rec["transcript_path"], transcript)
        self.assertEqual(rec["model"], "claude-sonnet-5-6")
        self.assertEqual(rec["num_turns"], 1)
        self.assertEqual(rec["last_activity"], "Working on fix")

    def test_doctor_json_requires_non_empty_backend_in_default_route(self):
        env_base = {
            "configured": True,
            "configPath": "/tmp/cfg.json",
            "claude": {"available": True, "path": "/usr/local/bin/claude"},
            "crouter": {"installed": False, "providers": []},
            "agents": [],
        }
        for bad_route in ({}, {"backend": ""}, {"backend": "   "}, None):
            with self.subTest(bad_route=bad_route):
                env = dict(env_base, config={"defaultRoute": bad_route})
                stdout = io.StringIO()
                with patch.object(cli, "discover_environment", return_value=env), \
                        patch.object(cli, "get_sessions_data", return_value=[]), \
                        redirect_stdout(stdout):
                    rc = subcommands.handle_doctor(["-C", self.cwd, "--json"])
                self.assertEqual(rc, 0)
                payload = json.loads(stdout.getvalue())
                self.assertFalse(payload["ok"])

    def test_launch_detached_member_shared_by_spawn_and_send_bg(self):
        with tempfile.TemporaryDirectory() as team_dir:
            team_json = os.path.join(team_dir, "team.json")
            initial = {
                "name": "alpha",
                "status": "active",
                "members": {
                    "worker1": {
                        "name": "worker1",
                        "status": "running",
                        "runToken": "tok-1",
                        "workerPid": None,
                        "logPath": None,
                    }
                },
            }
            with open(team_json, "w", encoding="utf-8") as f:
                json.dump(initial, f)

            posted = []

            def fake_post(tdir, sender, text):
                posted.append((sender, text))
                return {"seq": len(posted), "sender": sender, "text": text}

            with patch.object(team_worker, "_spawn_detached_worker", return_value=(4242, "/tmp/w1.log")), \
                    patch.object(team_worker, "post_board_message", side_effect=fake_post):
                rec, pid, log_path = team_worker._launch_detached_member(
                    team_dir,
                    "worker1",
                    "tok-1",
                    {"mode": "spawn", "cwd": self.cwd},
                    "Spawned @worker1 in background (pid={pid}).",
                )

            self.assertEqual((pid, log_path), (4242, "/tmp/w1.log"))
            self.assertEqual(rec["workerPid"], 4242)
            self.assertEqual(rec["logPath"], "/tmp/w1.log")
            self.assertEqual(posted, [("coordinator", "Spawned @worker1 in background (pid=4242).")])
            self.assertIs(teams._launch_detached_member, team_worker._launch_detached_member)


if __name__ == "__main__":
    unittest.main()
