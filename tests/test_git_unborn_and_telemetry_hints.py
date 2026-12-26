"""Regression tests for unborn-HEAD Git delta inspection and richer Agent/Skill progress hints."""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest

from claude_subagent import cli, git_inspection, telemetry


class GitUnbornAndTelemetryHintsTests(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="claude_subagent_unborn_")

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_unborn_head_git_inspection_and_run_delta(self):
        repo_dir = os.path.join(self.tmp_dir, "unborn_repo")
        os.makedirs(repo_dir, exist_ok=True)
        subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True)

        baseline = git_inspection.capture_git_baseline(repo_dir, head_fn=cli.get_git_head)
        self.assertTrue(baseline["is_git_repo"])
        self.assertIsNone(baseline["base_head"])

        created_path = os.path.join(repo_dir, "hello.txt")
        with open(created_path, "w", encoding="utf-8") as f:
            f.write("hello\n")

        _, _, _, summary, files = git_inspection.resolve_git_outcome(repo_dir, None, baseline)
        self.assertIn("1 working-tree file(s) changed", summary)
        self.assertEqual(files, [("??", "hello.txt")])

        baseline_dirty = git_inspection.capture_git_baseline(repo_dir, head_fn=cli.get_git_head)
        self.assertTrue(baseline_dirty["is_git_repo"])
        new_path = os.path.join(repo_dir, "run_touched.txt")
        with open(new_path, "w", encoding="utf-8") as f:
            f.write("touched\n")

        _, _, _, delta_summary, delta_files = git_inspection.resolve_git_outcome(repo_dir, None, baseline_dirty)
        self.assertIn("1 file(s) touched this run", delta_summary)
        self.assertIn("1 pre-existing dirty", delta_summary)
        self.assertEqual(delta_files, [("??", "run_touched.txt")])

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

    def test_tool_use_activity_hints_for_agent_skill_and_webfetch(self):
        _, act_bash, _ = telemetry._extract_activity_from_assistant_message(
            {
                "model": "claude-sonnet",
                "content": [
                    {
                        "type": "tool_use",
                        "name": "Bash",
                        "input": {"command": "pytest -q", "description": "Run tests"},
                    }
                ],
            }
        )
        self.assertEqual(act_bash, "Tool `Bash`: pytest -q")

        _, act_agent, _ = telemetry._extract_activity_from_assistant_message(
            {
                "model": "claude-sonnet",
                "content": [
                    {
                        "type": "tool_use",
                        "name": "Agent",
                        "input": {"subagent_type": "Explore", "description": "Scan src"},
                    }
                ],
            }
        )
        self.assertEqual(act_agent, "Tool `Agent`: Explore: Scan src")

        _, act_skill, _ = telemetry._extract_activity_from_assistant_message(
            {
                "model": "claude-sonnet",
                "content": [{"type": "tool_use", "name": "Skill", "input": {"skill": "code-review"}}],
            }
        )
        self.assertEqual(act_skill, "Tool `Skill`: code-review")

        _, act_web, _ = telemetry._extract_activity_from_assistant_message(
            {
                "model": "claude-sonnet",
                "content": [{"type": "tool_use", "name": "WebFetch", "input": {"url": "https://example.com"}}],
            }
        )
        self.assertEqual(act_web, "Tool `WebFetch`: https://example.com")


if __name__ == "__main__":
    unittest.main()
