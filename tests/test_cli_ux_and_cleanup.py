"""Focused offline tests for lean CLI UX, cleanup, and lifecycle safeguards."""
from __future__ import annotations

import datetime
import io
import json
import os
import shutil
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from support import (
    BIN_PATH,
    PARENT_ENV_KEYS,
    REPO_ROOT,
    create_exec_capable_tempdir,
    make_fake_exec,
    run_cli_subprocess,
    temp_environ,
)

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from claude_subagent import cli, git_inspection, sessions, subcommands, telemetry


class CliUxAndCleanupTests(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = create_exec_capable_tempdir()
        self.fake_home = os.path.join(self.tmp_dir, "home")
        self.ws_dir = os.path.join(self.tmp_dir, "workspace")
        os.makedirs(self.fake_home, exist_ok=True)
        os.makedirs(self.ws_dir, exist_ok=True)
        self.state_dir = os.path.join(self.tmp_dir, "state")
        self.config_path = os.path.join(self.tmp_dir, "config", "config.json")
        self._orig_env = {k: os.environ.get(k) for k in (
            "HOME", "CLAUDE_CONFIG_DIR", "CLAUDE_SUBAGENT_STATE_DIR", "CLAUDE_SUBAGENT_CONFIG", *PARENT_ENV_KEYS
        )}
        for k in PARENT_ENV_KEYS:
            os.environ.pop(k, None)
        os.environ.update(HOME=self.fake_home, CLAUDE_SUBAGENT_STATE_DIR=self.state_dir, CLAUDE_SUBAGENT_CONFIG=self.config_path)
        os.environ.pop("CLAUDE_CONFIG_DIR", None)

    def tearDown(self):
        for k, prev in self._orig_env.items():
            if prev is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = prev
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _clean_cli_env(self, **extra) -> dict:
        env = {k: v for k, v in os.environ.items() if k not in PARENT_ENV_KEYS}
        env.update(HOME=self.fake_home, CLAUDE_SUBAGENT_NO_CROUTER="1", CLAUDE_SUBAGENT_CONFIG=self.config_path, CLAUDE_SUBAGENT_STATE_DIR=self.state_dir)
        env.pop("CLAUDE_CONFIG_DIR", None)
        env.update(extra)
        return env

    def test_truncate_error_head_tail_and_synthetic_model_preservation(self):
        raw = "\n".join(["[claude-code: init]", "auth: ok", "\x1b[31mHeader 1\x1b[0m"] + [f"Line {i}" for i in range(2, 18)] + ["Tail A", "Tail B"])
        out = telemetry.truncate_error(raw, max_lines=7, head_lines=2)
        self.assertIn("Header 1", out)
        self.assertIn("lines omitted", out)
        self.assertIn("Tail B", out)
        self.assertNotIn("claude-code:", out)
        self.assertEqual(telemetry.truncate_error(" \n[claude-code: x]\n"), "(no error output recorded)")

        sid = "aaaaaaaa-1111-2222-3333-444444444444"
        num_id, _ = sessions.register_running_session(self.ws_dir, sid, "Prompt", "sonnet", run_token="t1", requested_model="sonnet")
        self.assertEqual(num_id, 1)
        self.assertTrue(sessions.update_session_pid(self.ws_dir, 1, 4242, run_token="t1"))
        self.assertFalse(sessions.update_session_pid(self.ws_dir, 1, 0, run_token="t1"))
        self.assertFalse(sessions.update_session_pid(self.ws_dir, 1, 4243, run_token="wrong"))

        sessions.finalize_session(self.ws_dir, sid, "Prompt", "<synthetic>", status="failed", existing_id=1, run_token="t1", requested_model="sonnet")
        self.assertEqual(sessions.resolve_session_entry(self.ws_dir, "1")["model"], "sonnet")
        self.assertFalse(sessions.update_session_pid(self.ws_dir, 1, 4244))

        fake_fail = make_fake_exec(
            self.tmp_dir, "claude_fail",
            "#!/bin/sh\nprintf '{\"type\":\"result\",\"subtype\":\"error\",\"is_error\":true,\"duration_ms\":50,\"num_turns\":1,\"session_id\":\"dddddddd-1111-2222-3333-444444444444\",\"modelUsage\":{\"<synthetic>\":{\"inputTokens\":0}},\"result\":\"429 upstream error\"}\\n'\nexit 1\n",
        )
        txt_proc = run_cli_subprocess(["--allow-unconfigured", "-C", self.ws_dir, "-m", "sonnet", "-q", "Fail"], env=self._clean_cli_env(CLAUDE_SUBAGENT_CLAUDE=fake_fail), check=False)
        self.assertEqual(txt_proc.returncode, 1)
        self.assertIn("sonnet (upstream error)", txt_proc.stdout)

    def test_ps_filtering_prune_help_and_strict_target_verbs(self):
        ws_a, ws_b = os.path.join(self.tmp_dir, "ws_a"), os.path.join(self.tmp_dir, "ws_b")
        os.makedirs(ws_a)
        os.makedirs(ws_b)
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        def ts(m):
            return (now_utc - datetime.timedelta(minutes=m)).strftime("%Y-%m-%dT%H:%M:%SZ")

        sessions.save_registry(ws_a, {"cwd": os.path.realpath(ws_a), "sessions": [
            {"id": 1, "session_id": "s-old", "title": "Old", "status": "completed", "model": "m1", "turns": 2, "updated_at": ts(60)},
            {"id": 2, "session_id": "s-dead", "title": "Dead", "status": "running", "pid": 999999, "model": "m2", "turns": 1, "updated_at": ts(20)},
            {"id": 3, "session_id": "s-start", "title": "Starting", "status": "running", "pid": None, "model": "m2", "turns": 1, "updated_at": ts(15)},
        ]})
        sessions.save_registry(ws_b, {"cwd": os.path.realpath(ws_b), "sessions": [
            {"id": 1, "session_id": "s-live", "title": "Live", "status": "running", "pid": os.getpid(), "model": "m3", "turns": 3, "updated_at": ts(5)},
            {"id": 2, "session_id": "s-fail", "title": "Fail", "status": "failed", "model": "m3", "turns": 1, "updated_at": ts(10)},
        ]})

        with patch.object(sessions, "_is_pid_alive", side_effect=lambda p: p == os.getpid()), \
                patch.object(sessions, "_pgid_alive", side_effect=lambda p: p == os.getpid()):
            self.assertEqual([s["session_id"] for s in sessions.list_all_sessions(sort_by="recent", limit=2)], ["s-live", "s-fail"])
            self.assertEqual([s["session_id"] for s in sessions.list_all_sessions(status="failed")], ["s-fail"])

            pruned = sessions.prune_stale_sessions(all_workspaces=True)
            self.assertEqual((pruned["checked"], pruned["pruned"], pruned["live"], pruned["untracked"]), (3, 1, 1, 1))
            self.assertEqual(sessions.resolve_session_entry(ws_a, "2")["status"], "interrupted")
            self.assertIsNone(sessions.resolve_session_entry(ws_a, "2")["pid"])
            self.assertEqual(sessions.resolve_session_entry(ws_a, "3")["status"], "running")
            self.assertEqual(sessions.resolve_session_entry(ws_b, "1")["status"], "running")

        env = self._clean_cli_env()
        self.assertEqual(len(json.loads(run_cli_subprocess(["ps", "-C", ws_b, "--status", "FAILED", "--json"], env=env).stdout)["sessions"]), 1)
        self.assertIn("No matching subagent sessions (0/2 shown)", run_cli_subprocess(["ps", "-C", ws_b, "--status", "stopped"], env=env).stdout)
        self.assertNotEqual(run_cli_subprocess(["ps", "-C", ws_b, "--status", "bogus"], env=env, check=False).returncode, 0)
        self.assertNotEqual(run_cli_subprocess(["ps", "-C", ws_b, "--limit", "-1"], env=env, check=False).returncode, 0)

        for verb in ("show", "stop", "rm", "close"):
            hp = run_cli_subprocess([verb, "--help"], env=env)
            self.assertEqual(hp.returncode, 0)
            self.assertIn(f"claude-subagent {verb}", hp.stdout)
        self.assertIn("unrecognized arguments: --bogus", run_cli_subprocess(["show", "1", "-C", ws_a, "--bogus"], env=env, check=False).stderr)

        with patch.object(cli, "get_sessions_data", side_effect=AssertionError("duplicate scan!")):
            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(subcommands.handle_sessions(["show", "1", "-C", ws_a, "--json"]), 0)
            self.assertEqual(json.loads(buf.getvalue())["session"]["session_id"], "s-old")

        # ps --prune and sessions prune CLI smoke
        sessions.save_registry(ws_a, {"cwd": os.path.realpath(ws_a), "sessions": [
            {"id": 1, "session_id": "s-dead2", "title": "Dead2", "status": "running", "pid": 999999, "model": "m1", "turns": 1},
        ]})
        ps_prune = run_cli_subprocess(["ps", "-C", ws_a, "--prune", "--json"], env=env)
        self.assertEqual(json.loads(ps_prune.stdout)["sessions"][0]["status"], "interrupted")
        self.assertEqual(json.loads(run_cli_subprocess(["sessions", "prune", "-C", ws_a, "--json"], env=env).stdout)["pruned"], 0)

    def test_leading_flag_dispatch_signal_exit_single_crouter_and_deleted_wt_fallback(self):
        fake_claude = make_fake_exec(self.tmp_dir, "claude_sentinel", "#!/bin/sh\necho SHOULD_NOT_RUN >&2\nexit 99\n")
        env = self._clean_cli_env(CLAUDE_SUBAGENT_CLAUDE=fake_claude)
        sid = "ffffffff-1111-2222-3333-444444444444"
        sessions.save_registry(self.ws_dir, {
            "cwd": os.path.realpath(self.ws_dir),
            "sessions": [{"id": 1, "session_id": sid, "title": "Target", "status": "completed", "model": "sonnet", "turns": 1}],
        })

        send_data = json.loads(run_cli_subprocess(["-C", self.ws_dir, "--allow-unconfigured", "--provider", "claude", "send", "1", "--dry-run", "hi"], env=env).stdout)
        self.assertEqual(send_data["sessionId"], sid)
        self.assertIn("--resume", send_data["command"])
        self.assertEqual(len(json.loads(run_cli_subprocess(["--json", "ps", "-C", self.ws_dir, "--limit", "5"], env=env).stdout)["sessions"]), 1)
        self.assertIn("sessionsSummary", json.loads(run_cli_subprocess(["--json", "doctor", "-C", self.ws_dir], env=env).stdout))

        bad_doc = run_cli_subprocess(["-C", self.ws_dir, "-q", "doctor"], env=env, check=False)
        self.assertNotEqual(bad_doc.returncode, 0)
        self.assertNotIn("SHOULD_NOT_RUN", bad_doc.stderr)

        wt_data = json.loads(run_cli_subprocess(["--allow-unconfigured", "-C", self.ws_dir, "--dry-run", "-w", "fix bug"], env=env).stdout)
        self.assertIn("--worktree", wt_data["command"])
        self.assertIn("fix bug", wt_data["command"])
        msg_data = json.loads(run_cli_subprocess(["--allow-unconfigured", "-C", self.ws_dir, "-m", "sonnet", "--dry-run", "explain ps"], env=env).stdout)
        self.assertIn("explain ps", msg_data["command"])

        # Negative POSIX signal -> interrupted, single find_crouter() call, PID warning on False
        with patch.object(cli, "load_config", return_value=None), \
                patch.object(cli, "find_crouter", return_value="") as fc_mock, \
                patch.object(cli, "build_command", return_value=["never-executed"]), \
                patch.object(cli, "get_git_head", return_value=None), \
                patch.object(cli, "update_session_pid", return_value=False), \
                patch.object(cli, "run_subprocess_streaming", side_effect=lambda cmd, cwd, timeout, on_line, on_start: (on_start(123), (-15, "", "Terminated"))[1]):
            stderr_buf = io.StringIO()
            with patch.object(sys, "stderr", stderr_buf):
                rc, out = cli.execute_subagent("Turn", cwd=self.ws_dir, resume="1", model="sonnet", allow_unconfigured=True, quiet=False, json_output=True)
        self.assertEqual(rc, 1)
        self.assertEqual(fc_mock.call_count, 1)
        self.assertEqual(json.loads(out)["status"], "interrupted")
        self.assertIn("failed to persist PID 123", stderr_buf.getvalue())

        # Deleted-worktree transcript fallback + Python 3.9 ISO timestamp normalization
        deleted_wt = os.path.join(self.ws_dir, ".claude", "worktrees", "gone-wt")
        proj_dir = Path(self.fake_home) / ".claude" / "projects" / telemetry._encode_claude_project_dir(os.path.abspath(deleted_wt))
        proj_dir.mkdir(parents=True, exist_ok=True)
        (proj_dir / f"{sid}.jsonl").write_text(json.dumps({"type": "assistant", "message": {"model": "claude-sonnet-4-6", "content": [{"type": "text", "text": "Saved"}]}}) + "\n", encoding="utf-8")
        rec = telemetry.recover_session_telemetry(self.ws_dir, sid, worktree_path=deleted_wt)
        self.assertTrue(rec["exists"])
        self.assertEqual(rec["model"], "claude-sonnet-4-6")

        self.assertEqual(sessions._parse_session_timestamp("2026-12-18T12:00:00.5z").microsecond, 500000)
        self.assertEqual(sessions._parse_session_timestamp("2026-12-18T12:00:00.123456789Z").microsecond, 123456)
        self.assertIsNotNone(sessions._parse_session_timestamp("2026-12-18 12:00"))

        # Single list_git_worktrees() call in resolve_git_outcome
        wt_dir = os.path.join(self.ws_dir, "wt1")
        os.makedirs(wt_dir, exist_ok=True)
        with patch.object(git_inspection, "list_git_worktrees", return_value=[{"path": wt_dir, "branch": None}]) as lwt, \
                patch.object(git_inspection, "get_git_changes", return_value=("", [])):
            git_inspection.resolve_git_outcome(self.ws_dir, True, {"is_git_repo": True, "base_head": "abc", "active_prior_wt": None, "wt_base_head": "abc", "pre_worktrees": [], "pre_git_snap": None}, payload={"worktreePath": wt_dir})
            self.assertEqual(lwt.call_count, 1)

    def test_unborn_head_git_inspection_and_run_delta(self):
        repo_dir = os.path.join(self.tmp_dir, "unborn_repo")
        os.makedirs(repo_dir, exist_ok=True)
        subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True)

        # 1. Unborn-HEAD repo (including runner.py's head_fn=cli.get_git_head path) reports untracked files
        baseline = git_inspection.capture_git_baseline(repo_dir, head_fn=cli.get_git_head)
        self.assertTrue(baseline["is_git_repo"])
        self.assertIsNone(baseline["base_head"])

        created_path = os.path.join(repo_dir, "hello.txt")
        with open(created_path, "w", encoding="utf-8") as f:
            f.write("hello\n")

        _, _, _, summary, files = git_inspection.resolve_git_outcome(repo_dir, None, baseline)
        self.assertIn("1 working-tree file(s) changed", summary)
        self.assertEqual(files, [("??", "hello.txt")])

        # 2. Pre-existing untracked file on an unborn-HEAD repo -> run-delta isolates only newly touched files
        baseline_dirty = git_inspection.capture_git_baseline(repo_dir, head_fn=cli.get_git_head)
        self.assertTrue(baseline_dirty["is_git_repo"])
        new_path = os.path.join(repo_dir, "run_touched.txt")
        with open(new_path, "w", encoding="utf-8") as f:
            f.write("touched\n")

        _, _, _, delta_summary, delta_files = git_inspection.resolve_git_outcome(repo_dir, None, baseline_dirty)
        self.assertIn("1 file(s) touched this run", delta_summary)
        self.assertIn("1 pre-existing dirty", delta_summary)
        self.assertEqual(delta_files, [("??", "run_touched.txt")])

        # 3. Unborn-HEAD repo where the subagent stages + creates initial commit -> reports commit summary
        commit_repo = os.path.join(self.tmp_dir, "unborn_commit_repo")
        os.makedirs(commit_repo, exist_ok=True)
        subprocess.run(["git", "init"], cwd=commit_repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=commit_repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=commit_repo, check=True, capture_output=True)

        baseline_commit = git_inspection.capture_git_baseline(commit_repo, head_fn=cli.get_git_head)
        self.assertTrue(baseline_commit["is_git_repo"])
        readme_path = os.path.join(commit_repo, "README.md")
        with open(readme_path, "w", encoding="utf-8") as f:
            f.write("# Init\nline2\n")
        subprocess.run(["git", "add", "README.md"], cwd=commit_repo, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "initial"], cwd=commit_repo, check=True, capture_output=True)

        _, _, _, commit_summary, commit_files = git_inspection.resolve_git_outcome(commit_repo, None, baseline_commit)
        self.assertIn("1 commit(s) (1 file(s), +2/-0)", commit_summary)
        self.assertEqual(commit_files, [])

        # 4. Non-git directory and custom stub head_fn returning None stay non-git
        non_git_dir = os.path.join(self.tmp_dir, "plain_dir")
        os.makedirs(non_git_dir, exist_ok=True)
        with open(os.path.join(non_git_dir, "notes.txt"), "w", encoding="utf-8") as f:
            f.write("plain\n")
        baseline_plain = git_inspection.capture_git_baseline(non_git_dir, head_fn=cli.get_git_head)
        self.assertFalse(baseline_plain["is_git_repo"])
        _, _, _, plain_summary, plain_files = git_inspection.resolve_git_outcome(non_git_dir, None, baseline_plain)
        self.assertEqual(plain_summary, "")
        self.assertEqual(plain_files, [])
        self.assertFalse(git_inspection.capture_git_baseline(repo_dir, head_fn=lambda _d: None)["is_git_repo"])

    def test_round2_ps_single_scan_resume_synthetic_json_errors_and_terminal_result(self):
        sid = "eeeeeeee-1111-2222-3333-444444444444"
        sessions.save_registry(self.ws_dir, {
            "cwd": os.path.realpath(self.ws_dir),
            "sessions": [{"id": 1, "session_id": sid, "title": "T1", "status": "completed", "model": "claude-sonnet-4-6", "turns": 1}],
        })

        # 1. Non-JSON ps scans registry/PIDs only once (no duplicate scan in subcommands.handle_sessions)
        with patch.object(sessions, "get_sessions_data", wraps=sessions.get_sessions_data) as gsd, \
                patch.object(sessions, "list_all_sessions", wraps=sessions.list_all_sessions) as las, \
                redirect_stdout(io.StringIO()):
            self.assertEqual(subcommands.handle_sessions(["list", "-C", self.ws_dir]), 0)
            self.assertEqual(subcommands.handle_sessions(["list", "--all", "-C", self.ws_dir]), 0)
        self.assertEqual(gsd.call_count, 1)
        self.assertEqual(las.call_count, 1)

        # 2. Turn 2 resume with requested_model=None hitting <synthetic> preserves prior model
        fake_syn = make_fake_exec(
            self.tmp_dir, "claude_syn",
            f"#!/bin/sh\nprintf '{{\"type\":\"result\",\"subtype\":\"error\",\"is_error\":true,\"duration_ms\":10,\"num_turns\":1,\"session_id\":\"{sid}\",\"modelUsage\":{{\"<synthetic>\":{{\"inputTokens\":0}}}},\"result\":\"429 capacity\"}}\\n'\nexit 1\n",
        )
        env_syn = self._clean_cli_env(CLAUDE_SUBAGENT_CLAUDE=fake_syn)
        res_md = run_cli_subprocess(["send", "1", "--allow-unconfigured", "-C", self.ws_dir, "-q", "Turn 2"], env=env_syn, check=False)
        self.assertEqual(res_md.returncode, 1)
        self.assertIn("claude-sonnet-4-6 (upstream error)", res_md.stdout)
        self.assertNotIn("<synthetic>", res_md.stdout)
        self.assertEqual(sessions.resolve_session_entry(self.ws_dir, "1")["model"], "claude-sonnet-4-6")

        res_json = run_cli_subprocess(["send", "1", "--allow-unconfigured", "-C", self.ws_dir, "--json", "-q", "Turn 3"], env=env_syn, check=False)
        self.assertEqual(json.loads(res_json.stdout)["route"]["model"], "claude-sonnet-4-6")

        # 3. --json errors for missing target / missing message on send & fork
        for argv in (["--json", "send"], ["--json", "send", "1"], ["--json", "fork"], ["--json", "fork", "1"]):
            err_proc = run_cli_subprocess(argv, env=env_syn, check=False)
            self.assertEqual(err_proc.returncode, 1)
            err_data = json.loads(err_proc.stdout)
            self.assertFalse(err_data["ok"])
            self.assertTrue(err_data["error"])

        # 4. Require terminal result event (standard --json and --raw-json)
        self.assertIsNone(cli.clean_output(json.dumps({"type": "system", "subtype": "init", "session_id": "pending"})))
        self.assertIsNone(cli.clean_output(json.dumps({"type": "assistant", "result": "not final"})))
        legacy = {"session_id": "legacy", "result": "done"}
        self.assertEqual(cli.clean_output(json.dumps(legacy)), legacy)

        fake_incomplete = make_fake_exec(
            self.tmp_dir, "claude_inc",
            "#!/bin/sh\necho '{\"type\":\"system\",\"subtype\":\"init\",\"session_id\":\"sid-inc\"}'\necho '{\"type\":\"assistant\",\"message\":{\"content\":[{\"type\":\"text\",\"text\":\"Working\"}]}}'\n",
        )
        env_inc = self._clean_cli_env(CLAUDE_SUBAGENT_CLAUDE=fake_incomplete)
        inc_proc = run_cli_subprocess(["--allow-unconfigured", "--json", "-p", "Run"], cwd=self.ws_dir, env=env_inc, check=False)
        self.assertEqual(inc_proc.returncode, 1)
        inc_data = json.loads(inc_proc.stdout)
        self.assertFalse(inc_data["ok"])
        self.assertEqual(inc_data["status"], "failed")
        self.assertIn("final result", inc_data["error"])

        raw_proc = run_cli_subprocess(["--allow-unconfigured", "--ephemeral", "--raw-json", "-p", "Run"], cwd=self.ws_dir, env=env_inc, check=False)
        self.assertEqual(raw_proc.returncode, 1)
        self.assertIn("sid-inc", raw_proc.stdout)

    def test_agent_model_precedence_crouter_provider_override_and_claude_config_dir(self):
        fake_crouter = make_fake_exec(
            self.tmp_dir, "crouter",
            "#!/bin/sh\n"
            "if [ \"$1\" = \"use\" ]; then echo 'openrouter'; exit 0; fi\n"
            "if [ \"$1\" = \"list\" ]; then\n"
            "  printf 'PROVIDER STATUS AUTH DEFAULT_MODEL ENDPOINT\\n'\n"
            "  printf 'ollama local none qwen-local:latest http://127.0.0.1:11435\\n'\n"
            "  printf 'openrouter ready env openrouter/fallback:free https://openrouter.ai/api\\n'\n"
            "  exit 0\n"
            "fi\n"
            "case \"$*\" in\n"
            "  *\"--plan\"*)\n"
            "    if [ \"$1\" = \"openrouter\" ]; then echo '{\"model\":\"planned/openrouter-model\"}'; exit 0; fi\n"
            "    if [ \"$1\" = \"gemini-web\" ]; then echo '{\"model\":\"gemini-4-neon\"}'; exit 0; fi\n"
            "    exit 1\n"
            "    ;;\n"
            "esac\n"
            "exit 0\n",
        )

        # 1. Direct build_command: forwards --model after -- when --agent is set (including via extra args),
        #    keeps passthrough --model unique and at the tail, and avoids redundant --model without --agent.
        cmd_agent = cli.build_command(
            prompt="sync", backend="crouter", provider="openrouter", model="m/explicit",
            agent="docs-syncer", crouter_path=fake_crouter,
        )
        sep = cmd_agent.index("--")
        self.assertEqual(cmd_agent[:sep], [fake_crouter, "openrouter", "--once", "--model", "m/explicit"])
        after = cmd_agent[sep + 1:]
        self.assertIn("--agent", after)
        self.assertEqual(after[after.index("--model") + 1], "m/explicit")

        cmd_no_agent = cli.build_command(
            prompt="hi", backend="crouter", provider="openrouter", model="alias-m", crouter_path=fake_crouter,
        )
        self.assertNotIn("--model", cmd_no_agent[cmd_no_agent.index("--") + 1:])

        cmd_extra_agent = cli.build_command(
            prompt="hi", backend="crouter", provider="openrouter", model="m/explicit",
            crouter_path=fake_crouter, extra_claude_args=["--agent", "docs-syncer"],
        )
        after_ea = cmd_extra_agent[cmd_extra_agent.index("--") + 1:]
        self.assertEqual(after_ea[after_ea.index("--model") + 1], "m/explicit")
        self.assertEqual(after_ea[-2:], ["--agent", "docs-syncer"])

        for extra_model in (["--model", "user/pin"], ["--model=user/pin"]):
            cmd_pin = cli.build_command(
                prompt="hi", backend="crouter", provider="openrouter", model="m/explicit",
                agent="docs-syncer", crouter_path=fake_crouter, extra_claude_args=extra_model,
            )
            after_pin = cmd_pin[cmd_pin.index("--") + 1:]
            self.assertEqual(sum(1 for t in after_pin if t == "--model" or t.startswith("--model=")), 1)
            self.assertEqual(after_pin[-len(extra_model):], extra_model)

            cmd_nat_pin = cli.build_command(
                prompt="hi", backend="native", model="sonnet", crouter_path="",
                claude_path="claude", extra_claude_args=extra_model,
            )
            self.assertEqual(sum(1 for t in cmd_nat_pin if t == "--model" or t.startswith("--model=")), 1)
            self.assertEqual(cmd_nat_pin[-len(extra_model):], extra_model)

        # 2. execute_subagent resolves crouter --plan (including aliases), list fallback, and active `crouter use`
        with temp_environ(CLAUDE_SUBAGENT_CROUTER=fake_crouter, CLAUDE_SUBAGENT_NO_CROUTER=None):
            # --provider openrouter --agent docs-syncer (no -m) -> resolves via --plan
            rc1, out1 = cli.execute_subagent(
                prompt="sync", cwd=self.ws_dir, provider="openrouter", agent="docs-syncer", dry_run=True,
            )
            self.assertEqual(rc1, 0)
            d1 = json.loads(out1)
            self.assertEqual(d1["model"], "planned/openrouter-model")
            after1 = d1["command"][d1["command"].index("--") + 1:]
            self.assertEqual(after1[after1.index("--model") + 1], "planned/openrouter-model")

            # --provider gemini-web -m neon --agent docs-syncer -> canonical alias from --plan
            rc2, out2 = cli.execute_subagent(
                prompt="sync", cwd=self.ws_dir, provider="gemini-web", model="neon", agent="docs-syncer", dry_run=True,
            )
            self.assertEqual(rc2, 0)
            d2 = json.loads(out2)
            self.assertEqual(d2["model"], "gemini-4-neon")
            self.assertEqual(d2["command"][:6], [fake_crouter, "gemini-web", "--once", "--model", "gemini-4-neon", "--"])
            after2 = d2["command"][6:]
            self.assertEqual(after2[after2.index("--model") + 1], "gemini-4-neon")

            # --provider ollama --agent docs-syncer (--plan fails -> falls back to `crouter list`)
            rc3, out3 = cli.execute_subagent(
                prompt="sync", cwd=self.ws_dir, provider="ollama", agent="docs-syncer", dry_run=True,
            )
            self.assertEqual(rc3, 0)
            d3 = json.loads(out3)
            self.assertEqual(d3["model"], "qwen-local:latest")
            after3 = d3["command"][d3["command"].index("--") + 1:]
            self.assertEqual(after3[after3.index("--model") + 1], "qwen-local:latest")

            # Unconfigured `crouter run` + --agent resolves active provider via `crouter use`
            rc4, out4 = cli.execute_subagent(
                prompt="sync", cwd=self.ws_dir, agent="docs-syncer", allow_unconfigured=True, dry_run=True,
            )
            self.assertEqual(rc4, 0)
            d4 = json.loads(out4)
            self.assertEqual(d4["model"], "planned/openrouter-model")
            self.assertIn("--model", d4["command"][d4["command"].index("--") + 1:])

            # Explicit passthrough -- --model skips crouter model probe
            with patch.object(cli, "resolve_crouter_model", side_effect=AssertionError("should not probe")):
                rc5, out5 = cli.execute_subagent(
                    prompt="sync", cwd=self.ws_dir, provider="openrouter", agent="docs-syncer",
                    extra_claude_args=["--model", "manual/pin"], dry_run=True,
                )
            self.assertEqual(rc5, 0)
            d5 = json.loads(out5)
            after5 = d5["command"][d5["command"].index("--") + 1:]
            self.assertEqual(after5[-2:], ["--model", "manual/pin"])

        # 3. --provider override without -m does not leak defaultRoute.model into <synthetic> fallback
        cli.save_config(cli.build_config_payload(backend="crouter", provider="openrouter", model="openrouter/default-m"))
        fake_fail = make_fake_exec(
            self.tmp_dir, "claude_syn_override",
            "#!/bin/sh\nprintf '{\"type\":\"result\",\"subtype\":\"error\",\"is_error\":true,\"duration_ms\":10,\"num_turns\":1,\"session_id\":\"cccccccc-1111-2222-3333-444444444444\",\"modelUsage\":{\"<synthetic>\":{\"inputTokens\":0}},\"result\":\"429 upstream\"}\\n'\nexit 1\n",
        )
        env_fail = self._clean_cli_env(CLAUDE_SUBAGENT_CLAUDE=fake_fail)
        ov_proc = run_cli_subprocess(["--provider", "claude", "-C", self.ws_dir, "-q", "Test"], env=env_fail, check=False)
        self.assertEqual(ov_proc.returncode, 1)
        self.assertIn("claude (upstream error)", ov_proc.stdout)
        self.assertNotIn("openrouter/default-m", ov_proc.stdout)

        # 4. CLAUDE_CONFIG_DIR is respected by both discover_environment and --role defaults
        custom_cfg = os.path.join(self.tmp_dir, "custom_claude_dir")
        os.makedirs(os.path.join(custom_cfg, "agents"), exist_ok=True)
        with open(os.path.join(custom_cfg, "agents", "workflow-researcher.md"), "w", encoding="utf-8") as f:
            f.write("---\nname: workflow-researcher\n---\n")
        with temp_environ(CLAUDE_CONFIG_DIR=custom_cfg, CLAUDE_SUBAGENT_NO_CROUTER="1"):
            env_info = cli.discover_environment(crouter_path="", claude_path="nonexistent-claude")
            self.assertIn("workflow-researcher", env_info["agents"])
            eff_agent, eff_tools = cli._resolve_role_defaults(role="research")
            self.assertEqual((eff_agent, eff_tools), ("workflow-researcher", None))

    def test_rm_latest_show_unknown_uuid_and_idle_stop_noop(self):
        # 1. `rm latest` stops a running entry and actually deletes its registry record
        sid = "dddddddd-1111-2222-3333-444444444444"
        cli.register_running_session(self.ws_dir, sid, "active task", "fake", pid=999999, run_token="tok1")
        with patch.object(cli, "_is_pid_alive", return_value=True), \
                patch.object(cli, "_terminate_pid_group", return_value=True) as kill_mock:
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli._handle_target_verb("delete", ["latest", "-C", self.ws_dir, "--json"], verb_name="rm")
        self.assertEqual(rc, 0)
        self.assertTrue(json.loads(buf.getvalue())["ok"])
        kill_mock.assert_called_once_with(999999, grace_sec=2.0)
        self.assertEqual(cli.load_registry(self.ws_dir)["sessions"], [])

        # 2. `show` and `rm` reject nonexistent long UUIDs instead of returning synthetic entries
        bogus_uuid = "99999999-9999-9999-9999-999999999999"
        show_proc = run_cli_subprocess(["show", bogus_uuid, "-C", self.ws_dir, "--json"], env=self._clean_cli_env(), check=False)
        self.assertEqual(show_proc.returncode, 1)
        self.assertFalse(json.loads(show_proc.stdout)["ok"])
        rm_proc = run_cli_subprocess(["rm", bogus_uuid, "-C", self.ws_dir, "--json"], env=self._clean_cli_env(), check=False)
        self.assertEqual(rm_proc.returncode, 1)
        self.assertFalse(json.loads(rm_proc.stdout)["ok"])

        # 3. `stop` on an already-idle session does not rewrite registry or bump updated_at
        cli.record_session(self.ws_dir, sid, "idle task", "fake")
        reg = cli.load_registry(self.ws_dir)
        reg["sessions"][0]["updated_at"] = "2020-01-01 00:00"
        cli.save_registry(self.ws_dir, reg)
        reg_path = cli.get_registry_path(self.ws_dir)
        mtime_before = os.stat(reg_path).st_mtime_ns
        res = cli.stop_session(self.ws_dir, "1")
        self.assertTrue(res["ok"])
        self.assertFalse(res["wasRunning"])
        self.assertEqual(cli.load_registry(self.ws_dir)["sessions"][0]["updated_at"], "2020-01-01 00:00")
        self.assertEqual(os.stat(reg_path).st_mtime_ns, mtime_before)

    def test_invalid_utf8_stream_and_subdir_git_delta(self):
        # 1. Invalid UTF-8 bytes in subprocess stdout under LC_ALL=C do not drop the final result
        fake_bin = make_fake_exec(
            self.tmp_dir, "claude_bad_utf8",
            "#!/bin/sh\nprintf 'raw \\377 byte\\n'\n"
            "printf '{\"type\":\"result\",\"subtype\":\"success\",\"is_error\":false,\"duration_ms\":5,\"num_turns\":1,\"session_id\":\"eeeeeeee-1111-2222-3333-444444444444\",\"model\":\"claude-sonnet\",\"result\":\"decoded ok\"}\\n'\n",
        )
        env = self._clean_cli_env(CLAUDE_SUBAGENT_CLAUDE=fake_bin, LC_ALL="C")
        proc = run_cli_subprocess(["--allow-unconfigured", "-C", self.ws_dir, "--json", "-q", "Test"], env=env, check=False)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr + proc.stdout)
        data = json.loads(proc.stdout)
        self.assertTrue(data["ok"])
        self.assertIn("decoded ok", data["report"])

        # 2. Subdirectory -C accurately detects run-delta edits on pre-existing dirty files + renames
        repo = os.path.join(self.tmp_dir, "sub_git_repo")
        sub = os.path.join(repo, "sub")
        os.makedirs(sub, exist_ok=True)
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True)
        a_file = os.path.join(sub, "a.txt")
        with open(a_file, "w", encoding="utf-8") as f:
            f.write("v1\n")
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
        with open(a_file, "w", encoding="utf-8") as f:
            f.write("v2 dirty before run\n")
        pre_snap = cli.snapshot_git_state(sub)
        self.assertIsNotNone(pre_snap)
        self.assertIsNotNone(pre_snap["sub/a.txt"][2])
        with open(a_file, "w", encoding="utf-8") as f:
            f.write("v3 edited during run with longer content\n")
        summary, files = cli.get_git_changes(sub, base_head=cli.get_git_head(sub), pre_snapshot=pre_snap)
        self.assertIn("1 file(s) touched this run", summary)
        self.assertEqual(files, [("M", "sub/a.txt")])

    def test_send_trailing_resume_relative_config_json_errors_and_install_sh(self):
        # 1. `send "msg" -r 1` preserves prompt when -r/-c trails the prompt
        sid = "ffffffff-1111-2222-3333-444444444444"
        cli.record_session(self.ws_dir, sid, "initial", "claude-sonnet")
        send_proc = run_cli_subprocess(
            ["send", "follow up text", "-r", "1", "-C", self.ws_dir, "--allow-unconfigured", "--dry-run"],
            env=self._clean_cli_env(),
            check=False,
        )
        self.assertEqual(send_proc.returncode, 0, msg=send_proc.stderr + send_proc.stdout)
        send_data = json.loads(send_proc.stdout)
        self.assertEqual(send_data["sessionId"], sid)
        self.assertEqual(send_data["command"][send_data["command"].index("-p") + 1], "follow up text")

        # 2. Bare relative CLAUDE_SUBAGENT_CONFIG succeeds without FileNotFoundError
        rel_env = self._clean_cli_env(CLAUDE_SUBAGENT_CONFIG="rel_cfg.json")
        rel_proc = subprocess.run(
            [sys.executable, BIN_PATH, "setup", "--backend", "native", "--provider", "claude", "--json"],
            cwd=self.tmp_dir, env=rel_env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(rel_proc.returncode, 0, msg=rel_proc.stderr + rel_proc.stdout)
        self.assertTrue(os.path.isfile(os.path.join(self.tmp_dir, "rel_cfg.json")))

        # 3. `setup --scenario bad --json` and non-SETUP_REQUIRED RuntimeError honor --json
        bad_sc = run_cli_subprocess(
            ["setup", "--scenario", "missing_equals", "--json"], env=self._clean_cli_env(), check=False,
        )
        self.assertEqual(bad_sc.returncode, 1)
        self.assertFalse(json.loads(bad_sc.stdout)["ok"])

        with patch.object(cli, "resolve_effective_route", side_effect=RuntimeError("route boom")):
            rc_err, out_err = cli.execute_subagent(prompt="hi", cwd=self.ws_dir, json_output=True)
        self.assertEqual(rc_err, 1)
        err_obj = json.loads(out_err)
        self.assertFalse(err_obj["ok"])
        self.assertIn("route boom", err_obj["error"])

        # 4. install.sh honors CLAUDE_CONFIG_DIR and validates missing option values
        inst_bin = os.path.join(self.tmp_dir, "inst_bin")
        inst_claude_cfg = os.path.join(self.tmp_dir, "inst_claude_cfg")
        inst_env = os.environ.copy()
        inst_env["CLAUDE_CONFIG_DIR"] = inst_claude_cfg
        inst_ok = subprocess.run(
            ["bash", str(REPO_ROOT / "install.sh"), "--bin-dir", inst_bin, "--agents"],
            env=inst_env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(inst_ok.returncode, 0, msg=inst_ok.stderr + inst_ok.stdout)
        self.assertTrue(os.path.isfile(os.path.join(inst_claude_cfg, "agents", "workflow-reviewer.md")))
        inst_bad = subprocess.run(
            ["bash", str(REPO_ROOT / "install.sh"), "--bin-dir"],
            env=inst_env, capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(inst_bad.returncode, 0)
        self.assertIn("--bin-dir requires a value", inst_bad.stderr)

    def test_negative_nan_inf_cli_flags_exit_2(self):
        bad_cases = [
            ["--timeout", "-1", "-p", "hi"],
            ["--max-output-chars", "-1", "-p", "hi"],
            ["ps", "--limit", "-1"],
            ["--budget", "-1", "-p", "hi"],
            ["--budget", "nan", "-p", "hi"],
            ["--budget", "inf", "-p", "hi"],
        ]
        for argv in bad_cases:
            proc = run_cli_subprocess(argv, env=self._clean_cli_env(), check=False)
            self.assertEqual(proc.returncode, 2, msg=f"argv={argv} stdout={proc.stdout} stderr={proc.stderr}")

    def test_broken_pipe_in_cli_main_exits_zero(self):
        buf = io.StringIO()
        with patch.object(sys, "argv", ["claude-subagent", "--version"]), \
                redirect_stdout(buf), \
                patch("builtins.print", side_effect=BrokenPipeError("pipe closed")):
            with self.assertRaises(SystemExit) as ctx:
                cli.main()
            self.assertEqual(ctx.exception.code, 0)

    def test_probe_command_stdout_timeout_returns_none(self):
        from claude_subagent import configuration

        with patch.object(configuration.subprocess, "run", side_effect=subprocess.TimeoutExpired(cmd=["probe"], timeout=1)):
            self.assertIsNone(configuration._probe_command_stdout(["probe"], timeout=1))

    def test_recover_session_telemetry_handles_truncated_jsonl(self):
        projects_root = os.path.join(self.fake_home, ".claude", "projects")
        sid = "11111111-2222-3333-4444-555555555555"
        encoded = telemetry._encode_claude_project_dir(os.path.realpath(self.ws_dir))
        proj_dir = os.path.join(projects_root, encoded)
        os.makedirs(proj_dir, exist_ok=True)
        transcript = os.path.join(proj_dir, f"{sid}.jsonl")
        lines = [
            json.dumps({"type": "cost-state", "modelUsage": {"claude-sonnet-4-5": {"inputTokens": 10}}}),
            json.dumps({
                "type": "assistant",
                "message": {"model": "claude-sonnet-4-5", "content": [{"type": "text", "text": "working"}]},
            }),
            "{\"type\": \"assistant\", \"message\": {\"model\": \"truncated",
        ]
        with open(transcript, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")

        recovered = telemetry.recover_session_telemetry(self.ws_dir, sid, claude_projects_dir=projects_root)
        self.assertTrue(recovered.get("exists"))
        self.assertEqual(recovered.get("model"), "claude-sonnet-4-5")
        self.assertEqual(recovered.get("num_turns"), 1)

    def test_file_storage_locking_and_reset_config_behavior(self):
        from claude_subagent import configuration, file_storage

        cfg_path = os.path.join(self.tmp_dir, "cfg_reset", "config.json")
        with temp_environ(CLAUDE_SUBAGENT_CONFIG=cfg_path):
            self.assertFalse(configuration.reset_config())
            self.assertTrue(os.path.isfile(cfg_path + ".lock"))
            saved = configuration.save_config(configuration.build_config_payload(backend="native", provider="claude"))
            self.assertEqual(saved, cfg_path)
            self.assertIsNotNone(configuration.load_config())
            self.assertTrue(configuration.reset_config())
            self.assertIsNone(configuration.load_config())
            self.assertFalse(os.path.exists(cfg_path))

        lock_path = os.path.join(self.tmp_dir, "locks", "test.json.lock")
        with file_storage._file_lock(lock_path, exclusive=True):
            self.assertTrue(os.path.isfile(lock_path))
            # Verify non-blocking contention from a second fd/process-equivalent check
            probe_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                import fcntl
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(probe_fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            finally:
                os.close(probe_fd)
        with file_storage._file_lock(lock_path, exclusive=False):
            self.assertTrue(os.path.isfile(lock_path))

        bad_json = os.path.join(self.tmp_dir, "bad.json")
        with open(bad_json, "w", encoding="utf-8") as fh:
            fh.write("{not valid json")
        self.assertIsNone(file_storage._read_json_dict(bad_json))
        self.assertIsNone(file_storage._read_json_dict(os.path.join(self.tmp_dir, "missing.json")))

    def test_session_count_consistency_across_registry_and_text(self):
        ws_a = os.path.join(self.tmp_dir, "cnt_a")
        ws_b = os.path.join(self.tmp_dir, "cnt_b")
        os.makedirs(ws_a)
        os.makedirs(ws_b)
        sessions.save_registry(ws_a, {
            "cwd": os.path.realpath(ws_a),
            "sessions": [
                {"id": 1, "session_id": "c-live", "title": "Live", "status": "running", "pid": os.getpid(), "model": "m", "turns": 1},
                {"id": 2, "session_id": "c-stale", "title": "Stale", "status": "running", "pid": 999999, "model": "m", "turns": 1},
                {"id": 3, "session_id": "c-done", "title": "Done", "status": "completed", "model": "m", "turns": 1},
            ],
        })
        sessions.save_registry(ws_b, {
            "cwd": os.path.realpath(ws_b),
            "sessions": [
                {"id": 1, "session_id": "c-intr", "title": "Intr", "status": "interrupted", "model": "m", "turns": 1},
            ],
        })
        with patch.object(sessions, "_is_pid_alive", side_effect=lambda p: p == os.getpid()), \
                patch.object(sessions, "_pgid_alive", side_effect=lambda p: p == os.getpid()):
            all_rows = sessions.list_all_sessions()
            counts = sessions.count_session_statuses(all_rows)
            self.assertEqual(counts, {"liveRunning": 1, "staleRunning": 1, "interrupted": 2})
            text = sessions.get_sessions_text(ws_a, show_all=True)
            self.assertIn("showing 4/4 | live running: 1 | stale running: 1", text)
            ws_rows = sessions.get_sessions_data(ws_a)
            ws_counts = sessions.count_session_statuses(ws_rows)
            self.assertEqual(ws_counts, {"liveRunning": 1, "staleRunning": 1, "interrupted": 1})


if __name__ == "__main__":
    unittest.main()
