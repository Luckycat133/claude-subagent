"""Tests for declarative `team up`, `team merge --auto-commit`, and forced worktree cleanup."""
from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from claude_subagent import teams
from claude_subagent.team_audit import cleanup_clean_worktrees
from claude_subagent.team_merge import merge_team_members
from claude_subagent.team_store import get_team_dir
from claude_subagent.team_up import build_spawn_argv, load_team_spec, run_team_up, validate_team_spec


def _git(cwd: str, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)
    return proc.stdout.strip()


def _run_team(argv: list[str]) -> tuple[int, str, str]:
    out_buf, err_buf = io.StringIO(), io.StringIO()
    with redirect_stdout(out_buf), redirect_stderr(err_buf):
        rc = teams.handle_team(argv)
    return rc, out_buf.getvalue(), err_buf.getvalue()


class TestTeamUpAndAutoCommit(unittest.TestCase):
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
        with open(os.path.join(repo, "pyproject.toml"), "w", encoding="utf-8") as f:
            f.write("[project]\nname='demo'\n")
        with open(os.path.join(repo, "app.py"), "w", encoding="utf-8") as f:
            f.write("VAL = 1\n")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "init")
        return repo

    def test_load_and_validate_spec_sources_and_preflight_errors(self):
        spec_obj = {
            "name": "auth-fix",
            "goal": "Fix 401 & docs",
            "protect": ["pyproject.toml"],
            "members": [
                {"name": "backend", "prompt": "Fix auth", "worktree": True, "owns": ["src/"], "effort": "high"},
                {"name": "docs", "prompt": "Update docs", "worktree": "docs-wt", "owns": "docs/"},
            ],
        }
        # File source
        spec_file = os.path.join(self.td, "team.json")
        with open(spec_file, "w", encoding="utf-8") as f:
            json.dump(spec_obj, f)
        self.assertEqual(load_team_spec(spec_file)["name"], "auth-fix")

        # Inline JSON source
        self.assertEqual(load_team_spec(json.dumps(spec_obj))["name"], "auth-fix")

        # Stdin source
        with mock.patch("sys.stdin", io.StringIO(json.dumps(spec_obj))):
            self.assertEqual(load_team_spec("-")["name"], "auth-fix")

        norm = validate_team_spec(spec_obj)
        self.assertEqual(norm["protect"], ["pyproject.toml"])
        self.assertEqual(len(norm["members"]), 2)
        argv0 = build_spawn_argv("auth-fix", norm["members"][0], "/repo")
        self.assertIn("-w", argv0)
        self.assertIn("--bg", argv0)
        self.assertIn("--effort", argv0)

        # Preflight errors must raise ValueError cleanly
        bad_cases = [
            {"name": "bad name!", "members": [{"name": "a", "prompt": "hi"}]},
            {"name": "ok", "members": []},
            {"name": "ok", "members": [{"name": "a", "prompt": "x"}, {"name": "a", "prompt": "y"}]},
            {"name": "ok", "members": [{"name": "a", "prompt": "   "}]},
            {"name": "ok", "members": [{"name": "a", "prompt": "x", "effort": "turbo"}]},
        ]
        for bad in bad_cases:
            with self.assertRaises(ValueError):
                validate_team_spec(bad)

    def test_run_team_up_preflight_dry_run_and_parallel_fanout(self):
        repo = self._init_repo("repo-up")
        # Invalid spec writes ZERO team state to disk
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc_bad = run_team_up({"name": "no-state", "members": [{"name": "a", "prompt": ""}]}, repo, as_json=True)
        self.assertNotEqual(rc_bad, 0)
        self.assertFalse(os.path.exists(get_team_dir(repo, "no-state")))

        spec = {
            "name": "sprint",
            "goal": "Ship v0.9",
            "protect": ["pyproject.toml"],
            "members": [
                {"name": "backend", "prompt": "Do backend", "worktree": True, "owns": ["src/"]},
                {"name": "reviewer", "prompt": "Audit diff", "readonly": True, "role": "review"},
            ],
        }
        # Dry-run writes zero state and prints structured plan
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc_dry = run_team_up(spec, repo, dry_run=True, as_json=True)
        self.assertEqual(rc_dry, 0)
        plan = json.loads(buf.getvalue())
        self.assertTrue(plan["dryRun"])
        self.assertEqual(plan["members"][0]["worktree"], "sprint-backend")
        self.assertFalse(os.path.exists(get_team_dir(repo, "sprint")))

        # Real fan-out calls init once and spawn --bg for every member
        spawn_calls: list[list[str]] = []

        def _fake_spawn(argv: list[str]) -> int:
            spawn_calls.append(list(argv))
            if "--json" in argv:
                print(json.dumps({"ok": True, "member": argv[1]}))
            return 0

        buf = io.StringIO()
        with mock.patch("claude_subagent.teams._cmd_spawn", side_effect=_fake_spawn), redirect_stdout(buf):
            rc_ok = run_team_up(spec, repo, as_json=True)
        self.assertEqual(rc_ok, 0)
        data = json.loads(buf.getvalue())
        self.assertTrue(data["ok"])
        self.assertEqual(len(spawn_calls), 2)
        self.assertTrue(all("--bg" in argv for argv in spawn_calls))
        self.assertTrue(os.path.isdir(get_team_dir(repo, "sprint")))

    def test_merge_auto_commit_respects_contract_audit_and_dry_run(self):
        repo = self._init_repo("repo-ac")
        wt = os.path.join(repo, ".claude", "worktrees", "ac-backend")
        os.makedirs(os.path.dirname(wt), exist_ok=True)
        _git(repo, "worktree", "add", "-b", "worktree-ac-backend", wt)
        _git(repo, "worktree", "lock", wt)

        # Uncommitted edits + untracked file inside member worktree
        with open(os.path.join(wt, "feature.py"), "w", encoding="utf-8") as f:
            f.write("FEATURE = True\n")
        with open(os.path.join(wt, "pyproject.toml"), "w", encoding="utf-8") as f:
            f.write("[project]\nname='tampered'\n")

        rc_init, _, _ = _run_team(["init", "ac", "-C", repo, "--protect", "pyproject.toml"])
        self.assertEqual(rc_init, 0)
        tdir = get_team_dir(repo, "ac")
        tpath = os.path.join(tdir, "team.json")
        with open(tpath, encoding="utf-8") as f:
            team = json.load(f)
        team["members"] = {
            "backend": {
                "name": "backend",
                "status": "done",
                "owns": ["feature.py"],
                "worktreePath": wt,
                "worktreeBranch": "worktree-ac-backend",
                "changedFiles": ["feature.py", "pyproject.toml"],
            }
        }
        with open(tpath, "w", encoding="utf-8") as f:
            json.dump(team, f)

        # 1. Even with auto_commit=True, contract violation MUST block BEFORE committing anything!
        head_wt_before = _git(wt, "rev-parse", "HEAD")
        ok_bad, bad_payload = merge_team_members(team, tdir, auto_commit=True)
        self.assertFalse(ok_bad)
        self.assertIn("audit", bad_payload)
        self.assertEqual(_git(wt, "rev-parse", "HEAD"), head_wt_before)

        # Revert the protected edit so only owned `feature.py` remains uncommitted
        _git(wt, "checkout", "--", "pyproject.toml")

        # 2. Dry-run with auto_commit=True reports wouldAutoCommit=True and alreadyMerged=False without mutating worktree
        ok_dry, dry_payload = merge_team_members(team, tdir, auto_commit=True, dry_run=True)
        self.assertTrue(ok_dry)
        self.assertTrue(dry_payload["results"][0]["wouldAutoCommit"])
        self.assertFalse(dry_payload["results"][0]["alreadyMerged"])
        self.assertIn("feature.py", dry_payload["results"][0]["dirtyFiles"])
        self.assertEqual(_git(wt, "rev-parse", "HEAD"), head_wt_before)

        # 3. Real merge with auto_commit=True & cleanup=True commits on branch, merges to main, and cleans worktree!
        ok_m, m_payload = merge_team_members(team, tdir, auto_commit=True, cleanup=True)
        self.assertTrue(ok_m)
        self.assertTrue(m_payload["results"][0]["autoCommitted"])
        self.assertTrue(m_payload["results"][0]["autoCommitSha"])
        self.assertTrue(os.path.isfile(os.path.join(repo, "feature.py")))
        self.assertFalse(os.path.exists(wt))

    def test_watch_json_rejected_partial_spawn_error_and_per_member_autocommit_isolation(self):
        repo = self._init_repo("repo-r2")
        spec = {
            "name": "r2",
            "members": [
                {"name": "a", "prompt": "do a"},
                {"name": "b", "prompt": "do b"},
            ],
        }
        # --watch + --json rejected before creating state
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc_wj = run_team_up(spec, repo, watch=True, as_json=True)
        self.assertNotEqual(rc_wj, 0)
        self.assertIn("--watch", buf.getvalue())
        self.assertFalse(os.path.exists(get_team_dir(repo, "r2")))

        # Partial spawn failure surfaces teamDir in JSON
        calls = {"n": 0}

        def _fail_second(argv: list[str]) -> int:
            calls["n"] += 1
            if calls["n"] == 1:
                print(json.dumps({"ok": True}))
                return 0
            print(json.dumps({"ok": False, "error": "boom"}))
            return 1

        buf = io.StringIO()
        with mock.patch("claude_subagent.teams._cmd_spawn", side_effect=_fail_second), redirect_stdout(buf):
            rc_p = run_team_up(spec, repo, as_json=True)
        self.assertEqual(rc_p, 1)
        err_data = json.loads(buf.getvalue())
        self.assertFalse(err_data["ok"])
        self.assertIn("teamDir", err_data)

        # Per-member auto-commit isolation: conflict on member 'a' must NOT mutate member 'b' worktree!
        wt_a = os.path.join(repo, ".claude", "worktrees", "iso-a")
        wt_b = os.path.join(repo, ".claude", "worktrees", "iso-b")
        os.makedirs(os.path.dirname(wt_a), exist_ok=True)
        _git(repo, "worktree", "add", "-b", "worktree-iso-a", wt_a)
        _git(repo, "worktree", "add", "-b", "worktree-iso-b", wt_b)
        with open(os.path.join(wt_a, "app.py"), "w", encoding="utf-8") as f:
            f.write("VAL = 100\n")
        with open(os.path.join(wt_b, "b_only.py"), "w", encoding="utf-8") as f:
            f.write("B = 1\n")
        # Advance main on app.py so member 'a' conflicts
        with open(os.path.join(repo, "app.py"), "w", encoding="utf-8") as f:
            f.write("VAL = 999\n")
        _git(repo, "commit", "-am", "main conflict")

        _run_team(["init", "iso", "-C", repo])
        tdir = get_team_dir(repo, "iso")
        head_b_before = _git(wt_b, "rev-parse", "HEAD")
        iso_team = {
            "name": "iso",
            "slug": "iso",
            "cwd": repo,
            "baseHead": _git(repo, "rev-parse", "HEAD"),
            "protectedPaths": [],
            "status": "active",
            "members": {
                "a": {"name": "a", "status": "done", "owns": ["app.py"], "worktreePath": wt_a, "worktreeBranch": "worktree-iso-a", "changedFiles": ["app.py"]},
                "b": {"name": "b", "status": "done", "owns": ["b_only.py"], "worktreePath": wt_b, "worktreeBranch": "worktree-iso-b", "changedFiles": ["b_only.py"]},
            },
        }
        ok_iso, iso_payload = merge_team_members(iso_team, tdir, auto_commit=True, skip_check=True)
        self.assertFalse(ok_iso)
        self.assertEqual(iso_payload["failedMember"], "a")
        self.assertTrue(iso_payload["results"][0]["autoCommitted"])
        # Member 'b' was NEVER auto-committed because serial merge stopped at 'a'!
        self.assertEqual(_git(wt_b, "rev-parse", "HEAD"), head_b_before)
        self.assertIn("b_only.py", _git(wt_b, "status", "--porcelain"))

    def test_cleanup_clean_worktrees_force_removes_dirty_locked_worktree(self):
        repo = self._init_repo("repo-force-clean")
        wt = os.path.join(repo, ".claude", "worktrees", "dirty-wt")
        os.makedirs(os.path.dirname(wt), exist_ok=True)
        _git(repo, "worktree", "add", "-b", "worktree-dirty-wt", wt)
        _git(repo, "worktree", "lock", wt)
        with open(os.path.join(wt, "uncommitted.txt"), "w", encoding="utf-8") as f:
            f.write("dirty\n")

        members = {"w": {"name": "w", "worktreePath": wt, "worktreeBranch": "worktree-dirty-wt"}}
        res_safe = cleanup_clean_worktrees(members, repo, force=False)
        self.assertFalse(res_safe[0]["removed"])
        self.assertTrue(os.path.isdir(wt))

        res_force = cleanup_clean_worktrees(members, repo, force=True)
        self.assertTrue(res_force[0]["removed"])
        self.assertFalse(os.path.exists(wt))


if __name__ == "__main__":
    unittest.main()
