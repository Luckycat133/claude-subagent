"""Offline unit tests for multi-session Team Control Plane (`teams.py`)."""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

import claude_subagent.cli as cs
from claude_subagent import teams


def _run_team_cmd(argv: list[str]) -> tuple[int, str, str]:
    out_buf, err_buf = io.StringIO(), io.StringIO()
    with redirect_stdout(out_buf), redirect_stderr(err_buf):
        rc = teams.handle_team(argv)
    return rc, out_buf.getvalue(), err_buf.getvalue()


class TestTeamsControlPlane(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.td = self._tmp.name
        self.repo = os.path.join(self.td, "repo")
        os.makedirs(self.repo)
        self.cfg_path = os.path.join(self.td, "config", "config.json")
        self._env_patch = mock.patch.dict(os.environ, {"CLAUDE_SUBAGENT_CONFIG": self.cfg_path})
        self._env_patch.start()

    def tearDown(self):
        self._env_patch.stop()
        self._tmp.cleanup()

    def _init_git_repo(self, path: str):
        subprocess.run(["git", "init", "-q"], cwd=path, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
        with open(os.path.join(path, "README.md"), "w", encoding="utf-8") as f:
            f.write("init\n")
        subprocess.run(["git", "add", "README.md"], cwd=path, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=path, check=True)

    def test_init_list_replace_and_invalid_names(self):
        self._init_git_repo(self.repo)
        rc, out, _ = _run_team_cmd(["init", "sprint-1", "-C", self.repo, "--goal", "Ship feature", "--protect", "pyproject.toml,README.md", "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertTrue(data["ok"])
        self.assertEqual(data["team"]["name"], "sprint-1")
        self.assertEqual(data["team"]["protectedPaths"], ["pyproject.toml", "README.md"])
        self.assertEqual(data["boardHead"], 1)
        self.assertTrue(data["team"]["baseHead"])

        # Duplicate active team rejected without --replace
        rc_dup, out_dup, _ = _run_team_cmd(["init", "sprint-1", "-C", self.repo, "--json"])
        self.assertEqual(rc_dup, 1)
        self.assertIn("already exists", json.loads(out_dup)["error"])

        # Leading -C before subcommand works
        rc_list, out_list, _ = _run_team_cmd(["-C", self.repo, "list", "--json"])
        self.assertEqual(rc_list, 0)
        self.assertEqual(len(json.loads(out_list)["teams"]), 1)

        # Traversal / invalid team names rejected
        for bad in ("../escape", "a/b", "..", ".hidden"):
            rc_bad, _, _ = _run_team_cmd(["init", bad, "-C", self.repo, "--json"])
            self.assertEqual(rc_bad, 1)

        # --replace resets cleanly
        rc_rep, out_rep, _ = _run_team_cmd(["init", "sprint-1", "-C", self.repo, "--goal", "v2", "--replace", "--json"])
        self.assertEqual(rc_rep, 0)
        self.assertEqual(json.loads(out_rep)["team"]["goal"], "v2")

    def test_board_post_mentions_since_and_concurrent_seq(self):
        rc, _, _ = _run_team_cmd(["init", "alpha", "-C", self.repo, "--json"])
        self.assertEqual(rc, 0)

        rc_p, out_p, _ = _run_team_cmd(["post", "alpha", "@scout @reviewer check api.py", "--as", "lead", "-C", self.repo, "--json"])
        self.assertEqual(rc_p, 0)
        msg = json.loads(out_p)["message"]
        self.assertEqual(msg["seq"], 2)
        self.assertEqual(msg["mentions"], ["scout", "reviewer"])

        tdir = teams.get_team_dir(self.repo, "alpha")
        errors = []

        def _poster(idx: int):
            try:
                teams.post_board_message(tdir, f"w{idx}", f"update {idx}")
            except (OSError, ValueError) as e:
                errors.append(e)

        threads = [threading.Thread(target=_poster, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])

        rc_b, out_b, _ = _run_team_cmd(["board", "alpha", "--since", "2", "--limit", "50", "-C", self.repo, "--json"])
        self.assertEqual(rc_b, 0)
        bdata = json.loads(out_b)
        seqs = [m["seq"] for m in bdata["messages"]]
        self.assertEqual(seqs, list(range(3, 11)))
        self.assertEqual(bdata["boardHead"], 10)

    def test_spawn_sync_dry_run_send_and_context_injection(self):
        _run_team_cmd(["init", "dev", "-C", self.repo, "--goal", "Refactor parser", "--protect", "pyproject.toml", "--json"])

        fake_env = json.dumps({
            "ok": True,
            "status": "success",
            "session": {"id": 1, "uuid": "uuid-1", "worktreePath": None, "worktreeBranch": None},
            "route": {"model": "sonnet", "provider": "claude"},
            "git": {"files": [{"status": "M", "path": "src/parser.py"}]},
            "result": "Done refactoring parser.",
        })
        captured = {}

        def _fake_exec(**kwargs):
            captured.update(kwargs)
            if kwargs.get("dry_run"):
                return 0, json.dumps({"cwd": kwargs["cwd"], "command": ["claude", "-p", kwargs["prompt"]]})
            return 0, fake_env

        with mock.patch.object(cs, "execute_subagent", side_effect=_fake_exec):
            schema_str = '{"type":"object","properties":{"ok":{"type":"boolean"}}}'
            rc_dry, out_dry, _ = _run_team_cmd([
                "spawn", "dev", "backend", "Refactor parser", "--owns", "src/parser.py", "--json-schema", schema_str, "-C", self.repo, "--dry-run", "--json"
            ])
            self.assertEqual(rc_dry, 0)
            self.assertEqual(captured["json_schema"], schema_str)
            self.assertIn("Protected shared files", captured["append_system_prompt"])
            self.assertIn("Owned write scope: src/parser.py", captured["append_system_prompt"])
            self.assertTrue(json.loads(out_dry)["ok"])

            rc_sp, out_sp, _ = _run_team_cmd([
                "spawn", "dev", "backend", "Refactor parser", "--owns", "src/parser.py", "-C", self.repo, "--json"
            ])
            self.assertEqual(rc_sp, 0)
            sp = json.loads(out_sp)
            self.assertEqual(sp["member"]["status"], "done")
            self.assertEqual(sp["member"]["sessionId"], 1)
            self.assertEqual(sp["member"]["changedFiles"], ["src/parser.py"])

            # Send resumes bound session #1
            rc_send, out_send, _ = _run_team_cmd(["send", "dev", "backend", "Add edge test", "-C", self.repo, "--json"])
            self.assertEqual(rc_send, 0)
            self.assertEqual(captured["resume"], "1")
            self.assertEqual(json.loads(out_send)["member"]["status"], "done")

    def test_spawn_background_and_wait_and_stop(self):
        _run_team_cmd(["init", "bgteam", "-C", self.repo, "--json"])
        tdir = teams.get_team_dir(self.repo, "bgteam")

        # Real short-lived child process that updates completion via _persist_member_completion
        def _fake_detached(team_dir, member_name, spec):
            script = (
                "import time, sys; time.sleep(0.25); "
                "import claude_subagent.teams as t; "
                "t._persist_member_completion(sys.argv[1], sys.argv[2], exit_code=0, "
                "fields={'ok': True, 'sessionId': 7, 'changedFiles': ['src/a.py']})"
            )
            env = os.environ.copy()
            env["PYTHONPATH"] = os.path.dirname(os.path.dirname(os.path.abspath(teams.__file__)))
            p = subprocess.Popen([sys.executable, "-c", script, team_dir, member_name], env=env, start_new_session=True)
            return p.pid, os.path.join(team_dir, "logs", f"{member_name}.log")

        with mock.patch.object(teams, "_spawn_detached_worker", side_effect=_fake_detached):
            rc, out, _ = _run_team_cmd(["spawn", "bgteam", "w1", "Do work", "--bg", "-C", self.repo, "--json"])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out)["member"]["status"], "running")

            # Second spawn while running must be refused
            rc_busy, _, _ = _run_team_cmd(["spawn", "bgteam", "w1", "Overlap", "--bg", "-C", self.repo, "--json"])
            self.assertEqual(rc_busy, 1)

        rc_w, out_w, _ = _run_team_cmd(["wait", "bgteam", "--poll-interval", "0.05", "--timeout", "5", "-C", self.repo, "--json"])
        self.assertEqual(rc_w, 0)
        wdata = json.loads(out_w)
        self.assertEqual(wdata["reason"], "all_finished")
        self.assertEqual(wdata["members"]["w1"]["status"], "done")
        self.assertEqual(wdata["members"]["w1"]["sessionId"], 7)

        # Wait on --since board message wakes on new post
        _, head = teams.read_board_messages(tdir, limit=1)

        def _post_later():
            time.sleep(0.15)
            teams.post_board_message(tdir, "reviewer", "@coordinator looks good")

        th = threading.Thread(target=_post_later)
        th.start()
        rc_bw, out_bw, _ = _run_team_cmd(["wait", "bgteam", "--since", str(head), "--poll-interval", "0.05", "--timeout", "3", "-C", self.repo, "--json"])
        th.join()
        self.assertEqual(rc_bw, 0)
        bw = json.loads(out_bw)
        self.assertEqual(bw["reason"], "board_message")
        self.assertEqual(bw["newMessages"][0]["sender"], "reviewer")

    def test_integration_check_clean_and_violations(self):
        _run_team_cmd(["init", "chk", "-C", self.repo, "--protect", "pyproject.toml,*.lock", "--json"])
        tdir = teams.get_team_dir(self.repo, "chk")

        def _seed_clean(data):
            data["members"] = {
                "a": {"name": "a", "status": "done", "owns": ["src/a/"], "changedFiles": ["src/a/mod.py"]},
                "b": {"name": "b", "status": "done", "owns": ["src/b/"], "changedFiles": ["src/b/mod.py"]},
            }

        teams._update_team(tdir, _seed_clean)
        rc_ok, out_ok, _ = _run_team_cmd(["check", "chk", "-C", self.repo, "--json"])
        self.assertEqual(rc_ok, 0)
        self.assertTrue(json.loads(out_ok)["ok"])

        def _seed_bad(data):
            data["members"] = {
                "a": {"name": "a", "status": "done", "owns": ["src/a/"], "changedFiles": ["src/a/mod.py", "pyproject.toml", "src/shared.py"]},
                "b": {"name": "b", "status": "done", "owns": ["src/b/"], "changedFiles": ["src/shared.py"]},
            }

        teams._update_team(tdir, _seed_bad)
        rc_bad, out_bad, _ = _run_team_cmd(["check", "chk", "-C", self.repo, "--json"])
        self.assertEqual(rc_bad, 1)
        rep = json.loads(out_bad)
        self.assertFalse(rep["ok"])
        self.assertEqual(len(rep["protectedViolations"]), 1)
        self.assertEqual(rep["protectedViolations"][0]["path"], "pyproject.toml")
        self.assertEqual(len(rep["ownershipViolations"]), 3)
        self.assertEqual(rep["overlaps"], [{"path": "src/shared.py", "members": ["a", "b"]}])

    def test_status_reconciles_dead_pid_and_close_guards_dirty_worktree(self):
        self._init_git_repo(self.repo)
        wt = os.path.join(self.td, "wt-dirty")
        subprocess.run(["git", "worktree", "add", "-q", "-b", "wt-dirty", wt, "HEAD"], cwd=self.repo, check=True)
        with open(os.path.join(wt, "uncommitted.py"), "w", encoding="utf-8") as f:
            f.write("x = 1\n")

        _run_team_cmd(["init", "closing", "-C", self.repo, "--json"])
        tdir = teams.get_team_dir(self.repo, "closing")

        def _seed(data):
            data["members"] = {
                "ghost": {"name": "ghost", "status": "running", "workerPid": 999999, "worktreePath": wt, "changedFiles": []},
            }

        teams._update_team(tdir, _seed)
        rc_st, out_st, _ = _run_team_cmd(["status", "closing", "-C", self.repo, "--json"])
        self.assertEqual(rc_st, 0)
        self.assertEqual(json.loads(out_st)["team"]["members"]["ghost"]["status"], "failed")

        # Close refuses without --force due to dirty worktree
        rc_cl, out_cl, _ = _run_team_cmd(["close", "closing", "-C", self.repo, "--json"])
        self.assertEqual(rc_cl, 1)
        self.assertIn("uncommitted changes", json.loads(out_cl)["error"])

        # Close succeeds with --force
        rc_f, out_f, _ = _run_team_cmd(["close", "closing", "--force", "-C", self.repo, "--json"])
        self.assertEqual(rc_f, 0)
        self.assertEqual(json.loads(out_f)["status"], "closed")

    def test_fast_bg_worker_completion_not_overwritten_by_late_pid_and_path_glob_specificity(self):
        # 1. Path glob with '/' must not fall back to basename matching
        self.assertTrue(teams._match_path_rule("src/app.py", "src/*.py"))
        self.assertFalse(teams._match_path_rule("other/app.py", "src/*.py"))
        self.assertTrue(teams._match_path_rule("nested/poetry.lock", "*.lock"))

        # 2. If detached worker completes before parent sets PID, workerPid stays None and status stays done
        _run_team_cmd(["init", "race", "-C", self.repo, "--json"])

        def _instant_worker(team_dir, member_name, spec):
            teams._persist_member_completion(
                team_dir,
                member_name,
                exit_code=0,
                fields={"ok": True, "sessionId": 9, "changedFiles": ["src/x.py"]},
                run_token=spec.get("runToken"),
            )
            return 424242, os.path.join(team_dir, "logs", f"{member_name}.log")

        with mock.patch.object(teams, "_spawn_detached_worker", side_effect=_instant_worker):
            rc, out, _ = _run_team_cmd(["spawn", "race", "fast", "Quick task", "--bg", "-C", self.repo, "--json"])
            self.assertEqual(rc, 0)
            m = json.loads(out)["member"]
            self.assertEqual(m["status"], "done")
            self.assertIsNone(m["workerPid"])

    def test_committed_worktree_protected_edit_caught_and_closed_team_blocks_mutations(self):
        self._init_git_repo(self.repo)
        _run_team_cmd(["init", "audit", "-C", self.repo, "--protect", "pyproject.toml", "--json"])
        wt = os.path.join(self.td, "wt-commit")
        subprocess.run(["git", "worktree", "add", "-q", "-b", "worktree-wt-commit", wt, "HEAD"], cwd=self.repo, check=True)
        with open(os.path.join(wt, "pyproject.toml"), "w", encoding="utf-8") as f:
            f.write("[project]\nname='x'\n")
        subprocess.run(["git", "add", "pyproject.toml"], cwd=wt, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "edit protected"], cwd=wt, check=True)
        os.makedirs(os.path.join(wt, "src"), exist_ok=True)
        with open(os.path.join(wt, "src", "ok.py"), "w", encoding="utf-8") as f:
            f.write("x = 1\n")
        subprocess.run(["git", "add", "src/ok.py"], cwd=wt, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "edit owned"], cwd=wt, check=True)

        tdir = teams.get_team_dir(self.repo, "audit")
        teams._update_team(tdir, lambda d: d["members"].update({
            "w1": {"name": "w1", "status": "done", "sessionId": 1, "owns": ["src/"], "worktreePath": wt, "changedFiles": ["src/ok.py"]}
        }))
        rc_chk, out_chk, _ = _run_team_cmd(["check", "audit", "-C", self.repo, "--json"])
        self.assertEqual(rc_chk, 1)
        rep = json.loads(out_chk)
        self.assertIn("pyproject.toml", rep["members"]["w1"]["changedFiles"])
        self.assertTrue(any(v["path"] == "pyproject.toml" for v in rep["protectedViolations"]))

        # Closed team refuses both send and post
        rc_cl, _, _ = _run_team_cmd(["close", "audit", "-C", self.repo, "--json"])
        self.assertEqual(rc_cl, 0)
        rc_send, out_send, _ = _run_team_cmd(["send", "audit", "w1", "more work", "-C", self.repo, "--json"])
        rc_post, out_post, _ = _run_team_cmd(["post", "audit", "late note", "-C", self.repo, "--json"])
        self.assertEqual(rc_send, 1)
        self.assertIn("closed", json.loads(out_send)["error"])
        self.assertEqual(rc_post, 1)
        self.assertIn("closed", json.loads(out_post)["error"])


if __name__ == "__main__":
    unittest.main()
