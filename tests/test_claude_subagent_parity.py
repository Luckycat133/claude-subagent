import json
import os
import shutil
import subprocess
import sys
import threading
import unittest
from pathlib import Path

from support import (
    PARENT_ENV_KEYS,
    REPO_ROOT,
    SRC_DIR,
    create_exec_capable_tempdir,
    make_fake_exec,
    run_cli_subprocess,
)

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from claude_subagent import cli

REPO_ROOT_STR = str(REPO_ROOT)
SRC_DIR_STR = str(SRC_DIR)



class TestClaudeSubagentParity(unittest.TestCase):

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


    def test_extracted_team_submodules_direct_units(self):
        from claude_subagent import team_cmds_lifecycle, team_cmds_ops, team_ui_html, teams

        target_cwd, team_slug, member_slug, team_dir, team, err_code = team_cmds_lifecycle._resolve_team_request(
            self.tmp_dir, "alpha", as_json=False, reconcile=False, require_active=False, member_name="w1"
        )
        self.assertIsNone(target_cwd)
        self.assertIsNone(team_slug)
        self.assertIsNone(member_slug)
        self.assertIsNone(team_dir)
        self.assertIsNone(team)
        self.assertNotEqual(err_code, 0)

        _, _, _, _, _, bad_err = team_cmds_lifecycle._resolve_team_request(
            self.tmp_dir, "../bad/name", as_json=False, reconcile=False, require_active=False
        )
        self.assertNotEqual(bad_err, 0)

        self.assertIsNone(team_cmds_ops._read_log_tail(None, 20))
        self.assertIsNone(team_cmds_ops._read_log_tail(os.path.join(self.tmp_dir, "missing.log"), 20))
        log_file = os.path.join(self.tmp_dir, "sample.log")
        with open(log_file, "w", encoding="utf-8") as f:
            f.write("line1\nline2\nline3\nline4\n")
        self.assertIsNotNone(team_cmds_ops._read_log_tail(log_file, 0))
        self.assertEqual(team_cmds_ops._read_log_tail(log_file, 2), "line3\nline4")
        self.assertEqual(team_cmds_ops._read_log_tail(log_file, 10), "line1\nline2\nline3\nline4")

        escaped = team_ui_html._json_escape_for_script({"tag": "<script>&test</script>"})
        self.assertNotIn("<", escaped)
        self.assertNotIn(">", escaped)
        self.assertNotIn("&", escaped)

        html_doc = team_ui_html.render_dashboard_html(
            token="tok-123",
            cwd=self.tmp_dir,
            default_team="alpha",
            default_ws_hash="ws-hash-1",
        )
        self.assertIn("tok-123", html_doc)
        self.assertIn("alpha", html_doc)
        self.assertIn("ws-hash-1", html_doc)
        self.assertIs(teams._cmd_init, team_cmds_lifecycle._cmd_init)
        self.assertIs(teams._cmd_merge, team_cmds_ops._cmd_merge)


if __name__ == "__main__":
    unittest.main()
