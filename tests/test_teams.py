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
            "report": "Done refactoring parser.",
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
            self.assertEqual(sp["result"], "Done refactoring parser.")
            self.assertEqual(sp["member"]["lastReport"], "Done refactoring parser.")

            # Send resumes bound session #1, re-injects team context, and prints clean report in plain-text mode
            captured.clear()
            rc_send, out_send, _ = _run_team_cmd(["send", "dev", "backend", "Add edge test", "-C", self.repo])
            self.assertEqual(rc_send, 0)
            self.assertEqual(captured["resume"], "1")
            self.assertIn("Owned write scope: src/parser.py", captured["append_system_prompt"])
            self.assertIn("Protected shared files", captured["append_system_prompt"])
            self.assertEqual(out_send.strip(), "Done refactoring parser.")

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

        # Closed team refuses mutations (send/post) but still allows read-only inspection (status/board/check)
        rc_cl, _, _ = _run_team_cmd(["close", "audit", "-C", self.repo, "--json"])
        self.assertEqual(rc_cl, 0)
        rc_send, out_send, _ = _run_team_cmd(["send", "audit", "w1", "more work", "-C", self.repo, "--json"])
        rc_post, out_post, _ = _run_team_cmd(["post", "audit", "late note", "-C", self.repo, "--json"])
        self.assertEqual(rc_send, 1)
        self.assertIn("closed", json.loads(out_send)["error"])
        self.assertEqual(rc_post, 1)
        self.assertIn("closed", json.loads(out_post)["error"])

        rc_st, out_st, _ = _run_team_cmd(["status", "audit", "-C", self.repo, "--json"])
        rc_bd, out_bd, _ = _run_team_cmd(["board", "audit", "-C", self.repo, "--json"])
        rc_chk2, out_chk2, _ = _run_team_cmd(["check", "audit", "-C", self.repo, "--json"])
        self.assertEqual(rc_st, 0)
        self.assertEqual(json.loads(out_st)["team"]["status"], "closed")
        self.assertEqual(rc_bd, 0)
        self.assertTrue(any("closed" in m["text"] for m in json.loads(out_bd)["messages"]))
        self.assertEqual(rc_chk2, 1)
        self.assertTrue(any(v["path"] == "pyproject.toml" for v in json.loads(out_chk2)["protectedViolations"]))

    def test_committed_and_staged_renames_caught_by_check_and_respawn_clears_stale_worktree(self):
        self._init_git_repo(self.repo)
        with open(os.path.join(self.repo, "pyproject.toml"), "w", encoding="utf-8") as f:
            f.write("[project]\nname='demo'\n")
        subprocess.run(["git", "add", "pyproject.toml"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "add pyproject"], cwd=self.repo, check=True)

        _run_team_cmd(["init", "ren", "-C", self.repo, "--protect", "pyproject.toml", "--json"])
        wt_committed = os.path.join(self.td, "wt-ren-committed")
        wt_staged = os.path.join(self.td, "wt-ren-staged")
        subprocess.run(["git", "worktree", "add", "-q", "-b", "wt-ren-committed", wt_committed, "HEAD"], cwd=self.repo, check=True)
        subprocess.run(["git", "worktree", "add", "-q", "-b", "wt-ren-staged", wt_staged, "HEAD"], cwd=self.repo, check=True)

        # Committed rename + UTF-8 spaced filename
        subprocess.run(["git", "mv", "pyproject.toml", "pyproject_moved.toml"], cwd=wt_committed, check=True)
        with open(os.path.join(wt_committed, "中文 file.txt"), "w", encoding="utf-8") as f:
            f.write("ok\n")
        subprocess.run(["git", "add", "."], cwd=wt_committed, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "rename committed"], cwd=wt_committed, check=True)

        # Uncommitted staged rename
        subprocess.run(["git", "mv", "pyproject.toml", "pyproject_staged.toml"], cwd=wt_staged, check=True)

        tdir = teams.get_team_dir(self.repo, "ren")
        teams._update_team(tdir, lambda d: d["members"].update({
            "w1": {"name": "w1", "status": "done", "owns": ["src/"], "worktreePath": wt_committed, "changedFiles": []},
            "w2": {"name": "w2", "status": "done", "owns": ["src/"], "worktreePath": wt_staged, "changedFiles": []},
        }))

        rc_chk, out_chk, _ = _run_team_cmd(["check", "ren", "-C", self.repo, "--json"])
        self.assertEqual(rc_chk, 1)
        rep = json.loads(out_chk)
        self.assertIn("pyproject.toml", rep["members"]["w1"]["changedFiles"])
        self.assertIn("中文 file.txt", rep["members"]["w1"]["changedFiles"])
        self.assertIn("pyproject.toml", rep["members"]["w2"]["changedFiles"])
        self.assertIn("pyproject_staged.toml", rep["members"]["w2"]["changedFiles"])
        viol_members = {v["member"] for v in rep["protectedViolations"] if v["path"] == "pyproject.toml"}
        self.assertEqual(viol_members, {"w1", "w2"})
        self.assertTrue(any(o["path"] == "pyproject.toml" and o["members"] == ["w1", "w2"] for o in rep["overlaps"]))

        # Re-spawning w1 without -w clears stale worktreePath & sessionId
        fake_env = json.dumps({
            "ok": True,
            "status": "success",
            "session": {"id": 99, "uuid": "uuid-99", "worktreePath": None, "worktreeBranch": None},
            "route": {"model": "sonnet", "provider": "claude"},
            "git": {"files": []},
            "report": "Fresh non-worktree run.",
        })
        with mock.patch.object(cs, "execute_subagent", return_value=(0, fake_env)):
            rc_re, out_re, _ = _run_team_cmd(["spawn", "ren", "w1", "Fresh check", "-C", self.repo, "--json"])
        self.assertEqual(rc_re, 0)
        m1 = json.loads(out_re)["member"]
        self.assertIsNone(m1["worktreePath"])
        self.assertEqual(m1["sessionId"], 99)
        self.assertEqual(m1["lastReport"], "Fresh non-worktree run.")

        # _cmd_worker writes final output to stdout (for log capture) and persists lastReport
        runs_dir = os.path.join(tdir, "runs")
        os.makedirs(runs_dir, exist_ok=True)
        spec_path = os.path.join(runs_dir, "worker_spec.json")
        with open(spec_path, "w", encoding="utf-8") as f:
            json.dump({
                "teamDir": tdir,
                "member": "w1",
                "runToken": m1["runToken"],
                "execKwargs": {"prompt": "hi", "cwd": self.repo},
            }, f)
        with mock.patch.object(cs, "execute_subagent", return_value=(0, fake_env)):
            rc_w, out_w, _ = _run_team_cmd(["_worker", spec_path])
        self.assertEqual(rc_w, 0)
        self.assertIn("Fresh non-worktree run.", out_w)
        self.assertFalse(os.path.exists(spec_path))

    def test_security_worker_spec_containment_and_stale_token_and_wait_stop_and_nested_untracked(self):
        self._init_git_repo(self.repo)
        _run_team_cmd(["init", "sec", "-C", self.repo, "--protect", "*.lock", "--json"])
        tdir = teams.get_team_dir(self.repo, "sec")

        # 1. team _worker must refuse outside paths and symlinks WITHOUT unlinking them
        outside_file = os.path.join(self.td, "precious.json")
        with open(outside_file, "w", encoding="utf-8") as f:
            json.dump({"teamDir": tdir, "member": "w1", "execKwargs": {"prompt": "x", "cwd": self.repo}}, f)
        rc_out, _, _ = _run_team_cmd(["_worker", outside_file])
        self.assertEqual(rc_out, 2)
        self.assertTrue(os.path.isfile(outside_file))

        runs_dir = os.path.join(tdir, "runs")
        os.makedirs(runs_dir, exist_ok=True)
        link_path = os.path.join(runs_dir, "evil.json")
        os.symlink(outside_file, link_path)
        rc_link, _, _ = _run_team_cmd(["_worker", link_path])
        self.assertEqual(rc_link, 2)
        self.assertTrue(os.path.islink(link_path))
        self.assertTrue(os.path.isfile(outside_file))

        # 2. Stale runToken completion (and replaced-team ghost worker) must be ignored
        teams._update_team(tdir, lambda d: d["members"].update({
            "w1": {"name": "w1", "status": "running", "runToken": "tok-new", "workerPid": os.getpid(), "changedFiles": []},
        }))
        res_stale = teams._persist_member_completion(
            tdir, "w1", exit_code=1, fields={"ok": False}, run_token="tok-old"
        )
        self.assertIsNone(res_stale)
        self.assertEqual(teams._load_team(self.repo, "sec")[1]["members"]["w1"]["status"], "running")

        # 3. team init --replace refuses while a member has a live PID
        rc_rep_busy, out_rep_busy, _ = _run_team_cmd(["init", "sec", "--replace", "-C", self.repo, "--json"])
        self.assertEqual(rc_rep_busy, 1)
        self.assertIn("still running", json.loads(out_rep_busy)["error"])

        # 4. team wait --timeout returns exit code 1 while member is running
        rc_to, out_to, _ = _run_team_cmd(["wait", "sec", "--timeout", "0.06", "--poll-interval", "0.05", "-C", self.repo, "--json"])
        self.assertEqual(rc_to, 1)
        self.assertEqual(json.loads(out_to)["reason"], "timeout")

        # 5. team stop terminates running member PID group and updates status to stopped
        with mock.patch("claude_subagent.team_worker._is_pid_alive", return_value=True), \
             mock.patch("claude_subagent.team_worker._terminate_pid_group", return_value=True) as mock_term:
            rc_stop, out_stop, _ = _run_team_cmd(["stop", "sec", "w1", "-C", self.repo, "--json"])
        self.assertEqual(rc_stop, 0)
        mock_term.assert_called_once_with(os.getpid())
        stop_rep = json.loads(out_stop)["stopped"][0]
        self.assertTrue(stop_rep["wasRunning"])
        self.assertEqual(stop_rep["status"], "stopped")

        # 6. After --replace on idle team, orphaned worker completion with old token cannot resurrect ghost member
        rc_rep_ok, _, _ = _run_team_cmd(["init", "sec", "--replace", "-C", self.repo, "--protect", "*.lock", "--json"])
        self.assertEqual(rc_rep_ok, 0)
        self.assertIsNone(teams._persist_member_completion(tdir, "w1", exit_code=0, fields={"ok": True}, run_token="tok-new"))
        self.assertEqual(teams._load_team(self.repo, "sec")[1]["members"], {})

        # 7. Nested untracked file inside new dir caught by -uall -z, and reverting clears phantom violation
        wt = os.path.join(self.td, "wt-nested")
        subprocess.run(["git", "worktree", "add", "-q", "-b", "wt-nested", wt, "HEAD"], cwd=self.repo, check=True)
        os.makedirs(os.path.join(wt, "newpkg"), exist_ok=True)
        lock_file = os.path.join(wt, "newpkg", "poetry.lock")
        with open(lock_file, "w", encoding="utf-8") as f:
            f.write("locked\n")
        teams._update_team(tdir, lambda d: d["members"].update({
            "w1": {"name": "w1", "status": "done", "owns": ["src/"], "worktreePath": wt, "changedFiles": ["newpkg/poetry.lock"]},
        }))
        rc_chk1, out_chk1, _ = _run_team_cmd(["check", "sec", "-C", self.repo, "--json"])
        self.assertEqual(rc_chk1, 1)
        self.assertIn("newpkg/poetry.lock", json.loads(out_chk1)["members"]["w1"]["changedFiles"])
        # Now remove the untracked file: live git truth is clean -> must NOT report stale changedFiles!
        os.unlink(lock_file)
        rc_chk2, out_chk2, _ = _run_team_cmd(["check", "sec", "-C", self.repo, "--json"])
        self.assertEqual(rc_chk2, 0)
        self.assertEqual(json.loads(out_chk2)["members"]["w1"]["changedFiles"], [])

        # 8. Case-sensitive, dotfile-exact, and path-scoped glob matching
        self.assertTrue(teams._match_path_rule("src/app.py", "src/*.py"))
        self.assertFalse(teams._match_path_rule("src/App.PY", "src/*.py"))
        self.assertFalse(teams._match_path_rule("a/b/app.py", "b/app.py"))
        self.assertTrue(teams._match_path_rule(".env", ".env"))
        self.assertFalse(teams._match_path_rule("env", ".env"))

    def test_pruned_worktree_branch_still_audited_and_claude_worktree_noise_ignored(self):
        self._init_git_repo(self.repo)
        with open(os.path.join(self.repo, "pyproject.toml"), "w", encoding="utf-8") as f:
            f.write("[project]\nname='demo'\n")
        subprocess.run(["git", "add", "pyproject.toml"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "add pyproject"], cwd=self.repo, check=True)

        _run_team_cmd(["init", "pruned", "-C", self.repo, "--protect", "pyproject.toml", "--json"])
        tdir = teams.get_team_dir(self.repo, "pruned")

        # Create worktree, commit protected edit, then remove worktree dir (simulating Claude Code auto-prune on exit)
        wt = os.path.join(self.repo, ".claude", "worktrees", "wt-auto")
        os.makedirs(os.path.dirname(wt), exist_ok=True)
        subprocess.run(["git", "worktree", "add", "-q", "-b", "worktree-wt-auto", wt, "HEAD"], cwd=self.repo, check=True)
        with open(os.path.join(wt, "pyproject.toml"), "w", encoding="utf-8") as f:
            f.write("[project]\nname='hijacked'\n")
        subprocess.run(["git", "add", "pyproject.toml"], cwd=wt, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "touch protected"], cwd=wt, check=True)
        subprocess.run(["git", "worktree", "remove", "--force", wt], cwd=self.repo, check=True)
        self.assertFalse(os.path.isdir(wt))

        # Persist completion for both auto-pruned writer and concurrent readonly scout polluted with `.claude/`
        teams._update_team(tdir, lambda d: d["members"].update({
            "writer": {"name": "writer", "status": "running", "runToken": "tw", "owns": ["src/"], "changedFiles": []},
            "scout": {"name": "scout", "status": "running", "runToken": "ts", "owns": [], "changedFiles": []},
        }))
        w_rec = teams._persist_member_completion(
            tdir, "writer", exit_code=0,
            fields={"ok": True, "sessionId": 1, "worktreePath": wt, "worktreeBranch": "worktree-wt-auto", "changedFiles": []},
            run_token="tw",
        )
        s_rec = teams._persist_member_completion(
            tdir, "scout", exit_code=0,
            fields={"ok": True, "sessionId": 2, "changedFiles": [".claude/", ".claude/worktrees/wt-auto"]},
            run_token="ts",
        )
        self.assertEqual(w_rec["changedFiles"], ["pyproject.toml"])
        self.assertEqual(s_rec["changedFiles"], [])

        rc_chk, out_chk, _ = _run_team_cmd(["check", "pruned", "-C", self.repo, "--json"])
        self.assertEqual(rc_chk, 1)
        rep = json.loads(out_chk)
        self.assertEqual(rep["members"]["writer"]["changedFiles"], ["pyproject.toml"])
        self.assertEqual(rep["members"]["scout"]["changedFiles"], [])
        self.assertTrue(any(v["member"] == "writer" and v["path"] == "pyproject.toml" for v in rep["protectedViolations"]))

        # Intentional edit to .claude/settings.json must NOT be filtered out
        os.makedirs(os.path.join(self.repo, ".claude"), exist_ok=True)
        with open(os.path.join(self.repo, ".claude", "settings.json"), "w", encoding="utf-8") as f:
            f.write("{}\n")
        self.assertFalse(teams._is_ephemeral_worktree_artifact(".claude/settings.json", self.repo))
        self.assertFalse(teams._is_ephemeral_worktree_artifact(".claude/", self.repo))

        # Named worktree detection must NOT hijack a concurrent sibling worktree when own worktree was pruned
        from claude_subagent.git_inspection import detect_worktree_info

        wt_sibling = os.path.join(self.td, "wt-sibling")
        subprocess.run(["git", "worktree", "add", "-q", "-b", "worktree-wt-sibling", wt_sibling, "HEAD"], cwd=self.repo, check=True)
        det_path, det_branch = detect_worktree_info(self.repo, "wt-auto", pre_worktrees=[{"path": os.path.abspath(self.repo)}])
        self.assertIsNone(det_path)
        self.assertEqual(det_branch, "worktree-wt-auto")

    def test_report_previews_noop_writer_warning_logs_and_cleanup_locked_worktrees(self):
        self._init_git_repo(self.repo)
        _run_team_cmd(["init", "ux", "-C", self.repo, "--goal", "UX check", "--json"])
        tdir = teams.get_team_dir(self.repo, "ux")

        # Create a real LOCKED clean worktree (matching Claude Code `-w` behavior)
        wt_locked = os.path.join(self.td, "wt-locked-clean")
        subprocess.run(["git", "worktree", "add", "-q", "-b", "worktree-wt-locked", wt_locked, "HEAD"], cwd=self.repo, check=True)
        subprocess.run(["git", "worktree", "lock", wt_locked], cwd=self.repo, check=True)

        logs_dir = os.path.join(tdir, "logs")
        os.makedirs(logs_dir, exist_ok=True)
        log_path = os.path.join(logs_dir, "noop.log")
        with open(log_path, "w", encoding="utf-8") as f:
            f.write("line1\nline2\nline3\n")

        teams._update_team(tdir, lambda d: d["members"].update({
            "noop": {
                "name": "noop",
                "role": "worker",
                "readonly": False,
                "status": "running",
                "runToken": "tok-noop",
                "owns": ["src/"],
                "worktreePath": wt_locked,
                "worktreeBranch": "worktree-wt-locked",
                "logPath": log_path,
                "changedFiles": [],
            },
            "scout": {
                "name": "scout",
                "role": "readonly",
                "readonly": True,
                "status": "running",
                "runToken": "tok-scout",
                "owns": [],
                "changedFiles": [],
            },
        }))

        teams._persist_member_completion(
            tdir, "noop", exit_code=0,
            fields={"ok": True, "sessionId": 10, "changedFiles": [], "result": "Refused: text only\nsecond line"},
            run_token="tok-noop",
        )
        teams._persist_member_completion(
            tdir, "scout", exit_code=0,
            fields={"ok": True, "sessionId": 11, "changedFiles": [], "result": "Found 2 entrypoints."},
            run_token="tok-scout",
        )

        # 1. Board completion post includes 1-line preview + [no files changed] for writer, NOT for readonly scout
        _, out_bd, _ = _run_team_cmd(["board", "ux", "-C", self.repo])
        self.assertIn("[no files changed]", out_bd)
        self.assertIn("Refused: text only", out_bd)
        self.assertIn("Found 2 entrypoints.", out_bd)

        # 2. Plain-text status & wait surface report preview + [no files changed]
        rc_st, out_st, _ = _run_team_cmd(["status", "ux", "-C", self.repo])
        self.assertEqual(rc_st, 0)
        self.assertIn("[no files changed]", out_st)
        self.assertIn('report="Refused: text only"', out_st)

        rc_wt, out_wt, _ = _run_team_cmd(["wait", "ux", "-C", self.repo])
        self.assertEqual(rc_wt, 0)
        self.assertIn("[no files changed]", out_wt)
        self.assertIn("Refused: text only", out_wt)

        # 3. team check flags noOpWriters (only non-readonly writer, not readonly scout)
        rc_chk_j, out_chk_j, _ = _run_team_cmd(["check", "ux", "-C", self.repo, "--json"])
        self.assertEqual(rc_chk_j, 0)
        self.assertEqual(json.loads(out_chk_j)["noOpWriters"], ["noop"])
        rc_chk_t, out_chk_t, _ = _run_team_cmd(["check", "ux", "-C", self.repo])
        self.assertEqual(rc_chk_t, 0)
        self.assertIn("No-op writer warning", out_chk_t)

        # 4. team logs returns report, --raw log tail, and --json payload
        rc_lg, out_lg, _ = _run_team_cmd(["logs", "ux", "noop", "-C", self.repo])
        self.assertEqual(rc_lg, 0)
        self.assertIn("Refused: text only", out_lg)
        rc_lg_raw, out_lg_raw, _ = _run_team_cmd(["logs", "ux", "noop", "--raw", "--tail", "2", "-C", self.repo])
        self.assertEqual(rc_lg_raw, 0)
        self.assertIn("line2", out_lg_raw)
        self.assertNotIn("line1", out_lg_raw)
        rc_lg_j, out_lg_j, _ = _run_team_cmd(["logs", "ux", "noop", "-C", self.repo, "--json"])
        self.assertEqual(rc_lg_j, 0)
        self.assertEqual(json.loads(out_lg_j)["sessionId"], 10)

        # 5. team close --cleanup-worktrees unlocks and removes the clean locked worktree
        rc_cl, out_cl, _ = _run_team_cmd(["close", "ux", "--cleanup-worktrees", "-C", self.repo, "--json"])
        self.assertEqual(rc_cl, 0)
        cl_data = json.loads(out_cl)
        self.assertEqual(len(cl_data["cleanedWorktrees"]), 1)
        self.assertTrue(cl_data["cleanedWorktrees"][0]["removed"])
        self.assertFalse(os.path.isdir(wt_locked))

        # 6. team logs still works read-only on closed team
        rc_lg_closed, out_lg_closed, _ = _run_team_cmd(["logs", "ux", "noop", "-C", self.repo])
        self.assertEqual(rc_lg_closed, 0)
        self.assertIn("Refused: text only", out_lg_closed)


if __name__ == "__main__":
    unittest.main()
