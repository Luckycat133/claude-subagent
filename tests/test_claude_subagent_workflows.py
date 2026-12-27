import json
import os
import re
import shutil
import subprocess
import sys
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



class TestClaudeSubagentWorkflows(unittest.TestCase):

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



if __name__ == "__main__":
    unittest.main()
