"""Offline regressions for round ownership across stop, resume and worker exit."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from claude_subagent import cli, sessions


class SessionLifecycleTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.cwd = workspace.name
        env = patch.dict(os.environ, {
            "CLAUDE_SUBAGENT_STATE_DIR": str(Path(self.cwd) / "state"),
            "CLAUDE_SUBAGENT_CONFIG": str(Path(self.cwd) / "config.json"),
        })
        env.start()
        self.addCleanup(env.stop)
        self.sid = "11111111-2222-3333-4444-555555555555"
        # Fixture PIDs are not host processes. Individual liveness cases
        # override these deterministic defaults.
        for name in ("_is_pid_alive", "_pgid_alive"):
            mocked = patch.object(sessions, name, return_value=False)
            mocked.start()
            self.addCleanup(mocked.stop)

    def entry(self):
        return sessions.load_registry(self.cwd)["sessions"][0]

    def start(self, token, pid=101):
        return sessions.register_running_session(
            self.cwd, self.sid, "task", "fake", existing_id=1,
            pid=pid, run_token=token,
        )

    def seed_legacy_running(self):
        sessions.save_registry(self.cwd, {"sessions": [{
            "id": 1, "session_id": self.sid, "title": "task", "turns": 1,
            "status": "running", "pid": 101,
        }]})

    def stop(self, terminate=True):
        with patch.object(sessions, "_is_pid_alive", return_value=True), \
                patch.object(sessions, "_terminate_pid_group", return_value=terminate) as kill:
            result = sessions.stop_session(self.cwd, "1")
        kill.assert_called_once_with(101, grace_sec=2.0)
        return result

    def test_failed_termination_preserves_running_pid_and_no_stop_intent(self):
        self.seed_legacy_running()
        before = self.entry()
        result = self.stop(terminate=False)
        self.assertFalse(result["ok"])
        self.assertFalse(result["terminated"])
        self.assertEqual(self.entry(), before)
        # A later worker failure must not be relabelled as a successful stop.
        sessions.finalize_session(self.cwd, self.sid, "task", "fake", status="failed", existing_id=1)
        self.assertEqual(self.entry()["status"], "failed")

    def test_delete_cli_keeps_live_session_when_termination_fails(self):
        for command in (["sessions", "delete", "1"], ["rm", "1"]):
            for as_json in (False, True):
                with self.subTest(command=command, as_json=as_json):
                    self.seed_legacy_running()
                    before = self.entry()
                    stdout, stderr = io.StringIO(), io.StringIO()
                    argv = command + ["--cwd", self.cwd] + (["--json"] if as_json else [])
                    with patch.object(cli, "_is_pid_alive", return_value=True), \
                            patch.object(cli, "_terminate_pid_group", return_value=False) as kill, \
                            patch.object(cli, "delete_session", wraps=sessions.delete_session) as delete, \
                            redirect_stdout(stdout), redirect_stderr(stderr), \
                            self.assertRaises(SystemExit) as exit_result:
                        cli.main(argv)
                    self.assertEqual(exit_result.exception.code, 1)
                    kill.assert_called_once_with(101, grace_sec=2.0)
                    delete.assert_not_called()
                    self.assertEqual(self.entry(), before)
                    if as_json:
                        result = json.loads(stdout.getvalue())
                        self.assertFalse(result["ok"])
                        self.assertFalse(result["terminated"])
                        self.assertIn("did not terminate", result["error"])
                        self.assertEqual(stderr.getvalue(), "")
                    else:
                        self.assertEqual(stdout.getvalue(), "")
                        self.assertIn("did not terminate", stderr.getvalue())

    def test_pending_pid_stop_preserves_round_until_pid_is_attached(self):
        for pid in (None, 0, -1, "101", True):
            with self.subTest(pid=pid):
                self.start("pending", pid=pid)
                before = self.entry()
                with patch.object(sessions, "_is_pid_alive") as alive, \
                        patch.object(sessions, "_pgid_alive", create=True) as group_alive, \
                        patch.object(sessions, "_terminate_pid_group") as kill:
                    result = sessions.stop_session(self.cwd, "1")
                self.assertFalse(result["ok"])
                self.assertFalse(result["terminated"])
                self.assertEqual(self.entry(), before)
                alive.assert_not_called()
                group_alive.assert_not_called()
                kill.assert_not_called()
                sessions.update_session_pid(self.cwd, 1, 101, run_token="pending")
                self.assertEqual(self.entry()["pid"], 101)
                self.assertEqual(self.entry()["status"], "running")
                self.assertTrue(self.stop()["ok"])

    def test_stop_checks_surviving_process_group_after_leader_exit(self):
        for terminated in (False, True):
            with self.subTest(terminated=terminated):
                self.start("old")
                before = self.entry()
                with patch.object(sessions, "_is_pid_alive", return_value=False), \
                        patch.object(sessions, "_pgid_alive", return_value=True, create=True) as group_alive, \
                        patch.object(sessions, "_terminate_pid_group", return_value=terminated) as kill:
                    result = sessions.stop_session(self.cwd, "1")
                group_alive.assert_called_once_with(101)
                kill.assert_called_once_with(101, grace_sec=2.0)
                self.assertEqual(result["ok"], terminated)
                self.assertEqual(result["terminated"], terminated)
                self.assertTrue(result["wasRunning"])
                if terminated:
                    self.assertEqual(self.entry()["status"], "stopped")
                    self.assertIsNone(self.entry()["pid"])
                else:
                    self.assertEqual(self.entry(), before)

    def test_delete_cli_preserves_running_record_without_valid_pid(self):
        for pid in (None, 0, -1, "101", True):
            with self.subTest(pid=pid):
                sessions.clear_sessions(self.cwd)
                self.start("pending", pid=pid)
                before = self.entry()
                stdout = io.StringIO()
                with patch.object(cli, "_is_pid_alive") as alive, \
                        patch.object(cli, "_pgid_alive") as group_alive, \
                        patch.object(cli, "_terminate_pid_group") as kill, \
                        redirect_stdout(stdout), self.assertRaises(SystemExit) as exit_result:
                    cli.main(["rm", "1", "--cwd", self.cwd, "--json"])
                self.assertEqual(exit_result.exception.code, 1)
                self.assertFalse(json.loads(stdout.getvalue())["terminated"])
                self.assertEqual(self.entry(), before)
                alive.assert_not_called()
                group_alive.assert_not_called()
                kill.assert_not_called()

    def test_delete_cli_checks_surviving_process_group_after_leader_exit(self):
        for terminated in (False, True):
            with self.subTest(terminated=terminated):
                self.start("old")
                before = self.entry()
                stdout = io.StringIO()
                with patch.object(cli, "_is_pid_alive", return_value=False), \
                        patch.object(cli, "_pgid_alive", return_value=True) as group_alive, \
                        patch.object(cli, "_terminate_pid_group", return_value=terminated) as kill, \
                        redirect_stdout(stdout), self.assertRaises(SystemExit) as exit_result:
                    cli.main(["sessions", "delete", "1", "--cwd", self.cwd, "--json"])
                group_alive.assert_called_once_with(101)
                kill.assert_called_once_with(101, grace_sec=2.0)
                self.assertEqual(exit_result.exception.code, 0 if terminated else 1)
                self.assertEqual(json.loads(stdout.getvalue())["ok"], terminated)
                if terminated:
                    self.assertEqual(sessions.load_registry(self.cwd)["sessions"], [])
                else:
                    self.assertEqual(self.entry(), before)

    def test_stop_resume_failure_is_failed_in_new_round(self):
        self.start("old")
        self.assertTrue(self.stop()["ok"])
        self.assertTrue(self.entry()["stop_requested"])
        self.start("new", pid=202)
        self.assertFalse(self.entry()["stop_requested"])
        sessions.finalize_session(self.cwd, self.sid, "new", "fake", status="failed",
                                  existing_id=1, run_token="new")
        self.assertEqual(self.entry()["status"], "failed")
        self.assertIsNone(self.entry()["pid"])

    def test_delete_cli_preserves_round_resumed_during_termination(self):
        self.start("old")
        def terminate(pid, grace_sec):
            self.start("new", pid=202)
            self.new_round = self.entry()
            return True
        stdout = io.StringIO()
        with patch.object(cli, "_is_pid_alive", return_value=True), \
                patch.object(cli, "_terminate_pid_group", side_effect=terminate), \
                redirect_stdout(stdout), self.assertRaises(SystemExit) as result:
            cli.main(["rm", "1", "--cwd", self.cwd, "--json"])
        self.assertEqual(result.exception.code, 1)
        self.assertFalse(json.loads(stdout.getvalue())["ok"])
        self.assertEqual(self.entry(), self.new_round)

    def test_resume_during_termination_preserves_new_round(self):
        self.start("old")
        def terminate(pid, grace_sec):
            self.assertEqual(pid, 101)
            # Termination has killed the old owner before a new caller claims it.
            with patch.object(sessions, "_is_pid_alive", return_value=False):
                self.start("new", pid=202)
            self.new_round = self.entry()
            return True
        with patch.object(sessions, "_is_pid_alive", return_value=True), \
                patch.object(sessions, "_terminate_pid_group", side_effect=terminate):
            result = sessions.stop_session(self.cwd, "1")
        self.assertFalse(result["ok"])
        self.assertTrue(result["terminated"])
        self.assertEqual(self.entry(), self.new_round)

    def test_same_round_worker_finalizing_during_stop_is_stopped(self):
        self.start("old")
        def terminate(pid, grace_sec):
            sessions.finalize_session(self.cwd, self.sid, "task", "fake", status="failed",
                                      existing_id=1, run_token="old")
            return True
        with patch.object(sessions, "_is_pid_alive", return_value=True), \
                patch.object(sessions, "_terminate_pid_group", side_effect=terminate):
            self.assertTrue(sessions.stop_session(self.cwd, "1")["ok"])
        self.assertEqual(self.entry()["status"], "stopped")

    def test_late_worker_result_and_pid_cannot_overwrite_new_round(self):
        self.start("old")
        self.start("new", pid=202)
        before = self.entry()
        for status in ("completed", "failed", "interrupted"):
            sessions.finalize_session(self.cwd, self.sid, "old", "old-model", status=status,
                                      existing_id=1, custom_title="old title", run_token="old")
            self.assertEqual(self.entry(), before)
        sessions.update_session_pid(self.cwd, 1, 101, run_token="old")
        self.assertEqual(self.entry(), before)

    def test_late_result_cannot_recreate_deleted_round(self):
        self.start("old")
        self.assertTrue(sessions.delete_session(self.cwd, "1"))
        sessions.finalize_session(self.cwd, self.sid, "old", "fake", status="failed",
                                  existing_id=1, run_token="old")
        self.assertEqual(sessions.load_registry(self.cwd)["sessions"], [])

    def test_legacy_call_signatures_still_work(self):
        numeric_id, title = sessions.register_running_session(self.cwd, self.sid, "task", "fake")
        self.assertEqual(numeric_id, 1)
        self.assertTrue(self.entry()["run_token"])
        sessions.update_session_pid(self.cwd, numeric_id, 101)
        sessions.finalize_session(self.cwd, self.sid, "task", "fake", existing_id=numeric_id)
        self.assertEqual(self.entry()["status"], "completed")

    def test_cli_binds_pid_and_all_finalize_paths_to_original_round(self):
        for exit_path in ("result", "launch_error", "unexpected_error"):
            with self.subTest(exit_path=exit_path):
                sessions.clear_sessions(self.cwd)
                self.seed_legacy_running()
                def run_fake(cmd, cwd, timeout, on_line, on_start):
                    old_token = self.entry()["run_token"]
                    on_start(101)
                    self.assertEqual(self.entry()["pid"], 101)
                    self.assertTrue(self.stop()["ok"])
                    self.start("replacement", pid=202)
                    self.assertNotEqual(old_token, self.entry()["run_token"])
                    self.new_round = self.entry()
                    on_start(303)  # An old worker's delayed PID notification.
                    self.assertEqual(self.entry(), self.new_round)
                    if exit_path == "launch_error":
                        raise FileNotFoundError("fake launch failed")
                    if exit_path == "unexpected_error":
                        raise RuntimeError("fake interruption")
                    return 1, json.dumps({"type": "result", "session_id": self.sid,
                                          "is_error": True, "result": "fake failure"}), ""
                with patch.object(cli, "load_config", return_value={}), \
                        patch.object(cli, "resolve_effective_route", return_value=("native", None, "fake", None, "test")), \
                        patch.object(cli, "build_command", return_value=["never-executed"]), \
                        patch.object(cli, "get_git_head", return_value=None), \
                        patch.object(cli, "recover_session_telemetry", return_value={}), \
                        patch.object(cli, "run_subprocess_streaming", side_effect=run_fake):
                    if exit_path == "unexpected_error":
                        with self.assertRaisesRegex(RuntimeError, "fake interruption"):
                            cli.execute_subagent("task", cwd=self.cwd, resume="1", quiet=True, json_output=True)
                    else:
                        code, _ = cli.execute_subagent("task", cwd=self.cwd, resume="1", quiet=True, json_output=True)
                        self.assertEqual(code, 1)
                self.assertEqual(self.entry(), self.new_round)


if __name__ == "__main__":
    unittest.main()
