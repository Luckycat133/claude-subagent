"""Atomic resume admission, using disposable state and no real agent calls."""
import json
import os
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from support import SessionSandboxTestCase  # noqa: E402

from claude_subagent import cli, sessions  # noqa: E402


class SessionAdmissionTests(SessionSandboxTestCase):
    def start(self, token, pid=None):
        return sessions.register_running_session(
            self.cwd, self.sid, "task", "fake", pid=pid, run_token=token,
        )

    def test_live_leader_or_surviving_group_keeps_original_owner(self):
        for leader, group in ((True, False), (False, True)):
            with self.subTest(leader=leader, group=group):
                self.reset_registry()
                self.start("first", 101)
                before = self.entry()
                with patch.object(sessions, "_is_pid_alive", return_value=leader), \
                        patch.object(sessions, "_pgid_alive", return_value=group), \
                        self.assertRaises(sessions.SessionBusyError):
                    self.start("second", 202)
                self.assertEqual(self.entry(), before)

    def test_starting_or_invalid_pid_cannot_be_reclaimed(self):
        for pid in (None, 0, -1, "101", True):
            with self.subTest(pid=pid):
                self.reset_registry()
                self.start("first", pid)
                before = self.entry()
                with patch.object(sessions, "_is_pid_alive") as leader, \
                        patch.object(sessions, "_pgid_alive") as group, \
                        self.assertRaises(sessions.SessionBusyError):
                    self.start("second", 202)
                self.assertEqual(self.entry(), before)
                leader.assert_not_called()
                group.assert_not_called()

    def test_confirmed_dead_round_can_be_resumed(self):
        self.start("first", 101)
        with patch.object(sessions, "_is_pid_alive", return_value=False), \
                patch.object(sessions, "_pgid_alive", return_value=False):
            self.start("second", 202)
        self.assertEqual(self.entry()["run_token"], "second")
        self.assertEqual(self.entry()["pid"], 202)
        self.assertEqual(self.entry()["turns"], 2)

    def test_terminal_round_can_be_resumed_without_host_liveness_lookup(self):
        self.start("first", 101)
        sessions.finalize_session(self.cwd, self.sid, "task", "fake", run_token="first")
        with patch.object(sessions, "_is_pid_alive") as leader, \
                patch.object(sessions, "_pgid_alive") as group:
            self.start("second", 202)
        leader.assert_not_called()
        group.assert_not_called()
        self.assertEqual(self.entry()["run_token"], "second")

    @unittest.skipIf(
        sessions._file_lock.__module__ != "claude_subagent.file_storage" or os.name == "nt",
        "POSIX registry locking",
    )
    def test_concurrent_claims_admit_only_one_starting_round(self):
        barrier = threading.Barrier(8)

        def claim(index):
            barrier.wait()
            try:
                self.start(str(index))
                return str(index)
            except sessions.SessionBusyError:
                return None

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(claim, range(8)))
        winners = [result for result in results if result is not None]
        self.assertEqual(len(winners), 1)
        self.assertEqual(self.entry()["run_token"], winners[0])
        self.assertEqual(self.entry()["turns"], 1)

    def test_cli_resume_and_continue_fail_before_launch(self):
        for options in ({"resume": "1"}, {"continue_session": True}):
            with self.subTest(options=options):
                self.reset_registry()
                self.start("first")
                before = self.entry()
                with ExitStack() as stack:
                    stack.enter_context(patch.object(cli, "load_config", return_value={}))
                    stack.enter_context(
                        patch.object(
                            cli, "resolve_effective_route", return_value=("native", None, "fake", None, "test")
                        )
                    )
                    stack.enter_context(patch.object(cli, "build_command", return_value=["never-executed"]))
                    stack.enter_context(patch.object(cli, "get_git_head", return_value=None))
                    launch = stack.enter_context(patch.object(cli, "run_subprocess_streaming"))
                    code, output = cli.execute_subagent("task", cwd=self.cwd, quiet=True, json_output=True, **options)
                self.assertEqual(code, 1)
                self.assertFalse(json.loads(output)["ok"])
                self.assertIn("active or unconfirmed round", json.loads(output)["error"])
                launch.assert_not_called()
                self.assertEqual(self.entry(), before)

    def test_prune_stale_sessions_reconciles_dead_and_preserves_live(self):
        sessions.register_running_session(self.cwd, "dead-sid", "dead", "fake", pid=999991)
        sessions.register_running_session(self.cwd, "live-sid", "live", "fake", pid=999992)
        with patch.object(sessions, "_is_pid_alive", side_effect=lambda p: p == 999992), \
                patch.object(sessions, "_pgid_alive", side_effect=lambda p: p == 999992):
            counts = sessions.prune_stale_sessions(self.cwd)
        self.assertEqual(counts["checked"], 2)
        self.assertEqual(counts["pruned"], 1)
        self.assertEqual(counts["live"], 1)
        rows = sessions.load_registry(self.cwd)["sessions"]
        by_sid = {r["session_id"]: r for r in rows}
        self.assertEqual(by_sid["dead-sid"]["status"], "interrupted")
        self.assertIsNone(by_sid["dead-sid"]["pid"])
        self.assertEqual(by_sid["live-sid"]["status"], "running")


if __name__ == "__main__":
    unittest.main()
