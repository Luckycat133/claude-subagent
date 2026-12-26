import ast
import inspect
import json
import os
import re
import shutil
import subprocess
import sys
import threading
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
    run_cli_subprocess,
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

    def test_metrics_formatting_and_dry_run_cli(self):
        self.assertEqual(
            cli.format_metrics(
                {"duration_ms": 10500, "num_turns": 7, "total_cost_usd": 0.1096},
                10.5,
                actual_model="nvidia/nemotron-3.5-super-vl:free",
            ),
            "10.5s · 7 turns · free",
        )
        self.assertEqual(
            cli.format_metrics(
                {"duration_ms": 4000, "num_turns": 2, "total_cost_usd": 0.025},
                4.0,
                actual_model="claude-sonnet-4-6",
                provider="claude",
            ),
            "4.0s · 2 turns · est. $0.0250",
        )

        proc = run_cli_subprocess(
            ["--allow-unconfigured", "--dry-run", "--title", "Dry", "-p", "hi"],
            env=self._clean_cli_env(),
        )
        payload = json.loads(proc.stdout)
        self.assertIn("-n", payload["command"])
        self.assertIn("Dry", payload["command"])

        vproc = run_cli_subprocess(["--version"], env=self._clean_cli_env())
        self.assertIn(__version__, vproc.stdout)

    def test_skill_frontmatter_and_relative_links(self):
        skill_dir = os.path.join(REPO_ROOT_STR, "skills", "claude-subagent")
        with open(os.path.join(skill_dir, "SKILL.md"), encoding="utf-8") as f:
            text = f.read()
        self.assertTrue(text.startswith("---\n"))
        self.assertIn("name: claude-subagent", text[:400])
        self.assertIn("description:", text[:600])
        found_refs = set()
        for match in re.finditer(r"\[[^\]]+\]\(([^)]+)\)", text):
            target = match.group(1)
            if not target.startswith("http"):
                self.assertTrue(
                    os.path.isfile(os.path.join(skill_dir, target)),
                    f"Broken relative link in SKILL.md: {target}",
                )
                found_refs.add(target)
        self.assertTrue(
            {"references/team-topologies.md", "references/exception-handling.md", "references/recipes-and-flags.md"}
            <= found_refs
        )

    def test_stream_json_parsing_live_progress_and_json_envelope(self):
        ndjson = "\n".join([
            json.dumps({"type": "system", "subtype": "init", "session_id": "sid-1", "model": "m1"}),
            json.dumps({"type": "assistant", "message": {"model": "m1", "content": [{"type": "tool_use", "name": "Read", "input": {"file_path": "a.py"}}]}}),
            json.dumps({"type": "result", "subtype": "success", "is_error": False, "duration_ms": 1200, "num_turns": 2, "session_id": "sid-1", "result": "All good"}),
        ])
        parsed = cli.clean_output(ndjson)
        self.assertEqual(parsed["result"], "All good")
        self.assertEqual(parsed["session_id"], "sid-1")

        fake_claude = self._make_fake_exec(
            "claude",
            "#!/bin/sh\n"
            "printf '{\"type\":\"system\",\"subtype\":\"init\",\"session_id\":\"11111111-1111-1111-1111-111111111111\",\"model\":\"demo:free\"}\\n'\n"
            "printf '{\"type\":\"assistant\",\"message\":{\"model\":\"demo:free\",\"content\":[{\"type\":\"tool_use\",\"name\":\"Bash\",\"input\":{\"command\":\"pytest -q\"}}]}}\\n'\n"
            "printf '{\"type\":\"result\",\"subtype\":\"success\",\"is_error\":false,\"duration_ms\":850,\"num_turns\":2,\"session_id\":\"11111111-1111-1111-1111-111111111111\",\"result\":\"Done cleanly\"}\\n'\n",
        )
        with temp_environ(CLAUDE_SUBAGENT_CLAUDE=fake_claude, CLAUDE_SUBAGENT_NO_CROUTER="1"):
            rc, out = cli.execute_subagent(
                prompt="Run check",
                cwd=self.tmp_dir,
                allow_unconfigured=True,
                json_output=True,
                quiet=True,
                title="Stream Test",
            )
            self.assertEqual(rc, 0)
            env_data = json.loads(out)
            self.assertTrue(env_data["ok"])
            self.assertEqual(env_data["status"], "success")
            self.assertEqual(env_data["session"]["id"], 1)
            self.assertEqual(env_data["session"]["uuid"], "11111111-1111-1111-1111-111111111111")
            self.assertEqual(env_data["route"]["strictMcp"], False)
            self.assertIsNone(env_data["route"]["chrome"])
            self.assertEqual(env_data["metrics"]["turns"], 2)
            self.assertEqual(env_data["report"], "Done cleanly")
            self.assertIn("Tool `Bash`: pytest -q", env_data["lastActivity"])

    def test_running_session_stale_pid_and_realpath_canonicalization(self):
        real_ws = os.path.realpath(os.path.join(self.tmp_dir, "real_ws"))
        os.makedirs(real_ws)
        sym_ws = os.path.join(self.tmp_dir, "sym_ws")
        os.symlink(real_ws, sym_ws)

        num_id, _ = cli.register_running_session(
            real_ws, "uuid-stale-000000000001", "Long task", "m1", pid=999999
        )
        self.assertEqual(num_id, 1)
        sessions = cli.get_sessions_data(sym_ws)
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]["effective_status"], "interrupted")
        self.assertTrue(sessions[0]["stale_pid"])
        self.assertIn("interrupted (stale pid)", cli.get_sessions_text(sym_ws))

        cli.finalize_session(
            sym_ws, "uuid-stale-000000000001", "Long task", "m1", status="completed", existing_id=1
        )
        sessions2 = cli.get_sessions_data(real_ws)
        self.assertEqual(sessions2[0]["effective_status"], "completed")
        self.assertIsNone(sessions2[0]["pid"])
        self.assertEqual(sessions2[0]["turns"], 1)

    def test_model_only_override_and_partial_setup_merge(self):
        fake_crouter = self._make_fake_exec("crouter")
        with temp_environ(CLAUDE_SUBAGENT_CROUTER=fake_crouter):
            self.assertEqual(
                cli.handle_setup([
                    "--backend", "crouter",
                    "--provider", "openrouter",
                    "--model", "default-free",
                    "--usage-policy", "Keep free",
                ]),
                0,
            )
            self.assertEqual(cli.handle_setup(["--delegation-mode", "ask-first"]), 0)
            cfg = cli.load_config()
            self.assertEqual(cfg["defaultRoute"]["provider"], "openrouter")
            self.assertEqual(cfg["defaultRoute"]["model"], "default-free")
            self.assertEqual(cfg["policies"]["delegationMode"], "ask-first")
            self.assertEqual(cfg["policies"]["usagePolicy"], "Keep free")
            self.assertNotIn("strictMcp", cfg["policies"])

            rc, out = cli.execute_subagent(prompt="hi", cwd=self.tmp_dir, model="alt-model", dry_run=True)
            self.assertEqual(rc, 0)
            info = json.loads(out)
            self.assertEqual(info["provider"], "openrouter")
            self.assertEqual(info["model"], "alt-model")
            self.assertEqual(info["command"][:6], [fake_crouter, "openrouter", "--once", "--model", "alt-model", "--"])
            self.assertFalse(info["strictMcp"])
            self.assertIsNone(info["chrome"])
            self.assertNotIn("--strict-mcp-config", info["command"])
            self.assertNotIn("--no-chrome", info["command"])
            self.assertNotIn("--chrome", info["command"])

            rc2, out2 = cli.execute_subagent(
                prompt="hi", cwd=self.tmp_dir, with_mcp=True, chrome=True, dry_run=True
            )
            self.assertEqual(rc2, 0)
            info2 = json.loads(out2)
            self.assertFalse(info2["strictMcp"])
            self.assertNotIn("--strict-mcp-config", info2["command"])
            self.assertIn("--chrome", info2["command"])
            self.assertNotIn("--no-chrome", info2["command"])

    def test_composable_subcommands_fork_schema_and_passthrough(self):
        schema_file = os.path.join(self.tmp_dir, "schema.json")
        with open(schema_file, "w", encoding="utf-8") as f:
            json.dump({"type": "object", "properties": {"ok": {"type": "boolean"}}}, f)

        env = self._clean_cli_env()
        doc_proc = run_cli_subprocess(["doctor", "--cwd", self.tmp_dir, "--json"], env=env)
        doc_data = json.loads(doc_proc.stdout)
        self.assertEqual(doc_data["version"], __version__)
        self.assertFalse(doc_data["configured"])
        self.assertEqual(doc_data["sessionsSummary"]["total"], 0)

        cli.record_session(self.tmp_dir, "22222222-2222-2222-2222-222222222222", "First", "m1")
        list_proc = run_cli_subprocess(["list", "--cwd", self.tmp_dir, "--json"], env=env)
        self.assertEqual(len(json.loads(list_proc.stdout)["sessions"]), 1)

        show_proc = run_cli_subprocess(["sessions", "show", "1", "--cwd", self.tmp_dir, "--json"], env=env)
        self.assertEqual(json.loads(show_proc.stdout)["session"]["session_id"], "22222222-2222-2222-2222-222222222222")

        dry_proc = run_cli_subprocess(
            [
                "run", "--allow-unconfigured", "--cwd", self.tmp_dir,
                "-r", "1", "--fork",
                "--fallback-model", "sonnet",
                "--json-schema", schema_file,
                "--mcp-config", "extra.json",
                "--dry-run", "-p", "branch it",
                "--", "--disable-slash-commands",
            ],
            env=env,
        )
        dry_data = json.loads(dry_proc.stdout)
        cmd = dry_data["command"]
        self.assertTrue(dry_data["forkSession"])
        for flag in ("--fork-session", "--fallback-model", "sonnet", "--json-schema", "--mcp-config", "extra.json", "--strict-mcp-config"):
            self.assertIn(flag, cmd)
        self.assertEqual(cmd[-1], "--disable-slash-commands")

    def test_worktree_resume_preserves_and_inspects_worktree(self):
        repo = os.path.join(self.tmp_dir, "wt_repo")
        init_git_repo(repo, {"f.txt": "v1\n"})

        wt_dir = os.path.join(repo, ".claude", "worktrees", "wt-keep")
        os.makedirs(os.path.dirname(wt_dir), exist_ok=True)
        subprocess.run(["git", "worktree", "add", "-q", "-b", "worktree-wt-keep", wt_dir], cwd=repo, check=True)
        with open(os.path.join(wt_dir, "wt_only.txt"), "w", encoding="utf-8") as f:
            f.write("hello\n")

        cli.record_session(
            repo, "33333333-3333-3333-3333-333333333333", "WT task", "demo:free", worktree_path=wt_dir
        )

        fake_claude = self._make_fake_exec(
            "claude",
            "#!/bin/sh\n"
            f"printf 'updated\\n' >> {wt_dir}/wt_only.txt\n"
            "printf '{\"type\":\"result\",\"subtype\":\"success\",\"is_error\":false,\"duration_ms\":200,\"num_turns\":1,\"session_id\":\"33333333-3333-3333-3333-333333333333\",\"result\":\"Resumed ok\"}\\n'\n",
        )
        with temp_environ(CLAUDE_SUBAGENT_CLAUDE=fake_claude, CLAUDE_SUBAGENT_NO_CROUTER="1"):
            rc, out = cli.execute_subagent(
                prompt="follow up", cwd=repo, resume="1", allow_unconfigured=True, json_output=True, quiet=True
            )
            self.assertEqual(rc, 0)
            res = json.loads(out)
            self.assertEqual(os.path.realpath(res["session"]["worktreePath"]), os.path.realpath(wt_dir))
            self.assertEqual(res["session"]["worktreeBranch"], "worktree-wt-keep")
            self.assertTrue(any(f["path"] == "wt_only.txt" for f in res["git"]["files"]))
            entry = cli.resolve_session_entry(repo, "1")
            self.assertEqual(os.path.realpath(entry["worktree_path"]), os.path.realpath(wt_dir))

    def test_timeout_recovers_transcript_across_worktree_and_symlink_workspace(self):
        real_repo = os.path.join(self.tmp_dir, "real_wt_repo")
        init_git_repo(real_repo, {"f.txt": "v1\n"})
        sym_repo = os.path.join(self.tmp_dir, "sym_wt_repo")
        os.symlink(real_repo, sym_repo)

        wt_dir = os.path.join(real_repo, ".claude", "worktrees", "wt-timeout")
        os.makedirs(os.path.dirname(wt_dir), exist_ok=True)
        subprocess.run(["git", "worktree", "add", "-q", "-b", "worktree-wt-timeout", wt_dir], cwd=real_repo, check=True)

        sid = "44444444-4444-4444-4444-444444444444"
        cli.record_session(real_repo, sid, "Timeout WT", "demo:free", worktree_path=wt_dir)

        fake_home = os.path.join(self.tmp_dir, "fake_home")
        wt_proj_dir = os.path.join(fake_home, ".claude", "projects", cli._encode_claude_project_dir(os.path.realpath(wt_dir)))
        os.makedirs(wt_proj_dir, exist_ok=True)
        with open(os.path.join(wt_proj_dir, f"{sid}.jsonl"), "w", encoding="utf-8") as f:
            f.write(json.dumps({
                "type": "assistant",
                "message": {"model": "recovered-wt:free", "content": [{"type": "tool_use", "name": "Read", "input": {"file_path": "f.txt"}}]},
            }) + "\n")

        fake_claude = self._make_fake_exec("claude", "#!/bin/sh\nsleep 10\n")
        with temp_environ(HOME=fake_home, CLAUDE_SUBAGENT_CLAUDE=fake_claude, CLAUDE_SUBAGENT_NO_CROUTER="1"):
            rc, out = cli.execute_subagent(
                prompt="slow work", cwd=sym_repo, resume="1", timeout=1,
                allow_unconfigured=True, json_output=True, quiet=True,
            )
        self.assertEqual(rc, 1)
        data = json.loads(out)
        self.assertEqual(data["status"], "interrupted")
        self.assertEqual(data["route"]["model"], "recovered-wt:free")
        self.assertEqual(data["metrics"]["turns"], 1)
        self.assertIn("Tool `Read`: f.txt", data["lastActivity"])
        self.assertEqual(os.path.realpath(data["session"]["worktreePath"]), os.path.realpath(wt_dir))

    def test_target_workspace_binding_and_cross_workspace_ps(self):
        repo_a = os.path.join(self.tmp_dir, "repo_a")
        repo_b = os.path.join(self.tmp_dir, "repo_b")
        os.makedirs(repo_a)
        os.makedirs(repo_b)

        with temp_environ(ANTIGRAVITY_CONVERSATION_ID="conv-1"):
            id_a, _ = cli.record_session(repo_a, "aaaa-0000-0000-0000-000000000001", "Task A", "m1")
            self.assertEqual(id_a, 1)

        with temp_environ(CODEX_THREAD_ID="codex-1"):
            self.assertEqual(len(cli.get_sessions_data(repo_a)), 1)
            id_b, _ = cli.record_session(repo_b, "bbbb-0000-0000-0000-000000000002", "Task B", "m1")
            self.assertEqual(id_b, 1)

        all_sess = cli.list_all_sessions()
        cwds = {os.path.realpath(s["cwd"]) for s in all_sess}
        self.assertEqual(cwds, {os.path.realpath(repo_a), os.path.realpath(repo_b)})

        env = self._clean_cli_env()
        p_all = run_cli_subprocess(["ps", "--all", "--json"], cwd=self.tmp_dir, env=env)
        self.assertEqual(len(json.loads(p_all.stdout)["sessions"]), 2)

        p_b = run_cli_subprocess(["ps", "-C", repo_b, "--json"], cwd=self.tmp_dir, env=env)
        d_b = json.loads(p_b.stdout)
        self.assertEqual(len(d_b["sessions"]), 1)
        self.assertEqual(d_b["sessions"][0]["session_id"], "bbbb-0000-0000-0000-000000000002")

    def test_free_model_selection_with_preserved_default(self):
        fake_crouter = self._make_fake_exec(
            "crouter",
            "#!/bin/sh\n"
            "if [ \"$1\" = \"list\" ]; then\n"
            "  printf 'PROVIDER STATUS AUTH DEFAULT_MODEL ENDPOINT\\n'\n"
            "  printf 'ollama local none qwen3.8:27b-dflash http://127.0.0.1:11435\\n'\n"
            "  printf 'openrouter ready env nvidia/nemotron-3.5-super-vl:free https://openrouter.ai/api\\n'\n"
            "fi\n"
            "exit 0\n",
        )
        fake_claude = self._make_fake_exec(
            "claude", "#!/bin/sh\nif [ \"$1\" = \"--version\" ]; then echo '2.1.316'; fi\nexit 0\n"
        )
        with temp_environ(CLAUDE_SUBAGENT_CROUTER=fake_crouter, CLAUDE_SUBAGENT_CLAUDE=fake_claude):
            self.assertEqual(
                cli.handle_setup([
                    "--backend", "crouter",
                    "--provider", "openrouter",
                    "--model", "nvidia/nemotron-3.5-super-vl:free",
                ]),
                0,
            )

            rc0, out0 = cli.execute_subagent(prompt="hi", cwd=self.tmp_dir, dry_run=True)
            self.assertEqual(rc0, 0)
            d0 = json.loads(out0)
            self.assertEqual(d0["provider"], "openrouter")
            self.assertEqual(d0["model"], "nvidia/nemotron-3.5-super-vl:free")

            for alias in ("sonnet", "claude-opus-4-6"):
                rc_nat, out_nat = cli.execute_subagent(prompt="hi", cwd=self.tmp_dir, model=alias, dry_run=True)
                self.assertEqual(rc_nat, 0)
                d_nat = json.loads(out_nat)
                self.assertEqual(d_nat["backend"], "native")
                self.assertEqual(d_nat["provider"], "claude")
                self.assertEqual(d_nat["model"], alias)
                self.assertEqual(d_nat["command"][0], fake_claude)

            rc_or, out_or = cli.execute_subagent(
                prompt="hi", cwd=self.tmp_dir, model="deepseek/deepseek-r1:free", dry_run=True
            )
            self.assertEqual(rc_or, 0)
            d_or = json.loads(out_or)
            self.assertEqual((d_or["backend"], d_or["provider"], d_or["model"]), ("crouter", "openrouter", "deepseek/deepseek-r1:free"))

            rc_ol, out_ol = cli.execute_subagent(prompt="hi", cwd=self.tmp_dir, provider="ollama", dry_run=True)
            self.assertEqual(rc_ol, 0)
            d_ol = json.loads(out_ol)
            self.assertEqual(d_ol["provider"], "ollama")
            self.assertEqual(d_ol["command"][:3], [fake_crouter, "ollama", "--once"])

            m_proc = run_cli_subprocess(["models", "--json"], env=os.environ.copy())
            m_data = json.loads(m_proc.stdout)
            self.assertEqual(m_data["defaultRoute"]["model"], "nvidia/nemotron-3.5-super-vl:free")
            self.assertIn("sonnet", m_data["nativeAliases"])
            self.assertEqual(len(m_data["crouter"]["providers"]), 2)

    def test_minimal_cli_syntax_auto_stdin_and_role_presets(self):
        env = self._clean_cli_env()

        p1 = run_cli_subprocess(["--allow-unconfigured", "--dry-run", "--readonly", "Audit src/"], env=env)
        d1 = json.loads(p1.stdout)
        self.assertEqual(d1["allowedTools"], "readonly")
        self.assertIn("-p", d1["command"])
        self.assertIn("Audit src/", d1["command"])

        p2 = run_cli_subprocess(
            ["--allow-unconfigured", "--dry-run"],
            input_text="From piped stdin\nLine 2",
            env=env,
        )
        self.assertIn("From piped stdin\nLine 2", json.loads(p2.stdout)["command"])

        p3 = run_cli_subprocess(["--allow-unconfigured", "--dry-run", "-w", "Refactor auth module"], env=env)
        d3 = json.loads(p3.stdout)
        self.assertIn("Refactor auth module", d3["command"])
        self.assertIn("--worktree", d3["command"])
        wt_idx = d3["command"].index("--worktree")
        self.assertNotEqual(d3["command"][wt_idx + 1] if wt_idx + 1 < len(d3["command"]) else None, "Refactor auth module")

        p4 = run_cli_subprocess(["--allow-unconfigured", "--dry-run", "-w", "feat-auth", "Refactor auth module"], env=env)
        d4 = json.loads(p4.stdout)
        wt_idx4 = d4["command"].index("--worktree")
        self.assertEqual(d4["command"][wt_idx4 + 1], "feat-auth")
        self.assertIn("Refactor auth module", d4["command"])

    def test_native_verbs_send_fork_ps_show_stop_rm_clear(self):
        fake_claude = self._make_fake_exec(
            "claude",
            "#!/bin/sh\n"
            "if echo \"$*\" | grep -q -- '--fork-session'; then\n"
            "  printf '{\"type\":\"result\",\"subtype\":\"success\",\"is_error\":false,\"duration_ms\":100,\"num_turns\":1,\"session_id\":\"99999999-9999-9999-9999-999999999999\",\"result\":\"Forked ok\"}\\n'\n"
            "else\n"
            "  printf '{\"type\":\"result\",\"subtype\":\"success\",\"is_error\":false,\"duration_ms\":100,\"num_turns\":1,\"session_id\":\"88888888-8888-8888-8888-888888888888\",\"result\":\"Verb ok\"}\\n'\n"
            "fi\n",
        )
        env = self._clean_cli_env(CLAUDE_SUBAGENT_CLAUDE=fake_claude, CODEX_THREAD_ID="codex-verb-test")

        p1 = run_cli_subprocess(["--allow-unconfigured", "-C", self.tmp_dir, "--json", "-q", "Initial task"], env=env)
        d1 = json.loads(p1.stdout)
        self.assertEqual(d1["session"]["id"], 1)
        self.assertEqual(os.path.realpath(d1["session"]["cwd"]), os.path.realpath(self.tmp_dir))

        p2 = run_cli_subprocess(["send", "1", "--allow-unconfigured", "--cwd", self.tmp_dir, "--json", "-q", "Follow up"], env=env)
        self.assertEqual(json.loads(p2.stdout)["session"]["id"], 1)

        p3 = run_cli_subprocess(["fork", "1", "--allow-unconfigured", "--cwd", self.tmp_dir, "--json", "-q", "Branch out"], env=env)
        d3 = json.loads(p3.stdout)
        self.assertEqual(d3["session"]["id"], 2)
        self.assertEqual(d3["session"]["uuid"], "99999999-9999-9999-9999-999999999999")

        ps_proc = run_cli_subprocess(["ps", "--cwd", self.tmp_dir, "--json"], env=env)
        ps_data = json.loads(ps_proc.stdout)
        self.assertEqual(len(ps_data["sessions"]), 2)
        self.assertEqual(ps_data["sessions"][0]["turns"], 2)

        show_proc = run_cli_subprocess(["show", "2", "--cwd", self.tmp_dir, "--json"], env=env)
        self.assertEqual(json.loads(show_proc.stdout)["session"]["id"], 2)

        sleeper = subprocess.Popen(["sleep", "30"], start_new_session=True)
        reaper = threading.Thread(target=sleeper.wait, daemon=True)
        reaper.start()
        try:
            stop_id, _ = cli.register_running_session(
                self.tmp_dir, "77777777-7777-7777-7777-777777777777", "Sleeping", "m1", pid=sleeper.pid
            )
            self.assertEqual(stop_id, 3)
            stop_proc = run_cli_subprocess(["stop", "3", "--cwd", self.tmp_dir, "--json"], env=env)
            stop_data = json.loads(stop_proc.stdout)
            self.assertTrue(stop_data["ok"])
            self.assertTrue(stop_data["wasRunning"])
            self.assertEqual(stop_data["status"], "stopped")
            sleeper.wait(timeout=3)
        finally:
            if sleeper.poll() is None:
                sleeper.kill()
            reaper.join(timeout=3)

        rm_proc = run_cli_subprocess(["rm", "3", "--cwd", self.tmp_dir, "--json"], env=env)
        self.assertTrue(json.loads(rm_proc.stdout)["ok"])
        clr_proc = run_cli_subprocess(["clear", "--cwd", self.tmp_dir, "--json"], env=env)
        self.assertEqual(json.loads(clr_proc.stdout)["removed"], 2)

    def test_leading_workspace_flag_before_subcommand_verbs(self):
        fake_claude = self._make_fake_exec(
            "claude",
            "#!/bin/sh\n"
            "printf '{\"type\":\"result\",\"subtype\":\"success\",\"is_error\":false,\"duration_ms\":50,\"num_turns\":1,\"session_id\":\"aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa\",\"result\":\"Leading flag ok\"}\\n'\n",
        )
        env = self._clean_cli_env(CLAUDE_SUBAGENT_CLAUDE=fake_claude, CODEX_THREAD_ID="codex-leading-flag-test")

        p1 = run_cli_subprocess(["--allow-unconfigured", "-C", self.tmp_dir, "--json", "-q", "Seed session"], env=env)
        self.assertEqual(json.loads(p1.stdout)["session"]["id"], 1)

        # -C <dir> ps must list sessions, NOT launch a new LLM session with prompt "ps"
        ps_proc = run_cli_subprocess(["-C", self.tmp_dir, "ps", "--json"], env=env)
        ps_data = json.loads(ps_proc.stdout)
        self.assertEqual(len(ps_data["sessions"]), 1)
        self.assertEqual(ps_data["sessions"][0]["id"], 1)

        # -C <dir> show 1 and --workspace=<dir> list must dispatch subcommands
        show_proc = run_cli_subprocess(["-C", self.tmp_dir, "show", "1", "--json"], env=env)
        self.assertEqual(json.loads(show_proc.stdout)["session"]["id"], 1)
        list_proc = run_cli_subprocess([f"--workspace={self.tmp_dir}", "list", "--json"], env=env)
        self.assertEqual(len(json.loads(list_proc.stdout)["sessions"]), 1)

        # -C <dir> send 1 "Follow up" must resume session #1 rather than spawning session #2
        send_proc = run_cli_subprocess(["-C", self.tmp_dir, "send", "1", "--allow-unconfigured", "--json", "-q", "Follow up"], env=env)
        send_data = json.loads(send_proc.stdout)
        self.assertEqual(send_data["session"]["id"], 1)
        ps2_proc = run_cli_subprocess(["-C", self.tmp_dir, "ps", "--json"], env=env)
        ps2_data = json.loads(ps2_proc.stdout)
        self.assertEqual(len(ps2_data["sessions"]), 1)
        self.assertEqual(ps2_data["sessions"][0]["turns"], 2)

        # -C <dir> clear must clear the workspace registry
        clr_proc = run_cli_subprocess(["-C", self.tmp_dir, "clear", "--json"], env=env)
        self.assertEqual(json.loads(clr_proc.stdout)["removed"], 1)

    def test_native_claude_parity_and_one_shot_overrides(self):
        # build_command with chrome=None (default) omits both --chrome and --no-chrome
        cmd_inherit = cli.build_command(
            prompt="hi", backend="native", crouter_path="", claude_path="claude"
        )
        self.assertNotIn("--chrome", cmd_inherit)
        self.assertNotIn("--no-chrome", cmd_inherit)
        self.assertNotIn("--strict-mcp-config", cmd_inherit)

        # setup persists route & policies without strictMcp/chrome/effort keys
        self.assertEqual(
            cli.handle_setup(["--backend", "native", "--provider", "claude", "--model", "sonnet"]),
            0,
        )
        cfg = cli.load_config()
        self.assertEqual(cfg["defaultRoute"]["model"], "sonnet")
        self.assertNotIn("strictMcp", cfg["policies"])
        self.assertNotIn("chrome", cfg["policies"])
        self.assertNotIn("effort", cfg["policies"])

        rc_dry, out_dry = cli.execute_subagent(prompt="hi", cwd=self.tmp_dir, dry_run=True)
        self.assertEqual(rc_dry, 0)
        dry_data = json.loads(out_dry)
        self.assertFalse(dry_data["strictMcp"])
        self.assertIsNone(dry_data["chrome"])
        self.assertIsNone(dry_data["effort"])
        self.assertNotIn("--strict-mcp-config", dry_data["command"])
        self.assertNotIn("--chrome", dry_data["command"])
        self.assertNotIn("--no-chrome", dry_data["command"])
        self.assertNotIn("--effort", dry_data["command"])

        # one-shot --effort, --chrome, --no-chrome, --strict-mcp overrides
        rc_ov, out_ov = cli.execute_subagent(
            prompt="hi", cwd=self.tmp_dir, effort="low", chrome=True, strict_mcp=True, dry_run=True
        )
        self.assertEqual(rc_ov, 0)
        ov_data = json.loads(out_ov)
        self.assertEqual(ov_data["effort"], "low")
        self.assertTrue(ov_data["chrome"])
        self.assertTrue(ov_data["strictMcp"])
        self.assertIn("--effort", ov_data["command"])
        self.assertIn("low", ov_data["command"])
        self.assertIn("--chrome", ov_data["command"])
        self.assertIn("--strict-mcp-config", ov_data["command"])

        d_no_ov = json.loads(cli.execute_subagent(prompt="hi", cwd=self.tmp_dir, chrome=False, dry_run=True)[1])
        self.assertFalse(d_no_ov["chrome"])
        self.assertIn("--no-chrome", d_no_ov["command"])

        # --mcp-config implies --strict-mcp-config
        d_mcp = json.loads(cli.execute_subagent(prompt="hi", cwd=self.tmp_dir, mcp_configs=["m.json"], dry_run=True)[1])
        self.assertTrue(d_mcp["strictMcp"])
        self.assertIn("--strict-mcp-config", d_mcp["command"])
        self.assertIn("--mcp-config", d_mcp["command"])

        # legacy schemaVersion=1 config containing old strictMcp/chrome/effort keys loads without crashing
        legacy_cfg = {
            "schemaVersion": 1,
            "configured": True,
            "defaultRoute": {"backend": "native", "provider": "claude", "model": "sonnet"},
            "policies": {
                "delegationMode": "proactive",
                "permissionMode": "bypassPermissions",
                "strictMcp": True,
                "chrome": "off",
                "effort": "max",
            },
        }
        cli.save_config(legacy_cfg)
        d_leg = json.loads(cli.execute_subagent(prompt="hi", cwd=self.tmp_dir, dry_run=True)[1])
        self.assertFalse(d_leg["strictMcp"])
        self.assertIsNone(d_leg["chrome"])
        self.assertIsNone(d_leg["effort"])
        self.assertNotIn("--strict-mcp-config", d_leg["command"])
        self.assertNotIn("--no-chrome", d_leg["command"])
        self.assertNotIn("--effort", d_leg["command"])

        doc_proc = run_cli_subprocess(["doctor", "--cwd", self.tmp_dir, "--json"], env=self._clean_cli_env())
        doc_data = json.loads(doc_proc.stdout)
        self.assertNotIn("strictMcpDefault", doc_data["policies"])
        self.assertNotIn("chromeDefault", doc_data["policies"])
        self.assertNotIn("effort", doc_data["policies"])

        # extra_claude_args passthrough suppresses duplicate --effort / --chrome / --no-chrome
        cmd_pass = cli.build_command(
            prompt="hi",
            backend="native",
            chrome=False,
            effort="high",
            extra_claude_args=["--chrome", "--effort", "low"],
            crouter_path="",
            claude_path="claude",
        )
        self.assertEqual(cmd_pass.count("--chrome"), 1)
        self.assertNotIn("--no-chrome", cmd_pass)
        self.assertEqual(cmd_pass.count("--effort"), 1)
        self.assertIn("low", cmd_pass)
        self.assertNotIn("high", cmd_pass)

    def test_persistent_claude_args_setup_overrides_clear_and_errors(self):
        # Default dry-run keeps claudeArgs empty and zero extra flags
        rc_def, out_def = cli.execute_subagent(
            prompt="hi", cwd=self.tmp_dir, allow_unconfigured=True, dry_run=True
        )
        self.assertEqual(rc_def, 0)
        def_data = json.loads(out_def)
        self.assertEqual(def_data["claudeArgs"], [])

        # setup --claude-args persists list and appends to claude command on dry-run
        setup_proc = run_cli_subprocess(
            [
                "setup",
                "--backend", "native",
                "--provider", "claude",
                "--model", "sonnet",
                "--claude-args", "--no-chrome --strict-mcp-config",
                "--json",
            ],
            env=self._clean_cli_env(),
        )
        self.assertEqual(setup_proc.returncode, 0, setup_proc.stderr)
        setup_data = json.loads(setup_proc.stdout)
        self.assertEqual(
            setup_data["config"]["policies"]["claudeArgs"],
            ["--no-chrome", "--strict-mcp-config"],
        )

        # doctor --json surfaces claudeArgs; markdown surfaces it when non-empty
        doc_json_proc = run_cli_subprocess(["doctor", "--cwd", self.tmp_dir, "--json"], env=self._clean_cli_env())
        self.assertEqual(doc_json_proc.returncode, 0)
        doc_json = json.loads(doc_json_proc.stdout)
        self.assertEqual(doc_json["policies"]["claudeArgs"], ["--no-chrome", "--strict-mcp-config"])

        doc_md_proc = run_cli_subprocess(["doctor", "--cwd", self.tmp_dir], env=self._clean_cli_env())
        self.assertEqual(doc_md_proc.returncode, 0)
        self.assertIn("--no-chrome --strict-mcp-config", doc_md_proc.stdout)

        # dry-run appends saved claudeArgs without duplicate --strict-mcp-config
        rc_dry, out_dry = cli.execute_subagent(
            prompt="hi", cwd=self.tmp_dir, strict_mcp=True, dry_run=True
        )
        self.assertEqual(rc_dry, 0)
        dry_data = json.loads(out_dry)
        self.assertEqual(dry_data["claudeArgs"], ["--no-chrome", "--strict-mcp-config"])
        self.assertEqual(dry_data["command"].count("--strict-mcp-config"), 1)
        self.assertIn("--no-chrome", dry_data["command"])

        # One-shot --chrome overrides saved --no-chrome; --with-mcp strips --strict-mcp-config
        rc_ov, out_ov = cli.execute_subagent(
            prompt="hi", cwd=self.tmp_dir, chrome=True, with_mcp=True, dry_run=True
        )
        self.assertEqual(rc_ov, 0)
        ov_data = json.loads(out_ov)
        self.assertNotIn("--no-chrome", ov_data["claudeArgs"])
        self.assertNotIn("--strict-mcp-config", ov_data["claudeArgs"])
        self.assertIn("--chrome", ov_data["command"])
        self.assertNotIn("--no-chrome", ov_data["command"])
        self.assertNotIn("--strict-mcp-config", ov_data["command"])

        # Persist --effort medium, then verify --effort high and -- --effort low override cleanly
        cfg = cli.load_config()
        cfg["policies"]["claudeArgs"] = ["--effort", "medium", "--no-chrome"]
        cli.save_config(cfg)

        rc_eff, out_eff = cli.execute_subagent(prompt="hi", cwd=self.tmp_dir, effort="high", dry_run=True)
        self.assertEqual(rc_eff, 0)
        eff_data = json.loads(out_eff)
        self.assertNotIn("medium", eff_data["claudeArgs"])
        self.assertEqual(eff_data["command"].count("--effort"), 1)
        self.assertIn("high", eff_data["command"])

        merged_passthrough = cli.execute_subagent(
            prompt="hi",
            cwd=self.tmp_dir,
            extra_claude_args=["--effort", "low"],
            dry_run=True,
        )
        self.assertEqual(merged_passthrough[0], 0)
        pass_data = json.loads(merged_passthrough[1])
        self.assertEqual(pass_data["claudeArgs"], ["--no-chrome", "--effort", "low"])
        self.assertEqual(pass_data["command"].count("--effort"), 1)
        self.assertIn("low", pass_data["command"])
        self.assertNotIn("medium", pass_data["command"])

        # Partial merge preserves claudeArgs; --replace resets to []
        merge_proc = run_cli_subprocess(
            ["setup", "--note", "updated note", "--json"],
            env=self._clean_cli_env(),
        )
        self.assertEqual(merge_proc.returncode, 0)
        self.assertEqual(
            json.loads(merge_proc.stdout)["config"]["policies"]["claudeArgs"],
            ["--effort", "medium", "--no-chrome"],
        )

        replace_proc = run_cli_subprocess(
            ["setup", "--backend", "native", "--provider", "claude", "--replace", "--json"],
            env=self._clean_cli_env(),
        )
        self.assertEqual(replace_proc.returncode, 0)
        self.assertEqual(json.loads(replace_proc.stdout)["config"]["policies"]["claudeArgs"], [])

        # Single leading-dash flag works with space syntax (`--claude-args "--no-chrome"`) AND clears with ""
        re_setup_proc = run_cli_subprocess(
            ["setup", "--backend", "native", "--provider", "claude", "--claude-args", "--no-chrome", "--json"],
            env=self._clean_cli_env(),
        )
        self.assertEqual(re_setup_proc.returncode, 0, re_setup_proc.stderr)
        self.assertEqual(json.loads(re_setup_proc.stdout)["config"]["policies"]["claudeArgs"], ["--no-chrome"])

        # Dry-run metadata reflects saved --no-chrome / --strict-mcp-config accurately
        d_saved = json.loads(cli.execute_subagent(prompt="hi", cwd=self.tmp_dir, dry_run=True)[1])
        self.assertFalse(d_saved["chrome"])
        self.assertFalse(d_saved["strictMcp"])

        cfg_strict = cli.load_config()
        cfg_strict["policies"]["claudeArgs"] = ["--strict-mcp-config", "--effort", "--no-chrome"]
        cli.save_config(cfg_strict)
        d_strict = json.loads(cli.execute_subagent(prompt="hi", cwd=self.tmp_dir, effort="high", dry_run=True)[1])
        self.assertTrue(d_strict["strictMcp"])
        self.assertIn("--no-chrome", d_strict["claudeArgs"])  # adjacent flag not swallowed by bare --effort

        # Corrupted non-list claudeArgs in config.json never crashes setup/doctor/dry-run
        cfg_bad = cli.load_config()
        cfg_bad["policies"]["claudeArgs"] = "--corrupted-string"
        cli.save_config(cfg_bad)
        d_bad = json.loads(cli.execute_subagent(prompt="hi", cwd=self.tmp_dir, dry_run=True)[1])
        self.assertEqual(d_bad["claudeArgs"], [])
        doc_bad = run_cli_subprocess(["doctor", "--cwd", self.tmp_dir, "--json"], env=self._clean_cli_env())
        self.assertEqual(doc_bad.returncode, 0)
        self.assertEqual(json.loads(doc_bad.stdout)["policies"]["claudeArgs"], [])

        clear_proc = run_cli_subprocess(
            ["setup", "--claude-args", "", "--json"],
            env=self._clean_cli_env(),
        )
        self.assertEqual(clear_proc.returncode, 0)
        self.assertEqual(json.loads(clear_proc.stdout)["config"]["policies"]["claudeArgs"], [])

        # Invalid unmatched quote in --claude-args returns exit 1 cleanly (text and --json)
        bad_txt = subprocess.run(
            [os.path.join(REPO_ROOT_STR, "bin", "claude-subagent"), "setup", "--claude-args", "--no-chrome 'unclosed"],
            capture_output=True, text=True, check=False, env=self._clean_cli_env(),
        )
        self.assertEqual(bad_txt.returncode, 1)

        bad_json = subprocess.run(
            [os.path.join(REPO_ROOT_STR, "bin", "claude-subagent"), "setup", "--claude-args", "--no-chrome 'unclosed", "--json"],
            capture_output=True, text=True, check=False, env=self._clean_cli_env(),
        )
        self.assertEqual(bad_json.returncode, 1)
        bad_payload = json.loads(bad_json.stdout)
        self.assertFalse(bad_payload["ok"])
        self.assertIn("error", bad_payload)

    def test_best_practice_fixes_and_activity_hints(self):
        # Binary file fallback in _read_input_file / resolve_prompt_input
        bin_file = os.path.join(self.tmp_dir, "blob.bin")
        with open(bin_file, "wb") as f:
            f.write(b"\xff\xfe\x00\x80invalid-utf8")
        self.assertIsNone(cli._read_input_file(bin_file))
        self.assertEqual(cli.resolve_prompt_input(bin_file), bin_file)

        from claude_subagent import configuration as cfg_mod
        from claude_subagent import telemetry as tele_mod

        # _normalize_claude_args / build_config_payload TypeError + reset_config lock/idempotency
        with self.assertRaises(TypeError):
            cfg_mod._normalize_claude_args("--no-chrome")
        with self.assertRaises(TypeError):
            cli.build_config_payload(backend="native", claude_args=[123])
        self.assertFalse(cli.reset_config())
        cli.save_config(cli.build_config_payload(backend="native", provider="claude"))
        self.assertTrue(cli.reset_config())
        self.assertFalse(cli.reset_config())

        # Richer tool_use activity hints (Bash must still show command, not description)
        _, act_bash, _ = tele_mod._extract_activity_from_assistant_message({
            "model": "claude-sonnet",
            "content": [{"type": "tool_use", "name": "Bash", "input": {"command": "pytest -q", "description": "Run tests"}}],
        })
        self.assertEqual(act_bash, "Tool `Bash`: pytest -q")

        _, act_agent, _ = tele_mod._extract_activity_from_assistant_message({
            "model": "claude-sonnet",
            "content": [{"type": "tool_use", "name": "Agent", "input": {"subagent_type": "Explore", "description": "Scan src"}}],
        })
        self.assertEqual(act_agent, "Tool `Agent`: Explore: Scan src")

        _, act_skill, _ = tele_mod._extract_activity_from_assistant_message({
            "model": "claude-sonnet",
            "content": [{"type": "tool_use", "name": "Skill", "input": {"skill": "code-review"}}],
        })
        self.assertEqual(act_skill, "Tool `Skill`: code-review")

        _, act_web, _ = tele_mod._extract_activity_from_assistant_message({
            "model": "claude-sonnet",
            "content": [{"type": "tool_use", "name": "WebFetch", "input": {"url": "https://example.com"}}],
        })
        self.assertEqual(act_web, "Tool `WebFetch`: https://example.com")


if __name__ == "__main__":
    unittest.main()
