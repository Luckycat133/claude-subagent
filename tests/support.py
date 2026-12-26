"""Shared offline test fixtures and helpers for `claude-subagent` test suites."""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent
SRC_DIR = REPO_ROOT / "src"
BIN_PATH = str(REPO_ROOT / "bin" / "claude-subagent")

if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


from claude_subagent import sessions  # noqa: E402

PARENT_ENV_KEYS = (
    "ANTIGRAVITY_CONVERSATION_ID",
    "CODEX_THREAD_ID",
    "CODEX_SESSION_ID",
    "CLAUDE_CODE_SESSION_ID",
    "CLAUDE_SUBAGENT_PARENT_ID",
    "CLAUDE_SUBAGENT_AGY_BRAIN_DIR",
    "CLAUDE_SUBAGENT_CLAUDE_PROJECTS_DIR",
    "CODEX_HOME",
)


def create_exec_capable_tempdir() -> str:
    """Create a tempdir allowing `#!` execution (`noexec /tmp` fallback)."""
    cand = tempfile.mkdtemp(prefix="claude_subagent_test_")
    probe = os.path.join(cand, ".exec_probe")
    try:
        with open(probe, "w", encoding="utf-8") as stream:
            stream.write("#!/bin/sh\nexit 0\n")
        os.chmod(probe, 0o700)
        subprocess.run([probe], check=True, capture_output=True)
        os.unlink(probe)
        return cand
    except OSError:
        shutil.rmtree(cand, ignore_errors=True)
        fallback_root = os.path.join(str(REPO_ROOT), ".pytest_cache", "exec_tmp")
        os.makedirs(fallback_root, exist_ok=True)
        return tempfile.mkdtemp(prefix="claude_subagent_test_", dir=fallback_root)


def make_fake_exec(directory: str, name: str, body: str = "#!/bin/sh\nexit 0\n") -> str:
    path = os.path.join(directory, name)
    with open(path, "w", encoding="utf-8") as stream:
        stream.write(body)
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
    return path


def init_git_repo(repo_dir: str, initial_files: dict | None = None):
    os.makedirs(repo_dir, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo_dir, check=True)
    files = initial_files if initial_files is not None else {"a.txt": "v1\n"}
    for rel_path, content in files.items():
        full_path = os.path.join(repo_dir, rel_path)
        os.makedirs(os.path.dirname(full_path), exist_ok=True)
        with open(full_path, "w", encoding="utf-8") as stream:
            stream.write(content)
        subprocess.run(["git", "add", rel_path], cwd=repo_dir, check=True)
    if files:
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo_dir, check=True)


def run_cli_subprocess(
    args: list,
    *,
    env: dict | None = None,
    cwd: str | None = None,
    input_text: str | None = None,
    check: bool = True,
):
    return subprocess.run(
        [BIN_PATH, *args],
        cwd=cwd,
        input=input_text,
        capture_output=True,
        text=True,
        env=env,
        check=check,
    )


@contextmanager
def temp_environ(**updates):
    """Temporarily set or delete (`None`) environment variables and restore cleanly."""
    previous = {key: os.environ.get(key) for key in updates}
    try:
        for key, val in updates.items():
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = str(val)
        yield
    finally:
        for key, val in previous.items():
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val


class SessionSandboxTestCase(unittest.TestCase):
    """Disposable state & config fixture for offline session admission and lifecycle tests."""

    DEFAULT_SID = "11111111-2222-3333-4444-555555555555"

    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.cwd = workspace.name
        env = patch.dict(
            os.environ,
            {
                "CLAUDE_SUBAGENT_STATE_DIR": str(Path(self.cwd) / "state"),
                "CLAUDE_SUBAGENT_CONFIG": str(Path(self.cwd) / "config.json"),
            },
        )
        env.start()
        self.addCleanup(env.stop)
        self.sid = self.DEFAULT_SID

    def reset_registry(self):
        """Discard synthetic rounds between subtests without ever signalling fixture PIDs."""
        sessions.save_registry(self.cwd, {"sessions": []})

    def entry(self, ref: str = "1"):
        return sessions.resolve_session_entry(self.cwd, ref)
