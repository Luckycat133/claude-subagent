"""Offline regressions for round ownership across stop, resume, worker exit, and concurrent races."""
import io
import json
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from support import SessionSandboxTestCase  # noqa: E402

from claude_subagent import cli, sessions  # noqa: E402


class SessionLifecycleTests(SessionSandboxTestCase):
    def setUp(self):
        super().setUp()
        # Fixture PIDs are not host processes. Individual liveness cases
        # override these deterministic defaults.
        for name in ("_is_pid_alive", "_pgid_alive"):
            mocked = patch.object(sessions, name, return_value=False)
            mocked.start()
            self.addCleanup(mocked.stop)

    def entry(self, ref: str = "1"):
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

    def _run_cli_capture(self, argv: list) -> tuple:
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr), self.assertRaises(SystemExit) as exit_result:
            cli.main(argv)
        return exit_result.exception.code, stdout.getvalue(), stderr.getvalue()

    def test_failed_termination_preserves_running_pid_and_no_stop_intent(self):
        self.seed_legacy_running()
        before = self.entry()
        result = self.stop(terminate=False)
        self.assertFalse(result["ok"])
        self.assertFalse(result["terminated"])
        self.assertEqual(self.entry(), before)
        sessions.finalize_session(self.cwd, self.sid, "task", "fake", status="failed", existing_id=1)
        self.assertEqual(self.entry()["status"], "failed")

    def test_delete_cli_keeps_live_session_when_termination_fails(self):
        for command in (["sessions", "delete", "1"], ["rm", "1"], ["--delete-session", "1"]):
            for as_json in (False, True):
                with self.subTest(command=command, as_json=as_json):
                    self.seed_legacy_running()
                    before = self.entry()
                    argv = command + ["--cwd", self.cwd] + (["--json"] if as_json else [])
                    with patch.object(cli, "_is_pid_alive", return_value=True), \
                            patch.object(cli, "_terminate_pid_group", return_value=False) as kill, \
                            patch.object(cli, "delete_session", wraps=sessions.delete_session) as delete:
                        code, out, err = self._run_cli_capture(argv)
                    self.assertEqual(code, 1)
                    kill.assert_called_once_with(101, grace_sec=2.0)
                    delete.assert_not_called()
                    self.assertEqual(self.entry(), before)
                    if as_json:
                        result = json.loads(out)
                        self.assertFalse(result["ok"])
                        self.assertFalse(result["terminated"])
                        self.assertIn("did not terminate", result["error"])
                        self.assertEqual(err, "")
                    else:
                        self.assertEqual(out, "")
                        self.assertIn("did not terminate", err)

    def test_clear_preflights_the_whole_batch_before_sending_signals(self):
        for command in (["clear"], ["sessions", "clear"], ["--clear-sessions"]):
            for pid in (None, 0, -1, True, "101"):
                with self.subTest(command=command, pid=pid):
                    self.reset_registry()
                    self.start("live")
                    sessions.register_running_session(self.cwd, "second", "starting", "fake", pid=pid)
                    before = sessions.load_registry(self.cwd)
                    with patch.object(sessions, "_is_pid_alive", return_value=True), \
                            patch.object(sessions, "_terminate_pid_group") as kill:
                        code, out, err = self._run_cli_capture(command + ["-C", self.cwd, "--json"])
                    self.assertEqual((code, err), (1, ""))
                    result = json.loads(out)
                    self.assertFalse(result["ok"])
                    self.assertEqual(result["removed"], 0)
                    self.assertIn("Session #2", result["error"])
                    kill.assert_not_called()
                    self.assertEqual(sessions.load_registry(self.cwd), before)

    def test_clear_failed_group_teardown_keeps_all_records(self):
        self.seed_legacy_running()
        sessions.record_session(self.cwd, "second", "idle", "fake")
        before = sessions.load_registry(self.cwd)
        with patch.object(sessions, "_pgid_alive", return_value=True), \
                patch.object(sessions, "_terminate_pid_group", return_value=False) as kill:
            code, out, err = self._run_cli_capture(["clear", "-C", self.cwd])
        self.assertEqual((code, out), (1, ""))
        self.assertIn("did not terminate", err)
        kill.assert_called_once_with(101, grace_sec=2.0)
        self.assertEqual(sessions.load_registry(self.cwd), before)

    def test_clear_rechecks_ownership_after_teardown(self):
        for change in ("append", "reuse-id", "resume"):
            with self.subTest(change=change):
                self.reset_registry()
                self.start("old")

                def terminate(pid, grace_sec, change=change):
                    sessions.finalize_session(self.cwd, self.sid, "task", "fake", run_token="old")
                    if change == "reuse-id":
                        sessions.delete_session(self.cwd, "1")
                    if change == "resume":
                        self.start("new", pid=pid)
                    else:
                        sessions.record_session(self.cwd, "second", "other", "fake")
                    self.after = sessions.load_registry(self.cwd)
                    return True

                with patch.object(sessions, "_is_pid_alive", return_value=True), \
                        patch.object(sessions, "_terminate_pid_group", side_effect=terminate):
                    code, out, _ = self._run_cli_capture(["clear", "-C", self.cwd, "--json"])
                self.assertEqual(code, 1)
                self.assertEqual(json.loads(out)["removed"], 0)
                self.assertIn("changed", json.loads(out)["error"])
                self.assertEqual(sessions.load_registry(self.cwd), self.after)

    def test_clear_allows_same_worker_exit_and_ignores_stale_groups(self):
        self.start("old")
        sessions.register_running_session(self.cwd, "second", "stale", "fake", pid=202)
        sessions.record_session(self.cwd, "third", "idle", "fake")

        def terminate(pid, grace_sec):
            sessions.finalize_session(self.cwd, self.sid, "task", "fake", run_token="old")
            return True

        with patch.object(sessions, "_is_pid_alive", side_effect=lambda pid: pid == 101), \
                patch.object(sessions, "_terminate_pid_group", side_effect=terminate) as kill:
            self.assertEqual(sessions.clear_sessions(self.cwd), 3)
            kill.assert_called_once_with(101, grace_sec=2.0)
        self.assertEqual(sessions.load_registry(self.cwd)["sessions"], [])
        self.assertEqual(sessions.clear_sessions(self.cwd), 0)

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
        for command in (["rm", "1"], ["--delete-session", "1"]):
            for pid in (None, 0, -1, "101", True):
                with self.subTest(command=command, pid=pid):
                    self.reset_registry()
                    self.start("pending", pid=pid)
                    before = self.entry()
                    with patch.object(cli, "_is_pid_alive") as alive, \
                            patch.object(cli, "_pgid_alive") as group_alive, \
                            patch.object(cli, "_terminate_pid_group") as kill:
                        code, out, _ = self._run_cli_capture(command + ["--cwd", self.cwd, "--json"])
                    self.assertEqual(code, 1)
                    self.assertFalse(json.loads(out)["terminated"])
                    self.assertEqual(self.entry(), before)
                    alive.assert_not_called()
                    group_alive.assert_not_called()
                    kill.assert_not_called()

    def test_delete_cli_checks_surviving_process_group_after_leader_exit(self):
        for terminated in (False, True):
            with self.subTest(terminated=terminated):
                self.start("old")
                before = self.entry()
                with patch.object(cli, "_is_pid_alive", return_value=False), \
                        patch.object(cli, "_pgid_alive", return_value=True) as group_alive, \
                        patch.object(cli, "_terminate_pid_group", return_value=terminated) as kill:
                    code, out, _ = self._run_cli_capture(["sessions", "delete", "1", "--cwd", self.cwd, "--json"])
                group_alive.assert_called_once_with(101)
                kill.assert_called_once_with(101, grace_sec=2.0)
                self.assertEqual(code, 0 if terminated else 1)
                self.assertEqual(json.loads(out)["ok"], terminated)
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
        sessions.finalize_session(
            self.cwd, self.sid, "new", "fake", status="failed", existing_id=1, run_token="new"
        )
        self.assertEqual(self.entry()["status"], "failed")
        self.assertIsNone(self.entry()["pid"])

    def test_delete_cli_preserves_round_resumed_during_termination(self):
        for command in (["rm", "1"], ["--delete-session", "1"]):
            with self.subTest(command=command):
                self.reset_registry()
                self.start("old")

                def terminate(pid, grace_sec):
                    self.start("new", pid=202)
                    self.new_round = self.entry()
                    return True

                with patch.object(cli, "_is_pid_alive", return_value=True), \
                        patch.object(cli, "_terminate_pid_group", side_effect=terminate):
                    code, out, _ = self._run_cli_capture(command + ["--cwd", self.cwd, "--json"])
                self.assertEqual(code, 1)
                self.assertFalse(json.loads(out)["ok"])
                self.assertEqual(self.entry(), self.new_round)

    def test_resume_during_termination_preserves_new_round(self):
        self.start("old")

        def terminate(pid, grace_sec):
            self.assertEqual(pid, 101)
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
            sessions.finalize_session(
                self.cwd, self.sid, "task", "fake", status="failed", existing_id=1, run_token="old"
            )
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
            sessions.finalize_session(
                self.cwd, self.sid, "old", "old-model", status=status,
                existing_id=1, custom_title="old title", run_token="old",
            )
            self.assertEqual(self.entry(), before)
        sessions.update_session_pid(self.cwd, 1, 101, run_token="old")
        self.assertEqual(self.entry(), before)

    def test_late_result_cannot_recreate_deleted_round(self):
        self.start("old")
        self.assertTrue(sessions.delete_session(self.cwd, "1"))
        sessions.finalize_session(
            self.cwd, self.sid, "old", "fake", status="failed", existing_id=1, run_token="old"
        )
        self.assertEqual(sessions.load_registry(self.cwd)["sessions"], [])

    def test_legacy_call_signatures_still_work(self):
        numeric_id, _ = sessions.register_running_session(self.cwd, self.sid, "task", "fake")
        self.assertEqual(numeric_id, 1)
        self.assertTrue(self.entry()["run_token"])
        sessions.update_session_pid(self.cwd, numeric_id, 101)
        sessions.finalize_session(self.cwd, self.sid, "task", "fake", existing_id=numeric_id)
        self.assertEqual(self.entry()["status"], "completed")

    def test_cli_binds_pid_and_all_finalize_paths_to_original_round(self):
        for exit_path in ("result", "launch_error", "unexpected_error"):
            with self.subTest(exit_path=exit_path):
                self.reset_registry()
                self.seed_legacy_running()

                def run_fake(cmd, cwd, timeout, on_line, on_start, exit_path=exit_path):
                    old_token = self.entry()["run_token"]
                    on_start(101)
                    self.assertEqual(self.entry()["pid"], 101)
                    self.assertTrue(self.stop()["ok"])
                    self.start("replacement", pid=202)
                    self.assertNotEqual(old_token, self.entry()["run_token"])
                    self.new_round = self.entry()
                    on_start(303)  # Old worker's delayed PID notification.
                    self.assertEqual(self.entry(), self.new_round)
                    if exit_path == "launch_error":
                        raise FileNotFoundError("fake launch failed")
                    if exit_path == "unexpected_error":
                        raise RuntimeError("fake interruption")
                    return 1, json.dumps({
                        "type": "result", "session_id": self.sid,
                        "is_error": True, "result": "fake failure",
                    }), ""

                with patch.object(cli, "load_config", return_value={}), \
                        patch.object(
                            cli,
                            "resolve_effective_route",
                            return_value=("native", None, "fake", None, "test"),
                        ), \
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

    def test_keyboard_interrupt_marks_interrupted_and_allows_clean_resume(self):
        def interrupted_stream(cmd, cwd, timeout, on_line, on_start):
            on_start(404)
            on_line(json.dumps({"type": "system", "subtype": "init", "session_id": self.sid, "model": "demo:free"}))
            on_line(json.dumps({
                "type": "assistant",
                "message": {
                    "model": "demo:free",
                    "content": [{"type": "tool_use", "name": "Edit", "input": {"file_path": "app.py"}}],
                },
            }))
            raise KeyboardInterrupt()

        def recovered_stream(cmd, cwd, timeout, on_line, on_start):
            on_start(505)
            return 0, json.dumps({
                "type": "result", "subtype": "success", "is_error": False,
                "duration_ms": 120, "num_turns": 1, "session_id": self.sid, "result": "Resumed cleanly",
            }), ""

        with (
            patch.object(cli, "load_config", return_value={}),
            patch.object(cli, "resolve_effective_route", return_value=("native", None, "demo:free", None, "test")),
            patch.object(cli, "build_command", return_value=["never-executed"]),
            patch.object(cli, "get_git_head", return_value=None),
            patch.object(cli, "run_subprocess_streaming", side_effect=interrupted_stream),
            self.assertRaises(KeyboardInterrupt),
        ):
            cli.execute_subagent("start work", cwd=self.cwd, quiet=True, json_output=True)

        interrupted = self.entry()
        self.assertEqual(interrupted["status"], "interrupted")
        self.assertIsNone(interrupted["pid"])
        self.assertEqual(interrupted["model"], "demo:free")
        self.assertIn("Tool `Edit`: app.py", interrupted["last_activity"])
        first_token = interrupted["run_token"]

        with patch.object(cli, "load_config", return_value={}), \
                patch.object(
                    cli, "resolve_effective_route", return_value=("native", None, "demo:free", None, "test")
                ), \
                patch.object(cli, "build_command", return_value=["never-executed"]), \
                patch.object(cli, "get_git_head", return_value=None), \
                patch.object(cli, "run_subprocess_streaming", side_effect=recovered_stream):
            code, out = cli.execute_subagent("finish work", cwd=self.cwd, resume="1", quiet=True, json_output=True)

        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out)["ok"])
        resumed = self.entry()
        self.assertEqual(resumed["status"], "completed")
        self.assertEqual(resumed["turns"], 2)
        self.assertNotEqual(resumed["run_token"], first_token)

    def test_concurrent_stale_worker_pid_finalize_and_new_round_interleaving(self):
        for round_idx in range(10):
            self.reset_registry()
            old_tok = f"old-{round_idx}"
            new_tok = f"new-{round_idx}"
            self.start(old_tok, pid=101)
            self.assertTrue(self.stop()["ok"])
            self.start(new_tok, pid=None)
            barrier = threading.Barrier(4)

            def stale_pid(barrier=barrier, old_tok=old_tok):
                barrier.wait()
                sessions.update_session_pid(self.cwd, 1, 101, run_token=old_tok)

            def stale_finalize(barrier=barrier, old_tok=old_tok):
                barrier.wait()
                sessions.finalize_session(
                    self.cwd, self.sid, "stale", "stale-m", status="failed", existing_id=1, run_token=old_tok
                )

            def live_pid(barrier=barrier, new_tok=new_tok):
                barrier.wait()
                sessions.update_session_pid(self.cwd, 1, 202, run_token=new_tok)

            def competing_resume(barrier=barrier, round_idx=round_idx):
                barrier.wait()
                try:
                    self.start(f"intruder-{round_idx}", pid=303)
                    return "stole"
                except sessions.SessionBusyError:
                    return "blocked"

            with patch.object(sessions, "_is_pid_alive", side_effect=lambda p: p == 202), \
                    ThreadPoolExecutor(max_workers=4) as pool:
                futs = [pool.submit(fn) for fn in (stale_pid, stale_finalize, live_pid, competing_resume)]
                outcomes = [f.result() for f in futs]

            self.assertEqual(outcomes[3], "blocked")
            cur = self.entry()
            self.assertEqual(cur["run_token"], new_tok)
            self.assertEqual(cur["status"], "running")
            self.assertEqual(cur["pid"], 202)


    def test_aborted_fork_preserves_parent_and_partial_fork_records_branch(self):
        sessions.record_session(self.cwd, self.sid, "parent task", "m1", custom_title="Parent")
        parent_before = self.entry()

        # Case A: fork aborts/times out before emitting any new child session_id
        with patch.object(cli, "load_config", return_value={}), \
                patch.object(cli, "resolve_effective_route", return_value=("native", None, "m1", None, "test")), \
                patch.object(cli, "build_command", return_value=["never-executed"]), \
                patch.object(cli, "get_git_head", return_value=None), \
                patch.object(cli, "recover_session_telemetry", return_value={}), \
                patch.object(cli, "run_subprocess_streaming", return_value=(-1, "", "Timed out")):
            code_a, out_a = cli.execute_subagent(
                "forked attempt", cwd=self.cwd, resume="1", fork_session=True, quiet=True, json_output=True
            )
        self.assertEqual(code_a, 1)
        self.assertIsNone(json.loads(out_a)["session"]["id"])
        self.assertEqual(sessions.load_registry(self.cwd)["sessions"], [parent_before])

        # Case B: fork streams init with new child UUID, then interrupts mid-turn
        fork_sid = "99999999-8888-7777-6666-555555555555"

        def partial_fork_stream(cmd, cwd, timeout, on_line, on_start):
            on_start(606)
            on_line(json.dumps({"type": "system", "subtype": "init", "session_id": fork_sid, "model": "m2"}))
            on_line(json.dumps({
                "type": "assistant",
                "message": {
                    "model": "m2",
                    "content": [{"type": "tool_use", "name": "Bash", "input": {"command": "make test"}}],
                },
            }))
            return -1, "", "Timed out"

        with patch.object(cli, "load_config", return_value={}), \
                patch.object(cli, "resolve_effective_route", return_value=("native", None, "m1", None, "test")), \
                patch.object(cli, "build_command", return_value=["never-executed"]), \
                patch.object(cli, "get_git_head", return_value=None), \
                patch.object(cli, "recover_session_telemetry", return_value={}), \
                patch.object(cli, "run_subprocess_streaming", side_effect=partial_fork_stream):
            code_b, out_b = cli.execute_subagent(
                "forked partial", cwd=self.cwd, resume="1", fork_session=True, quiet=True, json_output=True
            )
        self.assertEqual(code_b, 1)
        data_b = json.loads(out_b)
        self.assertEqual(data_b["session"]["id"], 2)
        self.assertEqual(data_b["session"]["uuid"], fork_sid)
        all_rows = sessions.load_registry(self.cwd)["sessions"]
        self.assertEqual(len(all_rows), 2)
        self.assertEqual(all_rows[0], parent_before)
        self.assertEqual(all_rows[1]["status"], "interrupted")
        self.assertIn("Tool `Bash`: make test", all_rows[1]["last_activity"])

    def test_enrich_session_entry_respects_surviving_process_group(self):
        self.start("grp", pid=101)
        with patch.object(sessions, "_is_pid_alive", return_value=False), \
                patch.object(sessions, "_pgid_alive", return_value=True):
            enriched = sessions.get_sessions_data(self.cwd)[0]
        self.assertEqual(enriched["effective_status"], "running")
        self.assertFalse(enriched["stale_pid"])

    def test_process_control_pid_safety_guards(self):
        from claude_subagent import process_control

        with patch.object(process_control.os, "killpg") as killpg, \
                patch.object(process_control.os, "kill") as kill:
            for bad_pid in (0, 1, -1, True, False, None, "101"):
                self.assertFalse(process_control._try_killpg(bad_pid, 15))
                self.assertFalse(process_control._terminate_pid_group(bad_pid, grace_sec=0.01))
                process_control._signal_pid_group(bad_pid, 15)
            killpg.assert_not_called()
            kill.assert_not_called()

    def test_file_storage_atomic_write_and_permissions(self):
        import os
        import stat

        from claude_subagent import file_storage

        target = os.path.join(self.cwd, "state.json")
        file_storage._write_json_atomic(target, {"ok": True})
        mode = stat.S_IMODE(os.stat(target).st_mode)
        self.assertEqual(mode, 0o600)

        with patch.object(file_storage.os, "replace", side_effect=OSError("boom")), self.assertRaises(OSError):
            file_storage._write_json_atomic(target, {"ok": False})
        leftovers = [f for f in os.listdir(self.cwd) if f.startswith(".tmp_")]
        self.assertEqual(leftovers, [])

    def test_git_inspection_porcelain_z_non_ascii_and_spaces(self):
        import os
        import subprocess

        from claude_subagent import git_inspection

        repo = os.path.join(self.cwd, "repo")
        os.makedirs(repo)
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
        tracked = os.path.join(repo, "README.md")
        with open(tracked, "w", encoding="utf-8") as f:
            f.write("base\n")
        subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)

        cjk_file = os.path.join(repo, "中文 文件名.txt")
        with open(cjk_file, "w", encoding="utf-8") as f:
            f.write("hello\n")
        snap = git_inspection.snapshot_git_state(repo)
        self.assertIsNotNone(snap)
        self.assertIn("中文 文件名.txt", snap)

        subprocess.run(["git", "add", "中文 文件名.txt"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "add cjk"], cwd=repo, check=True)
        subprocess.run(["git", "mv", "中文 文件名.txt", "中文 重命名.txt"], cwd=repo, check=True)

        records = git_inspection._decode_porcelain_z_records(
            subprocess.check_output(["git", "status", "--porcelain=v1", "-z"], cwd=repo)
        )
        self.assertEqual(records, [("R", "中文 文件名.txt -> 中文 重命名.txt", "中文 重命名.txt")])
        summary, files = git_inspection.get_git_changes(repo)
        self.assertIn("1 working-tree file(s) changed", summary)
        self.assertEqual(files, [("R", "中文 文件名.txt -> 中文 重命名.txt")])


if __name__ == "__main__":
    unittest.main()
