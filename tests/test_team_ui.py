"""Offline tests for team_ui local Web Collaboration Kanban Board."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from unittest import mock

from claude_subagent.completion import generate_completion
from claude_subagent.team_store import get_team_dir, post_board_message
from claude_subagent.team_ui import create_team_ui_server, render_dashboard_html, run_team_ui
from claude_subagent.teams import handle_team


def _init_git_repo(repo_dir: str) -> None:
    subprocess.run(["git", "init", "-q"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo_dir, check=True)
    readme = os.path.join(repo_dir, "README.md")
    with open(readme, "w", encoding="utf-8") as f:
        f.write("# Demo\n")
    subprocess.run(["git", "add", "README.md"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo_dir, check=True)


def _http_json(url: str, *, method: str = "GET", headers: dict[str, str] | None = None, payload: dict | None = None) -> tuple[int, dict]:
    data = None
    req_headers = dict(headers or {})
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class TestTeamUI(unittest.TestCase):
    def test_render_dashboard_html_offline_and_token(self):
        html_out = render_dashboard_html("tok-secret-123", "/tmp/demo-repo", default_team="alpha")
        self.assertIn("tok-secret-123", html_out)
        self.assertIn("demo-repo", html_out)
        self.assertNotRegex(html_out, r"""<(?:script|link)[^>]+(?:src|href)=["']https?://""")

    def test_render_dashboard_html_inline_script_syntax(self):
        html_out = render_dashboard_html("tok-secret-123", "/tmp/demo-repo", default_team="alpha")
        scripts = re.findall(r"<script(?![^>]*type=[\x27\"]application/json[\x27\"])[^>]*>(.*?)</script>", html_out, flags=re.DOTALL)
        self.assertTrue(scripts, "expected inline <script> block")
        js_code = scripts[-1]
        self.assertNotRegex(js_code, r"\.join\(\s*[\x27\"][^\x27\"]*\n")
        self.assertNotRegex(js_code, r"\.split\(\s*[\x27\"][^\x27\"]*\n")
        node = shutil.which("node")
        if node:
            proc = subprocess.run([node, "--check", "-"], input=js_code.encode("utf-8"), capture_output=True, check=False)
            self.assertEqual(proc.returncode, 0, msg=proc.stderr.decode("utf-8", errors="replace"))

    def test_completion_includes_webui_and_flags(self):
        for shell in ("bash", "zsh", "fish"):
            script = generate_completion(shell)
            self.assertIn("tui", script)
            self.assertIn("webui", script)
            self.assertIn("dashboard", script)
            if shell == "fish":
                self.assertIn("-l 'port'", script)
                self.assertIn("-l 'no-open'", script)
            else:
                self.assertIn("--port", script)
                self.assertIn("--no-open", script)

    def test_server_endpoints_csrf_and_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "repo")
            os.makedirs(repo)
            _init_git_repo(repo)

            cfg_dir = os.path.join(tmp, "cfg")
            state_dir = os.path.join(tmp, "state")
            env_patch = {
                "CLAUDE_SUBAGENT_CONFIG": os.path.join(cfg_dir, "config.json"),
                "XDG_STATE_HOME": state_dir,
            }
            with mock.patch.dict(os.environ, env_patch, clear=False):
                rc = handle_team(["init", "alpha", "-C", repo, "--goal", "ship ui"])
                self.assertEqual(rc, 0)

                team_dir = get_team_dir(repo, "alpha")
                log_path = os.path.join(team_dir, "logs", "scout.log")
                os.makedirs(os.path.dirname(log_path), exist_ok=True)
                with open(log_path, "w", encoding="utf-8") as f:
                    f.write("[claude-subagent team/scout] scanning files\n")

                team_json = os.path.join(team_dir, "team.json")
                with open(team_json, encoding="utf-8") as f:
                    team_data = json.load(f)
                team_data["members"] = {
                    "scout": {
                        "name": "scout",
                        "role": "explorer",
                        "status": "done",
                        "model": "sonnet",
                        "changedFiles": ["README.md"],
                        "lastReport": "found 1 file",
                        "logPath": log_path,
                    }
                }
                with open(team_json, "w", encoding="utf-8") as f:
                    json.dump(team_data, f)

                post_board_message(team_dir, "scout", "ping @coordinator")

                server, url, token = create_team_ui_server(repo, team_name="alpha", host="127.0.0.1", port=0)
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    with urllib.request.urlopen(url, timeout=5) as resp:
                        self.assertEqual(resp.status, 200)
                        body = resp.read().decode("utf-8")
                        self.assertIn(token, body)
                        self.assertNotRegex(body, r"""<(?:script|link)[^>]+(?:src|href)=["']https?://""")

                    st, teams_res = _http_json(url + "api/teams")
                    self.assertEqual(st, 200)
                    self.assertTrue(teams_res["ok"])
                    self.assertEqual(teams_res["defaultTeam"], "alpha")

                    st, detail_res = _http_json(url + "api/teams/alpha")
                    self.assertEqual(st, 200)
                    self.assertEqual(detail_res["team"]["name"], "alpha")
                    self.assertIn("audit", detail_res)
                    self.assertEqual(detail_res["memberActivity"]["scout"], "scanning files")

                    st, diff_res = _http_json(url + "api/teams/alpha/diff?member=scout&stat=1")
                    self.assertEqual(st, 200)
                    self.assertTrue(diff_res["ok"])

                    st, logs_res = _http_json(url + "api/teams/alpha/logs/scout?tail=10")
                    self.assertEqual(st, 200)
                    self.assertEqual(logs_res["lastReport"], "found 1 file")
                    self.assertIn("scanning files", logs_res["logTail"])

                    st, _ = _http_json(url + "api/teams/alpha/post", method="POST", payload={"message": "hi"})
                    self.assertEqual(st, 403)

                    st, post_res = _http_json(
                        url + "api/teams/alpha/post",
                        method="POST",
                        headers={"X-CS-Token": token},
                        payload={"message": "hello from ui", "sender": "coordinator"},
                    )
                    self.assertEqual(st, 200)
                    self.assertEqual(post_res["message"]["text"], "hello from ui")

                    st, _ = _http_json(url + "api/teams/alpha/merge-dry-run", method="POST", payload={})
                    self.assertEqual(st, 403)

                    st, dry_res = _http_json(
                        url + "api/teams/alpha/merge-dry-run",
                        method="POST",
                        headers={"X-CS-Token": token},
                        payload={"autoCommit": True, "strategy": "merge"},
                    )
                    self.assertEqual(st, 200)
                    self.assertFalse(dry_res["ok"])
                    self.assertIn("No mergeable worktree branches", dry_res["result"]["error"])

                    st, _ = _http_json(url + "api/teams/..%2Fetc")
                    self.assertEqual(st, 400)
                    st, _ = _http_json(url + "api/teams/alpha/logs/..%2Fpasswd")
                    self.assertEqual(st, 400)

                    st, _ = _http_json(url + "api/teams/alpha/diff?member=nonexistent")
                    self.assertEqual(st, 404)

                    st, _ = _http_json(url + "api/teams/alpha/stop/scout", method="POST", payload={})
                    self.assertEqual(st, 403)

                    with mock.patch("claude_subagent.team_ui._stop_member", return_value={"stopped": True}) as stop_mock:
                        st, stop_res = _http_json(
                            url + "api/teams/alpha/stop/scout",
                            method="POST",
                            headers={"X-CS-Token": token},
                            payload={},
                        )
                        self.assertEqual(st, 200)
                        self.assertTrue(stop_res["ok"])
                        self.assertTrue(stop_mock.called)

                    # Protected path violation in audit
                    team_data["protectedPaths"] = ["README.md"]
                    with open(team_json, "w", encoding="utf-8") as f:
                        json.dump(team_data, f)
                    st, detail_audit = _http_json(url + "api/teams/alpha")
                    self.assertEqual(st, 200)
                    self.assertFalse(detail_audit["audit"]["ok"])
                    self.assertTrue(len(detail_audit["audit"]["protectedViolations"]) >= 1)
                finally:
                    server.shutdown()
                    server.server_close()
                    thread.join(timeout=3)

    def test_cli_ui_invalid_port_without_server(self):
        with mock.patch("claude_subagent.teams.run_team_ui") as run_mock:
            rc = handle_team(["ui", "--port", "99999"])
            self.assertNotEqual(rc, 0)
            run_mock.assert_not_called()

    def test_top_level_cli_webui_and_dashboard_shortcut_and_sessions_cross_ws(self):
        from claude_subagent import cli
        from claude_subagent.sessions import record_session

        with self.assertRaises(SystemExit) as ctx:
            cli.main(["webui", "--port", "99999"])
        self.assertNotEqual(ctx.exception.code, 0)

        with self.assertRaises(SystemExit) as ctx:
            cli.main(["dashboard", "--port", "99999"])
        self.assertNotEqual(ctx.exception.code, 0)

        with tempfile.TemporaryDirectory() as tmp:
            repo_a = os.path.join(tmp, "repo-a")
            repo_b = os.path.join(tmp, "repo-b")
            os.makedirs(repo_a)
            os.makedirs(repo_b)
            _init_git_repo(repo_a)
            _init_git_repo(repo_b)
            cfg_dir = os.path.join(tmp, "cfg")
            state_dir = os.path.join(tmp, "state")
            env_patch = {
                "CLAUDE_SUBAGENT_CONFIG": os.path.join(cfg_dir, "config.json"),
                "XDG_STATE_HOME": state_dir,
            }
            with mock.patch.dict(os.environ, env_patch, clear=False):
                self.assertEqual(handle_team(["init", "alpha", "-C", repo_a, "--goal", "a"]), 0)
                self.assertEqual(handle_team(["init", "beta", "-C", repo_b, "--goal", "b"]), 0)
                record_session(repo_b, "sess-b-1", "inspect repo-b", "sonnet", custom_title="run-b")

                server, url, _token = create_team_ui_server(repo_a, team_name="alpha", host="127.0.0.1", port=0)
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    st, teams_res = _http_json(url + "api/teams")
                    self.assertEqual(st, 200)
                    beta_entry = next((t for t in teams_res["teams"] if t["name"] == "beta"), None)
                    self.assertIsNotNone(beta_entry)
                    ws_hash = beta_entry["wsHash"]
                    self.assertRegex(ws_hash, r"^[0-9a-f]{16}$")

                    st, detail_b = _http_json(f"{url}api/teams/beta?ws={ws_hash}")
                    self.assertEqual(st, 200)
                    self.assertEqual(detail_b["team"]["name"], "beta")

                    st_bad, bad_ws = _http_json(f"{url}api/teams/beta?ws=../../etc")
                    self.assertEqual(st_bad, 400)
                    self.assertFalse(bad_ws["ok"])

                    st, sess_res = _http_json(url + "api/sessions")
                    self.assertEqual(st, 200)
                    self.assertTrue(sess_res["ok"])
                    self.assertTrue(any(s.get("workspaceBase") == "repo-b" for s in sess_res["sessions"]))
                finally:
                    server.shutdown()
                    server.server_close()
                    thread.join(timeout=3)

    def test_host_origin_framing_and_port_in_use_hardening(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "repo")
            os.makedirs(repo)
            _init_git_repo(repo)
            cfg_dir = os.path.join(tmp, "cfg")
            state_dir = os.path.join(tmp, "state")
            env_patch = {
                "CLAUDE_SUBAGENT_CONFIG": os.path.join(cfg_dir, "config.json"),
                "XDG_STATE_HOME": state_dir,
            }
            with mock.patch.dict(os.environ, env_patch, clear=False):
                self.assertEqual(handle_team(["init", "alpha", "-C", repo, "--goal", "ship ui"]), 0)
                server, url, token = create_team_ui_server(repo, team_name="alpha", host="127.0.0.1", port=0)
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    # Bad Host header -> 403
                    st, body = _http_json(url + "api/teams", headers={"Host": "evil.example:1234"})
                    self.assertEqual(st, 403)
                    self.assertIn("Forbidden Host", body.get("error", ""))

                    # Bad Origin header on POST even with valid CSRF token -> 403
                    st, body = _http_json(
                        url + "api/teams/alpha/post",
                        method="POST",
                        headers={"X-CS-Token": token, "Origin": "https://evil.example"},
                        payload={"message": "hi"},
                    )
                    self.assertEqual(st, 403)
                    self.assertIn("Forbidden Origin", body.get("error", ""))

                    # Content-Length > 1_048_576 -> 413
                    st, body = _http_json(
                        url + "api/teams/alpha/post",
                        method="POST",
                        headers={"X-CS-Token": token, "Content-Length": "1048577"},
                    )
                    self.assertEqual(st, 413)

                    # Invalid Content-Length -> 400
                    st, body = _http_json(
                        url + "api/teams/alpha/post",
                        method="POST",
                        headers={"X-CS-Token": token, "Content-Length": "abc"},
                    )
                    self.assertEqual(st, 400)

                    # Transfer-Encoding: chunked -> 400 (raw HTTP so urllib doesn't close early)
                    import http.client
                    from urllib.parse import urlparse

                    parsed_u = urlparse(url)
                    conn = http.client.HTTPConnection(parsed_u.hostname, parsed_u.port, timeout=5)
                    conn.request(
                        "POST",
                        "/api/teams/alpha/post",
                        body=b"5\r\nhello\r\n0\r\n\r\n",
                        headers={"X-CS-Token": token, "Transfer-Encoding": "chunked", "Content-Type": "application/json"},
                    )
                    resp = conn.getresponse()
                    st = resp.status
                    body = json.loads(resp.read().decode("utf-8"))
                    conn.close()
                    self.assertEqual(st, 400)
                    self.assertIn("Chunked", body.get("error", ""))

                    # run_team_ui on occupied port returns 1 cleanly
                    busy_port = server.server_address[1]
                    rc = run_team_ui(repo, team_name="alpha", port=busy_port, open_browser=False)
                    self.assertEqual(rc, 1)
                finally:
                    server.shutdown()
                    server.server_close()
                    thread.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
