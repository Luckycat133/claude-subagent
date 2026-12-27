import ast
import inspect
import json
import os
import shutil
import subprocess
import sys
import time
import unittest
from pathlib import Path

from support import (
    PARENT_ENV_KEYS,
    REPO_ROOT,
    SRC_DIR,
    create_exec_capable_tempdir,
    init_git_repo,
    make_fake_exec,
    temp_environ,
)

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from claude_subagent import __version__, cli

REPO_ROOT_STR = str(REPO_ROOT)
SRC_DIR_STR = str(SRC_DIR)



class TestClaudeSubagent(unittest.TestCase):

    def setUp(self):
        self.tmp_dir = create_exec_capable_tempdir()
        self.orig_state_dir = os.environ.get("CLAUDE_SUBAGENT_STATE_DIR")
        self.orig_config_path = os.environ.get("CLAUDE_SUBAGENT_CONFIG")
        self.orig_parent_env = {k: os.environ.pop(k, None) for k in PARENT_ENV_KEYS}
        os.environ["CLAUDE_SUBAGENT_STATE_DIR"] = os.path.join(self.tmp_dir, "state")
        os.environ["CLAUDE_SUBAGENT_CONFIG"] = os.path.join(self.tmp_dir, "config", "config.json")



    def tearDown(self):
        for key, prev in (
            ("CLAUDE_SUBAGENT_STATE_DIR", self.orig_state_dir),
            ("CLAUDE_SUBAGENT_CONFIG", self.orig_config_path),
            *self.orig_parent_env.items(),
        ):
            if prev is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = prev
        shutil.rmtree(self.tmp_dir, ignore_errors=True)



    def _make_fake_exec(self, name: str, body: str = "#!/bin/sh\nexit 0\n") -> str:
        return make_fake_exec(self.tmp_dir, name, body)



    def _clean_cli_env(self, **extra) -> dict:
        env = {k: v for k, v in os.environ.items() if k not in PARENT_ENV_KEYS}
        env["CLAUDE_SUBAGENT_NO_CROUTER"] = "1"
        env["CLAUDE_SUBAGENT_CONFIG"] = os.environ["CLAUDE_SUBAGENT_CONFIG"]
        env["CLAUDE_SUBAGENT_STATE_DIR"] = os.environ["CLAUDE_SUBAGENT_STATE_DIR"]
        env.update(extra)
        return env


    def test_version_matches_semver(self):
        self.assertRegex(__version__, r"^\d+\.\d+\.\d+$")
        major, minor, patch_num = (int(part) for part in __version__.split("."))
        self.assertEqual(major, 0, "Governance rule: package version must stay strictly < 1.0.0")
        self.assertGreaterEqual((minor, patch_num), (1, 0))
        pyproject = os.path.join(REPO_ROOT_STR, "pyproject.toml")
        with open(pyproject, encoding="utf-8") as f:
            self.assertIn(f'version = "{__version__}"', f.read())
        changelog = os.path.join(REPO_ROOT_STR, "CHANGELOG.md")
        with open(changelog, encoding="utf-8") as f:
            self.assertIn(f"## [{__version__}]", f.read())
        llms_txt = os.path.join(REPO_ROOT_STR, "llms.txt")
        with open(llms_txt, encoding="utf-8") as f:
            self.assertIn(f"v{__version__}", f.read())


    def test_python39_syntax_and_runtime_default_contracts(self):
        # Verify default runtime invariants: no 300s timeout cap, no report char/line cap
        exec_sig = inspect.signature(cli.execute_subagent)
        self.assertIsNone(exec_sig.parameters["timeout"].default)
        self.assertIsNone(exec_sig.parameters["max_output_chars"].default)
        rep_sig = inspect.signature(cli.format_delivery_report)
        self.assertIsNone(rep_sig.parameters["max_lines"].default)
        self.assertIsNone(rep_sig.parameters["max_chars"].default)

        # Verify all Python files avoid 3.10+ match/case, PEP 604 `X | Y` annotations, and 3.11+ datetime.UTC
        py_roots = [
            Path(REPO_ROOT_STR) / "src",
            Path(REPO_ROOT_STR) / "scripts",
            Path(REPO_ROOT_STR) / "tests",
            Path(REPO_ROOT_STR) / "bin" / "claude-subagent",
        ]
        py_files = []
        for root in py_roots:
            if root.is_file():
                py_files.append(root)
            else:
                py_files.extend(sorted(root.rglob("*.py")))
        self.assertGreaterEqual(len(py_files), 12)

        match_cls = getattr(ast, "Match", ())
        for py_file in py_files:
            source = py_file.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(py_file))
            has_future_annotations = any(
                isinstance(node, ast.ImportFrom)
                and node.module == "__future__"
                and any(alias.name == "annotations" for alias in node.names)
                for node in tree.body
            )
            for node in ast.walk(tree):
                if match_cls and isinstance(node, match_cls):
                    self.fail(f"Python 3.10+ match/case found in {py_file}")
                if isinstance(node, ast.Attribute) and node.attr == "UTC":
                    self.fail(f"Python 3.11+ datetime.UTC found in {py_file}; use timezone.utc")
                if not has_future_annotations and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    annotations = [node.returns] + [
                        arg.annotation
                        for arg in (
                            list(node.args.posonlyargs)
                            + list(node.args.args)
                            + list(node.args.kwonlyargs)
                            + ([node.args.vararg] if node.args.vararg else [])
                            + ([node.args.kwarg] if node.args.kwarg else [])
                        )
                    ]
                    for ann in annotations:
                        if ann is not None and any(
                            isinstance(sub, ast.BinOp) and isinstance(sub.op, ast.BitOr)
                            for sub in ast.walk(ann)
                        ):
                            self.fail(f"PEP 604 `X | Y` annotation without __future__ in {py_file}")


    def test_preassigned_session_id_and_transcript_recovery(self):
        cmd_new = cli.build_command(
            prompt="hi", backend="native", session_id="11111111-2222-3333-4444-555555555555",
            crouter_path="", claude_path="claude",
        )
        self.assertIn("--session-id", cmd_new)
        self.assertIn("11111111-2222-3333-4444-555555555555", cmd_new)

        cmd_res = cli.build_command(
            prompt="hi", backend="native", resume_uuid="11111111-2222-3333-4444-555555555555",
            session_id="99999999-2222-3333-4444-555555555555",
            crouter_path="", claude_path="claude",
        )
        self.assertIn("--resume", cmd_res)
        self.assertNotIn("--session-id", cmd_res)

        fake_projects = os.path.join(self.tmp_dir, "claude_projects")
        ws = os.path.join(self.tmp_dir, "demo_repo")
        os.makedirs(ws)
        proj_dir = os.path.join(fake_projects, cli._encode_claude_project_dir(ws))
        os.makedirs(proj_dir)
        sid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        jsonl_path = os.path.join(proj_dir, f"{sid}.jsonl")
        entries = [
            {"type": "assistant", "message": {"model": "nvidia/nemotron-3.5-super-vl:free", "content": [{"type": "text", "text": "Reading files"}]}},
            {"type": "assistant", "message": {"model": "nvidia/nemotron-3.5-super-vl:free", "content": [{"type": "tool_use", "name": "Bash", "input": {"command": "pytest -q"}}]}},
            {"type": "cost-state", "modelUsage": {"nvidia/nemotron-3.5-super-vl:free": {"inputTokens": 100}}},
        ]
        with open(jsonl_path, "w", encoding="utf-8") as f:
            f.writelines(json.dumps(e) + "\n" for e in entries)

        rec = cli.recover_session_telemetry(ws, sid, claude_projects_dir=fake_projects)
        self.assertTrue(rec.get("exists"))
        self.assertEqual(rec.get("model"), "nvidia/nemotron-3.5-super-vl:free")
        self.assertEqual(rec.get("num_turns"), 2)
        self.assertIn("Tool `Bash`: pytest -q", rec.get("last_activity", ""))


    def test_delivery_report_uncut_by_default_and_optional_cap(self):
        long_text = "\n".join(f"Line {i}: details about change {i}" for i in range(400))
        uncut = cli.format_delivery_report(long_text)
        self.assertIn("Line 0: details about change 0", uncut)
        self.assertIn("Line 399: details about change 399", uncut)
        self.assertNotIn("capped", uncut)

        capped = cli.format_delivery_report(long_text, max_chars=500)
        self.assertIn("Delivery report capped", capped)
        self.assertNotIn("Line 399", capped)


    def test_default_timeout_is_unlimited(self):
        rc, out, _ = cli.run_subprocess_streaming(["sh", "-c", 'printf "ok"'], cwd=self.tmp_dir, timeout=None)
        self.assertEqual(rc, 0)
        self.assertEqual(out, "ok")
        rc2, out2, _ = cli.run_subprocess_streaming(["sh", "-c", 'printf "ok0"'], cwd=self.tmp_dir, timeout=0)
        self.assertEqual(rc2, 0)
        self.assertEqual(out2, "ok0")


    def test_first_run_setup_gate_and_persistent_config(self):
        rc, out = cli.execute_subagent(prompt="hello", cwd=self.tmp_dir, dry_run=True)
        self.assertEqual(rc, cli.EXIT_SETUP_REQUIRED)
        self.assertIn("SETUP_REQUIRED", out)

        fake_crouter = self._make_fake_exec("crouter")
        with temp_environ(CLAUDE_SUBAGENT_CROUTER=fake_crouter):
            rc_setup = cli.handle_setup([
                "--backend", "crouter",
                "--provider", "openrouter",
                "--model", "nvidia/nemotron-3.5-super-vl:free",
                "--delegation-mode", "proactive",
                "--usage-policy", "Unified default; remind user before special cases.",
                "--scenario", "video-watcher=openrouter:nvidia/nemotron-3.5-super-vl:free",
            ])
            self.assertEqual(rc_setup, 0)

            cfg = cli.load_config()
            self.assertIsNotNone(cfg)
            self.assertEqual(cfg["defaultRoute"]["provider"], "openrouter")
            self.assertEqual(cfg["defaultRoute"]["model"], "nvidia/nemotron-3.5-super-vl:free")
            self.assertEqual(
                cfg["policies"]["usagePolicy"],
                "Unified default; remind user before special cases.",
            )
            self.assertIn("video-watcher", cfg["policies"]["scenarioOverrides"])

            rc_def, out_def = cli.execute_subagent(prompt="hello", cwd=self.tmp_dir, dry_run=True)
            self.assertEqual(rc_def, 0)
            info_def = json.loads(out_def)
            self.assertEqual(info_def["routeSource"], "config-default")
            self.assertEqual(
                info_def["command"][:6],
                [fake_crouter, "openrouter", "--once", "--model", "nvidia/nemotron-3.5-super-vl:free", "--"],
            )

            rc_sc, out_sc = cli.execute_subagent(
                prompt="watch clip", cwd=self.tmp_dir, agent="video-watcher", dry_run=True
            )
            self.assertEqual(rc_sc, 0)
            self.assertEqual(json.loads(out_sc)["routeSource"], "config-scenario(video-watcher)")

            self.assertTrue(cli.reset_config())
            self.assertIsNone(cli.load_config())


    def test_crouter_list_parser(self):
        sample = (
            "PROVIDER               STATUS  AUTH        DEFAULT MODEL                  ENDPOINT\n"
            "ollama                 local   none        qwen3.8:27b-dflash             http://127.0.0.1:11435\n"
            "openrouter             ready   env         nvidia/nemotron-3.5-super-vl:free https://openrouter.ai/api\n"
            "\n26 of 36 providers have no credential yet\n"
        )
        parsed = cli._parse_crouter_list(sample)
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[1]["provider"], "openrouter")
        self.assertEqual(parsed[1]["defaultModel"], "nvidia/nemotron-3.5-super-vl:free")


    def test_delivery_output_header_and_footer_convention(self):
        outcome = {
            "success": True,
            "final_status": "completed",
            "numeric_id": 7,
            "session_uuid": "11111111-2222-3333-4444-555555555555",
            "display_title": "Fix auth race",
            "target_cwd": self.tmp_dir,
            "worktree_path": None,
            "worktree_branch": None,
            "route_source": "config-default",
            "eff_backend": "native",
            "eff_provider": None,
            "requested_model": "claude-sonnet-4-5",
            "prior_model": None,
            "actual_model": "claude-sonnet-4-5",
            "eff_strict_mcp": False,
            "chrome": None,
            "effort": None,
            "elapsed_sec": 1.2,
            "payload": {"duration_ms": 1200, "num_turns": 1, "total_cost_usd": 0.01},
            "effective_turns": 1,
            "git_summary": "",
            "git_files": [],
            "result_text": "Fixed the race condition.",
            "max_output_chars": None,
            "last_activity": None,
            "error_blob": "",
        }
        from unittest import mock

        with mock.patch("os.getcwd", return_value=self.tmp_dir):
            md_same = cli.render_run_output(outcome, json_output=False)
        first_line = md_same.splitlines()[0]
        self.assertIn("Fix auth race", first_line)
        self.assertNotIn("Session #7", first_line)
        self.assertEqual(
            md_same.splitlines()[-1],
            "ref: #7 (follow-up: `claude-subagent send 7`)",
        )

        with mock.patch("os.getcwd", return_value="/tmp/other-cwd"):
            md_diff = cli.render_run_output(outcome, json_output=False)
        self.assertEqual(
            md_diff.splitlines()[-1],
            f"ref: #7 (follow-up: `claude-subagent send 7 -C {self.tmp_dir}`)",
        )

        env = json.loads(cli.render_run_output(outcome, json_output=True))
        self.assertEqual(env["session"]["id"], 7)


    def test_build_command_native_without_crouter(self):
        cmd = cli.build_command(
            prompt="hello", backend="native", model="sonnet",
            crouter_path="", claude_path="/usr/local/bin/claude",
        )
        self.assertEqual(cmd[0], "/usr/local/bin/claude")
        self.assertIn("--model", cmd)
        self.assertIn("sonnet", cmd)
        self.assertNotIn("run", cmd)

        with self.assertRaises(ValueError):
            cli.build_command(
                prompt="hello", provider="openrouter",
                crouter_path="", claude_path="/usr/local/bin/claude",
            )


    def test_directory_named_crouter_is_ignored_safely(self):
        fake_dir = os.path.join(self.tmp_dir, "crouter")
        os.makedirs(fake_dir, mode=0o755)
        with temp_environ(CLAUDE_SUBAGENT_CROUTER=fake_dir, CLAUDE_SUBAGENT_NO_CROUTER=None):
            self.assertEqual(cli.find_crouter(), "")
            env_info = cli.discover_environment(crouter_path=fake_dir, claude_path="nonexistent-claude-bin")
            self.assertFalse(env_info["crouter"]["installed"])
            cmd = cli.build_command(prompt="hello", crouter_path=fake_dir, claude_path="/usr/local/bin/claude")
            self.assertEqual(cmd[0], "/usr/local/bin/claude")


    def test_build_command_with_crouter(self):
        fake_crouter = self._make_fake_exec("crouter")

        cmd_default = cli.build_command(prompt="hello", crouter_path=fake_crouter)
        self.assertEqual(cmd_default[:3], [fake_crouter, "run", "--"])

        cmd_model = cli.build_command(prompt="hello", model="qwen3", crouter_path=fake_crouter)
        self.assertEqual(cmd_model[:6], [fake_crouter, "run", "--once", "--model", "qwen3", "--"])

        cmd_prov = cli.build_command(prompt="hello", provider="openrouter", model="free-m", crouter_path=fake_crouter)
        self.assertEqual(cmd_prov[:6], [fake_crouter, "openrouter", "--once", "--model", "free-m", "--"])

        cmd_claude = cli.build_command(
            prompt="hello", backend="native", provider="claude", model="sonnet",
            crouter_path=fake_crouter, claude_path="/usr/local/bin/claude",
        )
        self.assertEqual(cmd_claude[0], "/usr/local/bin/claude")
        self.assertIn("--model", cmd_claude)
        self.assertIn("sonnet", cmd_claude)


    def test_build_command_claude_21_flags(self):
        cmd = cli.build_command(
            prompt="audit",
            backend="native",
            agent="workflow-reviewer",
            effort="high",
            title="Review Auth",
            strict_mcp=True,
            bare=False,
            allowed_tools="coding",
            disallowed_tools="WebFetch",
            add_dirs=[self.tmp_dir],
            append_system_prompt="Stay focused",
            permission_mode="acceptEdits",
            worktree="feat-auth",
            budget="0.50",
            crouter_path="",
            claude_path="claude",
        )
        for expected in (
            "--agent", "workflow-reviewer", "--effort", "high", "-n", "Review Auth",
            "--strict-mcp-config", "--tools", "Bash,Edit,Read,Write,Grep,Glob",
            "--disallowedTools", "WebFetch", "--add-dir", "--append-system-prompt",
            "acceptEdits", "--worktree", "feat-auth", "--max-budget-usd", "0.50",
        ):
            self.assertIn(expected, cmd)
        self.assertNotIn("--bare", cmd)


    def test_prompt_resolution_long_file_and_stdin(self):
        long_prompt = "a" * 3000
        self.assertEqual(cli.resolve_prompt_input(long_prompt), long_prompt)

        pfile = os.path.join(self.tmp_dir, "brief.txt")
        with open(pfile, "w", encoding="utf-8") as f:
            f.write("from file\nline 2")
        self.assertEqual(cli.resolve_prompt_input(pfile), "from file\nline 2")
        with open(pfile, "w", encoding="utf-8") as f:
            f.write("  {}\n")
        self.assertEqual(cli.resolve_prompt_input(pfile), "  {}\n")
        self.assertEqual(cli.resolve_json_schema_input(pfile), "{}")
        self.assertEqual(cli.resolve_json_schema_input("  {}  "), "  {}  ")
        with open(pfile, "w", encoding="utf-8"):
            pass
        self.assertEqual(cli.resolve_prompt_input(pfile), "")
        self.assertEqual(cli.resolve_json_schema_input(pfile), "")

        res = subprocess.run(
            [
                sys.executable, "-c",
                (f"import sys; sys.path.insert(0, {SRC_DIR_STR!r}); from claude_subagent import cli; "
                "assert cli.resolve_prompt_input('-') == 'stdin\\nprompt'"),
            ],
            input="stdin\nprompt", text=True, check=True,
        )
        self.assertEqual(res.returncode, 0)


    def test_session_lifecycle_and_concurrency(self):
        ws = os.path.join(self.tmp_dir, "ws")
        os.makedirs(ws)

        worker_code = (
            f"import sys; sys.path.insert(0, {SRC_DIR_STR!r}); from claude_subagent import cli; "
            "idx = int(sys.argv[2]); "
            "cli.record_session(sys.argv[1], f'uuid-worker-{idx:02d}-000000000000', "
            "f'Task {idx}', 'claude-sonnet', custom_title=f'Worker {idx}')"
        )
        procs = [subprocess.Popen([sys.executable, "-c", worker_code, ws, str(i)]) for i in range(8)]
        rcs = [p.wait(timeout=15) for p in procs]
        self.assertTrue(all(rc == 0 for rc in rcs), rcs)

        reg = cli.load_registry(ws)
        self.assertEqual(len(reg["sessions"]), 8)
        self.assertEqual(sorted(s["id"] for s in reg["sessions"]), list(range(1, 9)))

        uuid1, num1, title1 = cli.resolve_session(ws, "#1")
        self.assertEqual(num1, 1)
        self.assertTrue(uuid1.startswith("uuid-worker-"))
        self.assertTrue(title1.startswith("Worker "))

        self.assertTrue(cli.delete_session(ws, "#1"))
        self.assertFalse(cli.delete_session(ws, "#999"))
        self.assertEqual(len(cli.load_registry(ws)["sessions"]), 7)

        self.assertEqual(cli.clear_sessions(ws), 7)
        self.assertEqual(cli.load_registry(ws)["sessions"], [])


    def test_git_worktree_and_dirty_tree_delta(self):
        repo = os.path.join(self.tmp_dir, "repo")
        init_git_repo(repo, {"a.txt": "v1\n"})

        with open(os.path.join(repo, "a.txt"), "w", encoding="utf-8") as f:
            f.write("v2 dirty\n")
        pre_snap = cli.snapshot_git_state(repo)
        base_head = cli.get_git_head(repo)

        s_empty, f_empty = cli.get_git_changes(repo, base_head=base_head, pre_snapshot=pre_snap)
        self.assertEqual((s_empty, f_empty), ("", []))

        with open(os.path.join(repo, "new.txt"), "w", encoding="utf-8") as f:
            f.write("added\n")
        s_delta, f_delta = cli.get_git_changes(repo, base_head=base_head, pre_snapshot=pre_snap)
        self.assertIn("1 file(s) touched this run (1 pre-existing dirty)", s_delta)
        self.assertEqual(f_delta, [("??", "new.txt")])

        pre_wt = cli.list_git_worktrees(repo)
        wt_dir = os.path.join(repo, ".claude", "worktrees", "wt-demo")
        os.makedirs(os.path.dirname(wt_dir), exist_ok=True)
        subprocess.run(["git", "worktree", "add", "-q", "-b", "worktree-wt-demo", wt_dir], cwd=repo, check=True)

        with open(os.path.join(wt_dir, "a.txt"), "a", encoding="utf-8") as f:
            f.write("wt commit\n")
        subprocess.run(["git", "add", "a.txt"], cwd=wt_dir, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "subagent commit"], cwd=wt_dir, check=True)
        with open(os.path.join(wt_dir, "b.txt"), "w", encoding="utf-8") as f:
            f.write("untracked\n")

        det_path, det_branch = cli.detect_worktree_info(repo, "wt-demo", pre_wt)
        self.assertEqual(os.path.realpath(det_path), os.path.realpath(wt_dir))
        self.assertEqual(det_branch, "worktree-wt-demo")

        wt_summary, wt_files = cli.get_git_changes(det_path, base_head=base_head)
        self.assertIn("1 commit(s)", wt_summary)
        self.assertIn("1 working-tree file(s) changed", wt_summary)
        self.assertIn(("??", "b.txt"), wt_files)


    def test_tmux_stripping_and_timeout_kills_process_group(self):
        with temp_environ(TMUX="/tmp/fake,1,0"):
            rc, out, _ = cli.run_subprocess_streaming(
                ["sh", "-c", 'printf "TMUX=%s" "${TMUX:-}"'], cwd=self.tmp_dir, timeout=5
            )
            self.assertEqual((rc, out), (0, "TMUX="))

        marker = os.path.join(self.tmp_dir, "child.pid")
        rc, _, err = cli.run_subprocess_streaming(
            ["sh", "-c", f"sleep 30 & echo $! > {marker}; wait"],
            cwd=self.tmp_dir,
            timeout=1,
        )
        self.assertEqual(rc, -1)
        self.assertIn("Timed out after 1s", err)
        time.sleep(0.2)
        with open(marker, encoding="utf-8") as f:
            child_pid = int(f.read().strip())
        self.assertFalse(cli._is_pid_alive(child_pid))



if __name__ == "__main__":
    unittest.main()
