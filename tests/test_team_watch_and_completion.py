"""Offline tests for team_watch and completion modules."""
from __future__ import annotations

import io
import json
import os
import re
import tempfile
import unittest
from unittest import mock

from claude_subagent.completion import (
    SUPPORTED_SHELLS,
    generate_completion,
    handle_completion,
)
from claude_subagent.team_watch import (
    _extract_latest_activity,
    _format_elapsed,
    _handle_watch_key,
    _visible_len,
    render_watch_frame,
    run_team_watch,
)

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


class _FakeTTYStream(io.StringIO):
    def __init__(self, *, is_tty: bool = True):
        super().__init__()
        self._is_tty = is_tty

    def isatty(self) -> bool:
        return self._is_tty


class TestFormatElapsed(unittest.TestCase):
    def test_missing_or_invalid(self):
        self.assertEqual(_format_elapsed(None, now_ts=1_700_000_000), "-")
        self.assertEqual(_format_elapsed("", now_ts=1_700_000_000), "-")
        self.assertEqual(_format_elapsed("not-a-timestamp", now_ts=1_700_000_000), "-")

    def test_seconds_minutes_hours(self):
        base_iso = "2026-12-26T01:00:00Z"
        from datetime import datetime, timezone

        base_ts = datetime(2026, 12, 26, 1, 0, 0, tzinfo=timezone.utc).timestamp()
        self.assertEqual(_format_elapsed(base_iso, now_ts=base_ts + 12), "12s")
        self.assertEqual(_format_elapsed(base_iso, now_ts=base_ts + 64), "1m04s")
        self.assertEqual(_format_elapsed(base_iso, now_ts=base_ts + 3720), "1h02m")


class TestExtractLatestActivity(unittest.TestCase):
    def test_missing_or_empty(self):
        self.assertEqual(_extract_latest_activity(None), "")
        self.assertEqual(_extract_latest_activity("/nonexistent/path/log.txt"), "")
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "empty.log")
            with open(path, "w", encoding="utf-8") as f:
                f.write("\n   \n")
            self.assertEqual(_extract_latest_activity(path), "")

    def test_strips_prefix_and_truncates(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "worker.log")
            with open(path, "w", encoding="utf-8") as f:
                f.write("[claude-subagent worker]   first line\n")
                f.write("[claude-subagent team/scout]   running   tests   " + ("x" * 100) + "\n")
            out = _extract_latest_activity(path, max_len=30)
            self.assertNotIn("[claude-subagent", out)
            self.assertTrue(out.startswith("running tests"))
            self.assertLessEqual(len(out), 30)


class TestRenderWatchFrame(unittest.TestCase):
    def test_plain_vs_color_and_spinner_ticks(self):
        team = {
            "name": "alpha",
            "status": "active",
            "baseHead": "1234567890abcdef",
            "goal": "ship watch",
            "updatedAt": "2026-12-26T01:00:00Z",
            "members": {
                "scout": {
                    "name": "scout",
                    "status": "running",
                    "worktree": True,
                    "changedFiles": ["a.py"],
                    "merged": False,
                },
                "coder": {
                    "name": "coder",
                    "status": "done",
                    "worktreeBranch": "feat/coder",
                    "changedFiles": ["b.py", "c.py"],
                    "merged": True,
                    "lastReport": "all green",
                },
                "linter": {
                    "name": "linter",
                    "status": "failed",
                    "changedFiles": [],
                },
            },
        }
        msgs = [{"seq": i, "sender": "coord", "text": f"msg {i}"} for i in range(1, 8)]

        plain_0 = render_watch_frame(team, msgs, tick=0, color=False, now_ts=1_798_246_812)
        plain_1 = render_watch_frame(team, msgs, tick=1, color=False, now_ts=1_798_246_812)
        self.assertIsNone(_ANSI_RE.search(plain_0))
        self.assertIn("⠋", plain_0)
        self.assertIn("⠙", plain_1)
        self.assertIn("✓", plain_0)
        self.assertIn("✗", plain_0)
        self.assertIn("worktree-scout", plain_0)
        self.assertIn("merged", plain_0)
        self.assertNotIn("#1 coord:", plain_0)
        self.assertNotIn("#2 coord:", plain_0)
        self.assertIn("#3 coord:", plain_0)
        self.assertIn("#7 coord:", plain_0)

        colored = render_watch_frame(team, msgs, tick=0, color=True, now_ts=1_798_246_812)
        self.assertIsNotNone(_ANSI_RE.search(colored))

    def test_box_header_progress_bar_and_contract_badges(self):
        team = {
            "name": "beta",
            "status": "active",
            "baseHead": "abcdef123456",
            "goal": "ship board",
            "protectedPaths": ["AGENTS.md"],
            "members": {
                "a": {"name": "a", "status": "done"},
                "b": {"name": "b", "status": "running"},
                "c": {"name": "c", "status": "failed"},
            },
        }
        clean_frame = render_watch_frame(
            team,
            [],
            color=False,
            audit_report={"violations": []},
        )
        self.assertIn("╭─", clean_frame)
        self.assertIn("╰─", clean_frame)
        self.assertIn("1/3 done · 1 running · 1 failed", clean_frame)
        self.assertIn("AUDIT: CLEAN", clean_frame)
        self.assertIn("Protected: AGENTS.md", clean_frame)

        viol_frame = render_watch_frame(
            team,
            [],
            color=False,
            audit_report={"violations": [{"member": "b", "rule": "scope"}]},
        )
        self.assertIn("AUDIT: 1 VIOLATION", viol_frame)
        self.assertIsNone(_ANSI_RE.search(viol_frame))

    def test_mention_highlighting_and_inspector_drawer(self):
        team = {
            "name": "gamma",
            "status": "active",
            "members": {
                "backend": {"name": "backend", "role": "api", "status": "running", "owns": ["src/api.py"]},
                "frontend": {"name": "frontend", "role": "ui", "status": "done"},
            },
        }
        msgs = [{"seq": 1, "sender": "coord", "text": "ping @backend about schema"}]
        colored = render_watch_frame(
            team,
            msgs,
            color=True,
            selected_idx=0,
            drawer="logs",
            drawer_lines=["line 1", "line 2"],
            interactive=True,
        )
        self.assertIn("\033[36m@backend\033[0m", colored)
        self.assertIn("▸", colored)
        self.assertIn("Logs: @backend", colored)
        self.assertIn("line 1", colored)
        self.assertIn("j/k select", colored)

        plain = render_watch_frame(
            team,
            msgs,
            color=False,
            selected_idx=1,
            drawer="diff",
            drawer_lines=[" src/ui.py | 4 ++--"],
        )
        self.assertIsNone(_ANSI_RE.search(plain))
        self.assertIn("Diffstat: @frontend", plain)

        check_frame = render_watch_frame(
            team,
            msgs,
            color=False,
            drawer="check",
            drawer_lines=["CLEAN — no contract violations detected."],
        )
        self.assertIn("Contract Audit", check_frame)

    def test_cjk_alignment_and_empty_roster_drawer(self):
        team = {
            "name": "cjk-team",
            "status": "active",
            "baseHead": "abcdef123456",
            "goal": "修复认证模块",
            "members": {},
        }
        msgs = [{"seq": 1, "sender": "coord", "text": "修复认证模块完成 @backend"}]  # noqa: E501
        frame = render_watch_frame(team, msgs, color=False, width=88, drawer="logs", drawer_lines=[])
        self.assertIn("Logs: (no members)", frame)
        for line in frame.splitlines()[:-1]:
            self.assertEqual(_visible_len(line), 88, f"Misaligned line: {line!r}")

    def test_handle_watch_key_transitions(self):
        idx, drawer, refresh, quit_flag = _handle_watch_key("j", selected_idx=0, member_count=3, drawer=None)
        self.assertEqual((idx, drawer, refresh, quit_flag), (1, None, False, False))
        idx, drawer, refresh, quit_flag = _handle_watch_key("k", selected_idx=0, member_count=3, drawer=None)
        self.assertEqual((idx, drawer, refresh, quit_flag), (2, None, False, False))
        idx, drawer, refresh, quit_flag = _handle_watch_key("l", selected_idx=2, member_count=3, drawer=None)
        self.assertEqual((idx, drawer, refresh, quit_flag), (2, "logs", True, False))
        idx, drawer, refresh, quit_flag = _handle_watch_key("l", selected_idx=2, member_count=3, drawer="logs")
        self.assertEqual((idx, drawer, refresh, quit_flag), (2, None, True, False))
        idx, drawer, refresh, quit_flag = _handle_watch_key("d", selected_idx=2, member_count=3, drawer=None)
        self.assertEqual((idx, drawer, refresh, quit_flag), (2, "diff", True, False))
        idx, drawer, refresh, quit_flag = _handle_watch_key("c", selected_idx=2, member_count=3, drawer=None)
        self.assertEqual((idx, drawer, refresh, quit_flag), (2, "check", True, False))
        idx, drawer, refresh, quit_flag = _handle_watch_key("q", selected_idx=2, member_count=3, drawer="check")
        self.assertEqual((idx, drawer, refresh, quit_flag), (2, "check", False, True))


class TestRunTeamWatch(unittest.TestCase):
    def _make_team_dir(self, tmp: str, member_status: str = "done") -> str:
        tdir = os.path.join(tmp, "team-alpha")
        os.makedirs(tdir, exist_ok=True)
        team = {
            "name": "alpha",
            "status": "active",
            "baseHead": "abcdef123456",
            "members": {
                "w1": {
                    "name": "w1",
                    "status": member_status,
                    "changedFiles": [],
                }
            },
        }
        with open(os.path.join(tdir, "team.json"), "w", encoding="utf-8") as f:
            json.dump(team, f)
        return tdir

    def test_missing_team_returns_1(self):
        buf = io.StringIO()
        rc = run_team_watch("/nonexistent/team/dir", once=True, stream=buf)
        self.assertEqual(rc, 1)

    def test_once_and_non_tty(self):
        with tempfile.TemporaryDirectory() as tmp:
            tdir = self._make_team_dir(tmp, member_status="running")
            buf = _FakeTTYStream(is_tty=False)
            rc = run_team_watch(tdir, once=True, stream=buf)
            self.assertEqual(rc, 0)
            self.assertIn("alpha", buf.getvalue())

    def test_tty_auto_exit_and_cursor_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            tdir = self._make_team_dir(tmp, member_status="done")
            buf = _FakeTTYStream(is_tty=True)
            with mock.patch.dict(os.environ, {"TERM": "xterm-256color"}, clear=False):
                rc = run_team_watch(tdir, interval=0.1, stream=buf)
            self.assertEqual(rc, 0)
            out = buf.getvalue()
            self.assertIn("\033[?25l", out)
            self.assertIn("\033[?25h", out)
            self.assertIn("\033[H\033[J", out)

    def test_tty_keyboard_interrupt_restores_cursor(self):
        with tempfile.TemporaryDirectory() as tmp:
            tdir = self._make_team_dir(tmp, member_status="running")
            buf = _FakeTTYStream(is_tty=True)
            with (
                mock.patch.dict(os.environ, {"TERM": "xterm-256color"}, clear=False),
                mock.patch("claude_subagent.team_watch.time.sleep", side_effect=KeyboardInterrupt),
            ):
                rc = run_team_watch(tdir, interval=0.1, keep_open=True, stream=buf)
            self.assertEqual(rc, 0)
            self.assertIn("\033[?25h", buf.getvalue())

    def test_tty_timeout_returns_1(self):
        with tempfile.TemporaryDirectory() as tmp:
            tdir = self._make_team_dir(tmp, member_status="running")
            buf = _FakeTTYStream(is_tty=True)
            with mock.patch.dict(os.environ, {"TERM": "xterm-256color"}, clear=False):
                rc = run_team_watch(tdir, interval=0.1, keep_open=True, timeout=0.05, stream=buf)
            self.assertEqual(rc, 1)
            self.assertIn("\033[?25h", buf.getvalue())

    def test_dumb_terminal_emits_no_cursor_escapes_and_shows_settled_footer(self):
        with tempfile.TemporaryDirectory() as tmp:
            tdir = self._make_team_dir(tmp, member_status="done")
            buf = _FakeTTYStream(is_tty=True)
            with mock.patch.dict(os.environ, {"TERM": "dumb", "NO_COLOR": "1"}, clear=False):
                rc = run_team_watch(tdir, stream=buf)
            out = buf.getvalue()
            self.assertEqual(rc, 0)
            self.assertNotIn("\033[?25l", out)
            self.assertNotIn("\033[H", out)
            self.assertIn("All members settled.", out)


class TestCompletion(unittest.TestCase):
    def test_supported_shells_and_scripts(self):
        self.assertEqual(SUPPORTED_SHELLS, ("bash", "zsh", "fish"))
        top_cmds = (
            "run", "team", "tui", "webui", "dashboard", "send", "reply", "followup", "resume", "fork", "ps",
            "list", "show", "stop", "rm", "close", "clear", "sessions", "models",
            "doctor", "setup", "config", "completion",
        )
        team_subs = (
            "init", "up", "spawn", "send", "watch", "status", "logs", "board",
            "post", "wait", "check", "diff", "merge", "stop", "close", "list",
        )
        for shell in SUPPORTED_SHELLS:
            script = generate_completion(shell)
            for cmd in top_cmds:
                self.assertIn(cmd, script, f"{cmd} missing from {shell}")
            for sub in team_subs:
                self.assertIn(sub, script, f"team {sub} missing from {shell}")
            self.assertNotIn(" ui ", f" {script} ")

    def test_invalid_shell_raises(self):
        with self.assertRaises(ValueError):
            generate_completion("powershell")

    def test_handle_completion_cli(self):
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            rc = handle_completion(["bash"])
        self.assertEqual(rc, 0)
        self.assertIn("claude-subagent", buf.getvalue())


class TestZeroArgTeamWatch(unittest.TestCase):
    def test_zero_arg_watch_auto_selects_active_and_handles_empty(self):
        from claude_subagent.teams import handle_team

        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "repo")
            os.makedirs(repo)
            cfg_dir = os.path.join(tmp, "cfg")
            state_dir = os.path.join(tmp, "state")
            env_patch = {
                "CLAUDE_SUBAGENT_CONFIG": os.path.join(cfg_dir, "config.json"),
                "XDG_STATE_HOME": state_dir,
            }
            with mock.patch.dict(os.environ, env_patch, clear=False):
                err_buf = io.StringIO()
                with mock.patch("sys.stderr", err_buf):
                    rc = handle_team(["watch", "-C", repo, "--once"])
                self.assertEqual(rc, 1)
                self.assertIn("No active teams found", err_buf.getvalue())
                self.assertIn("claude-subagent webui", err_buf.getvalue())

                self.assertEqual(handle_team(["init", "alpha", "-C", repo, "--goal", "watch me"]), 0)
                out_buf = _FakeTTYStream(is_tty=False)
                with mock.patch("sys.stdout", out_buf):
                    rc = handle_team(["watch", "-C", repo, "--once"])
                self.assertEqual(rc, 0)
                self.assertIn("alpha", out_buf.getvalue())

                from claude_subagent import cli

                tui_buf = _FakeTTYStream(is_tty=False)
                with mock.patch("sys.stdout", tui_buf), self.assertRaises(SystemExit) as ctx:
                    cli.main(["tui", "-C", repo, "--once"])
                self.assertEqual(ctx.exception.code, 0)
                self.assertIn("alpha", tui_buf.getvalue())

    def test_cross_workspace_fallback_watches_active_team(self):
        from claude_subagent import cli
        from claude_subagent.teams import handle_team

        with tempfile.TemporaryDirectory() as tmp:
            empty_repo_a = os.path.join(tmp, "empty_repo_a")
            repo_b = os.path.join(tmp, "repo_b")
            os.makedirs(empty_repo_a)
            os.makedirs(repo_b)
            cfg_dir = os.path.join(tmp, "cfg")
            state_dir = os.path.join(tmp, "state")
            env_patch = {
                "CLAUDE_SUBAGENT_CONFIG": os.path.join(cfg_dir, "config.json"),
                "XDG_STATE_HOME": state_dir,
            }
            with mock.patch.dict(os.environ, env_patch, clear=False):
                self.assertEqual(handle_team(["init", "beta", "-C", repo_b, "--goal", "cross ws"]), 0)
                tui_buf = _FakeTTYStream(is_tty=False)
                with mock.patch("sys.stdout", tui_buf), self.assertRaises(SystemExit) as ctx:
                    cli.main(["tui", "-C", empty_repo_a, "--once"])
                self.assertEqual(ctx.exception.code, 0)
                self.assertIn("beta", tui_buf.getvalue())
