"""Tests for v0.8.0 team diff/merge, bare -w naming, and terminal UI helpers."""
from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from claude_subagent import teams, terminal_ui
from claude_subagent.team_merge import collect_team_diffs, merge_team_members
from claude_subagent.team_store import get_team_dir, read_board_messages


def _git(cwd: str, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _run_team(argv: list[str]) -> tuple[int, str, str]:
    out_buf, err_buf = io.StringIO(), io.StringIO()
    with redirect_stdout(out_buf), redirect_stderr(err_buf):
        rc = teams.handle_team(argv)
    return rc, out_buf.getvalue(), err_buf.getvalue()


class TestTerminalUI(unittest.TestCase):
    def test_no_color_disables_ansi(self):
        class FakeTTY(io.StringIO):
            def isatty(self) -> bool:
                return True

        with mock.patch.dict(os.environ, {"NO_COLOR": "1", "FORCE_COLOR": "1"}, clear=False):
            self.assertFalse(terminal_ui.use_color(FakeTTY()))
            self.assertEqual(terminal_ui.ok("CLEAN"), "CLEAN")

    def test_non_tty_disables_ansi(self):
        fake_pipe = io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=False), mock.patch("sys.stdout", fake_pipe):
            os.environ.pop("NO_COLOR", None)
            os.environ.pop("FORCE_COLOR", None)
            self.assertFalse(terminal_ui.use_color(fake_pipe))
            self.assertEqual(terminal_ui.err("FAIL"), "FAIL")

    def test_force_color_enables_ansi(self):
        with mock.patch.dict(os.environ, {"FORCE_COLOR": "1"}, clear=False):
            os.environ.pop("NO_COLOR", None)
            self.assertTrue(terminal_ui.use_color(io.StringIO()))
            styled = terminal_ui.ok("OK")
            self.assertIn("\033[32m", styled)
            self.assertIn("\033[0m", styled)


class TestTeamDiffAndMerge(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.td = self._tmp.name
        self.cfg_path = os.path.join(self.td, "config", "config.json")
        self.state_dir = os.path.join(self.td, "state")
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "CLAUDE_SUBAGENT_CONFIG": self.cfg_path,
                "XDG_STATE_HOME": self.state_dir,
            },
            clear=False,
        )
        self._env_patch.start()

    def tearDown(self):
        self._env_patch.stop()
        self._tmp.cleanup()

    def _init_repo(self, name: str = "repo") -> str:
        repo = os.path.join(self.td, name)
        os.makedirs(repo, exist_ok=True)
        _git(repo, "init", "-b", "main")
        _git(repo, "config", "user.email", "test@example.com")
        _git(repo, "config", "user.name", "Test User")
        with open(os.path.join(repo, "app.py"), "w", encoding="utf-8") as f:
            f.write("def main():\n    return 'base'\n")
        _git(repo, "add", "app.py")
        _git(repo, "commit", "-m", "initial")
        return repo

    def test_bare_worktree_auto_naming_and_clean_check_text(self):
        repo = self._init_repo("repo-auto")
        rc, _, _ = _run_team(["init", "alpha", "-C", repo])
        self.assertEqual(rc, 0)

        # Plain-text CLEAN check must not crash (regression test against local `ok` shadowing)
        rc_chk, out_chk, _ = _run_team(["check", "alpha", "-C", repo])
        self.assertEqual(rc_chk, 0)
        self.assertIn("CLEAN", out_chk)

        # Bare `-w` auto-names worktree to `<team>-<member>`
        with mock.patch("claude_subagent.cli.execute_subagent") as mock_exec:
            mock_exec.return_value = (0, json.dumps({"ok": True, "worktree": "alpha-worker1"}))
            rc_sp, out_sp, _ = _run_team(["spawn", "alpha", "worker1", "do work", "-C", repo, "-w", "--dry-run", "--json"])
            self.assertEqual(rc_sp, 0)
            self.assertEqual(mock_exec.call_args.kwargs["worktree"], "alpha-worker1")
            data = json.loads(out_sp)
            self.assertEqual(data["plan"]["worktree"], "alpha-worker1")

    def test_diff_and_merge_strategies_cleanup_and_gates(self):
        repo = self._init_repo("repo-merge")
        # Place worktrees inside `<repo>/.claude/worktrees/` (matching real Claude Code `-w` layout)
        wt_a = os.path.join(repo, ".claude", "worktrees", "demo-a")
        wt_b = os.path.join(repo, ".claude", "worktrees", "demo-b")
        os.makedirs(os.path.dirname(wt_a), exist_ok=True)
        _git(repo, "worktree", "add", "-b", "team-a", wt_a)
        _git(repo, "worktree", "add", "-b", "team-b", wt_b)
        _git(repo, "worktree", "lock", wt_a)

        with open(os.path.join(wt_a, "feat_a.py"), "w", encoding="utf-8") as f:
            f.write("A = 1\n")
        _git(wt_a, "add", "feat_a.py")
        _git(wt_a, "commit", "-m", "feat a")
        with open(os.path.join(wt_a, "notes.txt"), "w", encoding="utf-8") as f:
            f.write("untracked note\n")

        with open(os.path.join(wt_b, "feat_b.py"), "w", encoding="utf-8") as f:
            f.write("B = 2\n")
        _git(wt_b, "add", "feat_b.py")
        _git(wt_b, "commit", "-m", "feat b")

        rc, _, _ = _run_team(["init", "demo", "-C", repo, "--protect", "pyproject.toml"])
        self.assertEqual(rc, 0)
        tdir = get_team_dir(repo, "demo")
        tpath = os.path.join(tdir, "team.json")
        with open(tpath, "r", encoding="utf-8") as f:
            team = json.load(f)
        team["members"] = {
            "a": {
                "name": "a",
                "status": "done",
                "owns": ["feat_a.py"],
                "worktreePath": wt_a,
                "worktreeBranch": "team-a",
                "changedFiles": ["feat_a.py", "notes.txt"],
            },
            "b": {
                "name": "b",
                "status": "done",
                "owns": ["feat_b.py"],
                "worktreePath": wt_b,
                "worktreeBranch": "team-b",
                "changedFiles": ["feat_b.py"],
            },
        }
        with open(tpath, "w", encoding="utf-8") as f:
            json.dump(team, f)

        # Diff with untracked preview and --stat
        diff_res = collect_team_diffs(team, "a", stat_only=False)
        self.assertTrue(diff_res["ok"])
        self.assertIn("notes.txt", diff_res["members"][0]["untrackedFiles"])
        self.assertIn("+++ b/notes.txt", diff_res["members"][0]["diff"])

        rc_df, out_df, _ = _run_team(["diff", "demo", "--stat", "-C", repo])
        self.assertEqual(rc_df, 0)
        self.assertIn("notes.txt", out_df)

        # Contract violation gate blocks merge (a owns only feat_a.py, but touched notes.txt)
        ok_gate, gate_payload = merge_team_members(team, tdir, strategy="merge")
        self.assertFalse(ok_gate)
        self.assertIn("audit", gate_payload)

        # Update owns to allow notes.txt; dirty member worktree still blocks merge
        team["members"]["a"]["owns"] = ["feat_a.py", "notes.txt"]
        ok_dirty, dirty_payload = merge_team_members(team, tdir, strategy="merge")
        self.assertFalse(ok_dirty)
        self.assertIn("dirtyMembers", dirty_payload)

        # Commit untracked file in wt_a so both worktrees are clean
        _git(wt_a, "add", "notes.txt")
        _git(wt_a, "commit", "-m", "notes")

        # Running member blocks merge
        team["members"]["b"]["status"] = "running"
        ok_run, _ = merge_team_members(team, tdir, strategy="merge")
        self.assertFalse(ok_run)
        team["members"]["b"]["status"] = "done"

        # Dry-run clean
        ok_d, dry_payload = merge_team_members(team, tdir, strategy="merge", dry_run=True)
        self.assertTrue(ok_d)
        self.assertTrue(dry_payload["dryRun"])
        self.assertTrue(all(r["canMerge"] for r in dry_payload["results"]))

        # Save updated team and run CLI `team merge --cleanup`
        with open(tpath, "w", encoding="utf-8") as f:
            json.dump(team, f)
        rc_m, out_m, _ = _run_team(["merge", "demo", "--cleanup", "-C", repo, "--json"])
        self.assertEqual(rc_m, 0)
        merge_payload = json.loads(out_m)
        self.assertEqual(len(merge_payload["results"]), 2)
        self.assertFalse(os.path.exists(wt_a))
        self.assertFalse(os.path.exists(wt_b))
        self.assertTrue(os.path.isfile(os.path.join(repo, "feat_a.py")))
        self.assertTrue(os.path.isfile(os.path.join(repo, "feat_b.py")))

        # Check persisted metadata & board post
        with open(tpath, "r", encoding="utf-8") as f:
            team_after = json.load(f)
        self.assertTrue(team_after["members"]["a"]["merged"])
        self.assertTrue(team_after["members"]["b"]["merged"])
        msgs, _ = read_board_messages(tdir, limit=10)
        self.assertTrue(any("Merged @a" in m["text"] for m in msgs))

        # Closed team still supports read-only diff and --dry-run, but refuses real merge
        rc_cl, _, _ = _run_team(["close", "demo", "-C", repo])
        self.assertEqual(rc_cl, 0)
        rc_df2, out_df2, _ = _run_team(["diff", "demo", "-C", repo, "--json"])
        self.assertEqual(rc_df2, 0)
        self.assertTrue(json.loads(out_df2)["ok"])
        rc_m_closed, _, _ = _run_team(["merge", "demo", "-C", repo, "--json"])
        self.assertNotEqual(rc_m_closed, 0)

    def test_rejects_flag_like_branch_ref_and_ff_only_dry_run_divergence(self):
        repo = self._init_repo("repo-safety")
        rc, _, _ = _run_team(["init", "safe", "-C", repo])
        self.assertEqual(rc, 0)
        tdir = get_team_dir(repo, "safe")

        bad_team = {
            "name": "safe",
            "slug": "safe",
            "cwd": repo,
            "baseHead": _git(repo, "rev-parse", "HEAD"),
            "protectedPaths": [],
            "status": "active",
            "members": {
                "bad": {"name": "bad", "status": "done", "owns": [], "worktreeBranch": "--all", "changedFiles": []},
            },
        }
        ok_bad, bad_payload = merge_team_members(bad_team, tdir, strategy="merge", skip_check=True)
        self.assertFalse(ok_bad)
        self.assertIn("Invalid branch ref", bad_payload["error"])

        # Diverged branch fails --strategy ff-only --dry-run even without content conflicts
        wt_d = os.path.join(self.td, "wt-div")
        _git(repo, "worktree", "add", "-b", "team-div", wt_d)
        with open(os.path.join(wt_d, "side.py"), "w", encoding="utf-8") as f:
            f.write("SIDE = 1\n")
        _git(wt_d, "add", "side.py")
        _git(wt_d, "commit", "-m", "side")
        with open(os.path.join(repo, "main_extra.py"), "w", encoding="utf-8") as f:
            f.write("MAIN = 1\n")
        _git(repo, "add", "main_extra.py")
        _git(repo, "commit", "-m", "main diverge")

        div_team = {
            "name": "safe",
            "slug": "safe",
            "cwd": repo,
            "baseHead": _git(repo, "rev-parse", "HEAD"),
            "protectedPaths": [],
            "status": "active",
            "members": {
                "d": {"name": "d", "status": "done", "owns": ["side.py"], "worktreePath": wt_d, "worktreeBranch": "team-div", "changedFiles": ["side.py"]},
            },
        }
        ok_ff_dry, ff_dry = merge_team_members(div_team, tdir, strategy="ff-only", dry_run=True, skip_check=True)
        self.assertFalse(ok_ff_dry)
        self.assertFalse(ff_dry["results"][0]["canMerge"])
        self.assertIn("fast-forward", ff_dry["results"][0]["note"])

    def test_dirty_coordinator_dry_run_conflict_and_abort(self):
        repo = self._init_repo("repo-conflict")
        wt_c = os.path.join(self.td, "wt-c")
        _git(repo, "worktree", "add", "-b", "team-c", wt_c)
        with open(os.path.join(wt_c, "app.py"), "w", encoding="utf-8") as f:
            f.write("def main():\n    return 'branch-c'\n")
        _git(wt_c, "add", "app.py")
        _git(wt_c, "commit", "-m", "branch c")

        with open(os.path.join(repo, "app.py"), "w", encoding="utf-8") as f:
            f.write("def main():\n    return 'main-conflict'\n")
        _git(repo, "add", "app.py")
        _git(repo, "commit", "-m", "main conflict")

        rc, _, _ = _run_team(["init", "conflict", "-C", repo])
        self.assertEqual(rc, 0)
        tdir = get_team_dir(repo, "conflict")
        team = {
            "name": "conflict",
            "slug": "conflict",
            "cwd": repo,
            "baseHead": _git(repo, "rev-parse", "HEAD"),
            "protectedPaths": [],
            "status": "active",
            "members": {
                "c": {
                    "name": "c",
                    "status": "done",
                    "owns": ["app.py"],
                    "worktreePath": wt_c,
                    "worktreeBranch": "team-c",
                    "changedFiles": ["app.py"],
                },
            },
        }

        # Dry-run catches conflict with clean filename (NOT a 40-char git OID)
        ok_dry, dry_payload = merge_team_members(team, tdir, strategy="merge", dry_run=True, skip_check=True)
        self.assertFalse(ok_dry)
        self.assertEqual(dry_payload["results"][0]["conflicts"], ["app.py"])

        # Real merge aborts cleanly and leaves HEAD + working tree intact
        head_before = _git(repo, "rev-parse", "HEAD")
        ok_m, payload = merge_team_members(team, tdir, strategy="merge", skip_check=True)
        self.assertFalse(ok_m)
        self.assertEqual(payload.get("failedMember"), "c")
        self.assertEqual(payload.get("conflicts"), ["app.py"])
        self.assertEqual(_git(repo, "rev-parse", "HEAD"), head_before)
        self.assertEqual(_git(repo, "status", "--porcelain"), "")

        # Dirty coordinator refusal
        with open(os.path.join(repo, "dirty.txt"), "w", encoding="utf-8") as f:
            f.write("dirty\n")
        ok_m2, payload2 = merge_team_members(team, tdir, strategy="merge", skip_check=True)
        self.assertFalse(ok_m2)
        self.assertIn("dirtyFiles", payload2)

    def test_squash_idempotency_and_ff_only_strategies(self):
        repo = self._init_repo("repo-sq")
        wt_s = os.path.join(self.td, "wt-s")
        _git(repo, "worktree", "add", "-b", "team-s", wt_s)
        with open(os.path.join(wt_s, "s.py"), "w", encoding="utf-8") as f:
            f.write("S = 1\n")
        _git(wt_s, "add", "s.py")
        _git(wt_s, "commit", "-m", "s1")
        with open(os.path.join(wt_s, "s.py"), "w", encoding="utf-8") as f:
            f.write("S = 2\n")
        _git(wt_s, "commit", "-am", "s2")

        rc, _, _ = _run_team(["init", "sq", "-C", repo])
        self.assertEqual(rc, 0)
        tdir = get_team_dir(repo, "sq")
        team = {
            "name": "sq",
            "slug": "sq",
            "cwd": repo,
            "baseHead": _git(repo, "rev-parse", "HEAD"),
            "protectedPaths": [],
            "status": "active",
            "members": {
                "s": {
                    "name": "s",
                    "status": "done",
                    "owns": ["s.py"],
                    "worktreePath": wt_s,
                    "worktreeBranch": "team-s",
                    "changedFiles": ["s.py"],
                },
            },
        }
        ok_sq, sq_payload = merge_team_members(team, tdir, strategy="squash", skip_check=True)
        self.assertTrue(ok_sq)
        self.assertEqual(sq_payload["results"][0]["action"], "squash")
        self.assertTrue(os.path.isfile(os.path.join(repo, "s.py")))

        # Second squash merge of same branch is idempotent (`already-merged`), not a conflict
        ok_sq2, sq_payload2 = merge_team_members(team, tdir, strategy="squash", cleanup=True, skip_check=True)
        self.assertTrue(ok_sq2)
        self.assertEqual(sq_payload2["results"][0]["action"], "already-merged")
        self.assertFalse(os.path.exists(wt_s))

        # ff-only on fast-forwardable branch + idempotent re-merge
        wt_f = os.path.join(self.td, "wt-f")
        _git(repo, "worktree", "add", "-b", "team-f", wt_f)
        with open(os.path.join(wt_f, "f.py"), "w", encoding="utf-8") as f:
            f.write("F = 1\n")
        _git(wt_f, "add", "f.py")
        _git(wt_f, "commit", "-m", "f1")
        team["members"]["f"] = {
            "name": "f",
            "status": "done",
            "owns": ["f.py"],
            "worktreePath": wt_f,
            "worktreeBranch": "team-f",
            "changedFiles": ["f.py"],
        }
        ok_ff, ff_payload = merge_team_members(team, tdir, "f", strategy="ff-only", skip_check=True)
        self.assertTrue(ok_ff)
        self.assertEqual(ff_payload["results"][0]["action"], "ff-only")

        ok_ff2, ff_payload2 = merge_team_members(team, tdir, "f", strategy="ff-only", cleanup=True, skip_check=True)
        self.assertTrue(ok_ff2)
        self.assertEqual(ff_payload2["results"][0]["action"], "already-merged")
        self.assertFalse(os.path.exists(wt_f))


if __name__ == "__main__":
    unittest.main()
